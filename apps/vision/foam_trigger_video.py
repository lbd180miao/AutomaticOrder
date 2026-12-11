"""PLC-triggered recordings; only recorded frames enter automatic inference."""
import json
import logging
import queue
import threading
import time
import uuid
from pathlib import Path

import cv2
import numpy as np
from django.conf import settings
from django.utils import timezone

from .algorithms.foam_stream import FoamStreamInspector
from .foam_selection import DEFAULT_FOAM_DURATION_SECONDS, validate_duration_seconds
from .foam_video_sessions import encode_preview, profile_path
from .recipe_paths import resolve_video_2d_dir
from .history_2d_paths import create_record_directory


logger = logging.getLogger(__name__)

EARLY_BURST_MAX_FRAMES = 3
OVEREXPOSED_BLOWN_RATIO = 0.15
OVEREXPOSED_P05_LIMIT = 245.0
BLACKOUT_P95_LIMIT = 5.0
EXPOSURE_JUMP_THRESHOLD = 25.0


def analyze_frame_exposure(frame):
    """Measure lightweight exposure health on a downscaled grayscale view."""
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
    h, w = gray.shape[:2]
    if w > 300:
        gray = cv2.resize(gray, (300, max(1, round(h * 300 / w))), interpolation=cv2.INTER_AREA)
    mean_luma = float(gray.mean())
    blown_ratio = float((gray >= 249).mean())
    p05, p95 = (float(v) for v in np.percentile(gray, (5, 95)))
    overexposed = blown_ratio >= OVEREXPOSED_BLOWN_RATIO or p05 > OVEREXPOSED_P05_LIMIT
    blackout = p95 < BLACKOUT_P95_LIMIT
    return {
        'mean_luma': round(mean_luma, 2),
        'blown_ratio': round(blown_ratio, 4),
        'p05': round(p05, 1),
        'p95': round(p95, 1),
        'overexposed': bool(overexposed),
        'blackout': bool(blackout),
    }


def select_earliest_stable_frame(frames):
    """Pick the earliest non-overexposed, exposure-settled frame in the early burst.

    Normal exposures select frame 0 directly to avoid lateral-motion drift.
    If frame 0 is overexposed, blacked out, or actively converging in brightness,
    advance to frame 1 or frame 2 within the capped 3-frame early window.
    """
    if not frames:
        raise ValueError('本次 2D 录像没有有效帧')
    stats = [analyze_frame_exposure(frame) for frame in frames]
    skipped = []
    for index, current in enumerate(stats):
        if current['overexposed']:
            skipped.append({
                'frame_id': index,
                'reason': 'overexposed',
                'mean_luma': current['mean_luma'],
                'blown_ratio': current['blown_ratio'],
            })
            continue
        if current['blackout']:
            skipped.append({
                'frame_id': index,
                'reason': 'blackout',
                'mean_luma': current['mean_luma'],
                'p95': current['p95'],
            })
            continue
        if index + 1 < len(stats):
            nxt = stats[index + 1]
            delta = abs(current['mean_luma'] - nxt['mean_luma'])
            if delta >= EXPOSURE_JUMP_THRESHOLD and not nxt['overexposed'] and not nxt['blackout']:
                skipped.append({
                    'frame_id': index,
                    'reason': 'exposure_settling',
                    'mean_luma': current['mean_luma'],
                    'next_mean_luma': nxt['mean_luma'],
                    'blown_ratio': current['blown_ratio'],
                })
                continue
        return index, skipped, stats
    best_index = min(
        range(len(stats)),
        key=lambda idx: (
            1 if stats[idx]['blackout'] else 0,
            stats[idx]['blown_ratio'],
            -stats[idx]['p95'],
            idx,
        ),
    )
    return best_index, [item for item in skipped if item['frame_id'] < best_index], stats


def _is_first_frame_confirmed_stable(stat0, stat1):
    if stat0['overexposed'] or stat0['blackout']:
        return False
    if stat1['overexposed'] or stat1['blackout']:
        return True
    return abs(stat0['mean_luma'] - stat1['mean_luma']) < EXPOSURE_JUMP_THRESHOLD


def _write_single_pass_video(path, frames, video_fps):
    first = frames[0]
    size = (first.shape[1], first.shape[0])
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*'MJPG'), video_fps, size, isColor=True)
    if not writer.isOpened():
        raise RuntimeError('无法保存本次 2D 触发录像')
    try:
        for frame in frames:
            out = cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR) if frame.ndim == 2 else frame
            writer.write(out)
    finally:
        writer.release()


class _RecordingEncoder:
    """Bounded raw-frame handoff: acquisition never waits for JPEG or disk I/O."""

    def __init__(self, path, adapter, runtime, generation, first_frame):
        raw_bytes = (len(first_frame['data']) if isinstance(first_frame, dict)
                     else first_frame.nbytes)
        self.frames = queue.Queue(maxsize=max(1, min(64, (256 * 1024**2) // max(1, raw_bytes))))
        self.done = threading.Event()
        self.cancelled = threading.Event()
        self.error = None
        self.size = None
        self.count = 0
        self.processing_seconds = 0.0
        self.high_water = 0
        self.thread = threading.Thread(target=self._run, args=(path, adapter, runtime, generation),
                                       name='foam-record-encoder', daemon=True)
        self.thread.start()

    def submit(self, frame):
        if self.error is not None:
            raise self.error
        try:
            self.frames.put_nowait(frame)
        except queue.Full:
            raise RuntimeError('2D 录像编码/磁盘速度不足，256 MiB 缓冲已满；本次录像无效')
        self.high_water = max(self.high_water, self.frames.qsize())

    def finish(self, timeout=30.0):
        self.done.set()
        self.thread.join(timeout=timeout)
        if self.thread.is_alive():
            self.cancelled.set()
            self.thread.join(timeout=2.0)
            raise RuntimeError('2D 录像编码线程收尾超时，已中止本次录像')
        if self.error is not None:
            raise self.error

    def cancel(self):
        self.cancelled.set()
        self.done.set()
        self.thread.join(timeout=5)

    def _run(self, path, adapter, runtime, generation):
        writer = None
        last_preview_at = 0.0
        try:
            while not self.cancelled.is_set() and (not self.done.is_set() or not self.frames.empty()):
                try:
                    raw = self.frames.get(timeout=0.05)
                except queue.Empty:
                    continue
                if self.cancelled.is_set() or runtime.halt.is_set() or generation != runtime.generation:
                    raise RuntimeError('本次 2D 录像已取消')
                tick = time.perf_counter()
                frame = adapter.decode_frame(raw)
                if writer is None:
                    self.size = (frame.shape[1], frame.shape[0])
                    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*'MJPG'), 20,
                                             self.size, isColor=frame.ndim == 3)
                    if not writer.isOpened():
                        raise RuntimeError('无法创建 2D 触发录像')
                writer.write(frame)
                self.count += 1
                now = time.monotonic()
                if self.count == 1 or now - last_preview_at >= 0.2:
                    preview = encode_preview(frame)
                    last_preview_at = now
                    with runtime.lock:
                        if generation == runtime.generation:
                            runtime.preview, runtime.preview_at = preview, now
                self.processing_seconds += time.perf_counter() - tick
        except Exception as exc:
            self.error = exc
        finally:
            if writer is not None:
                writer.release()


def recording_directory(video_dir=None):
    return resolve_video_2d_dir(video_dir, create=True)


def cleanup_recordings(now=None, directories=None):
    """Retain two days; never touch SDK samples, templates or camera cache."""
    cutoff = (time.time() if now is None else now) - 2 * 86400
    if directories is None:
        folders = [recording_directory()]
    else:
        folders = []
        seen = set()
        for item in directories:
            try:
                folder = resolve_video_2d_dir(item, create=False)
                key = str(folder.resolve()).lower() if folder.drive else str(folder.resolve())
            except (ValueError, OSError):
                continue
            if key not in seen:
                seen.add(key)
                folders.append(folder)
    for folder in folders:
        if not folder.is_dir():
            continue
        for path in folder.rglob('foam_trigger_*'):
            if path.suffix in ('.avi', '.json') and path.is_file() and not path.is_symlink():
                try:
                    if path.stat().st_mtime < cutoff:
                        path.unlink()
                except FileNotFoundError:
                    pass


def record_and_analyze(runtime, adapter, generation):
    selection = runtime.active_selection()
    duration = validate_duration_seconds(
        selection.get('foam_duration_seconds', DEFAULT_FOAM_DURATION_SECONDS)
    )
    target_dir = recording_directory(selection.get('video_2d_dir'))
    triggered_at = timezone.now()
    filename = 'foam_trigger_' + timezone.localtime().strftime('%Y%m%d_%H%M%S_') + uuid.uuid4().hex + '.avi'
    path = target_dir / filename
    from apps.devices.plc_db100 import format_db_address, get_active_profile
    _active_plc = get_active_profile()
    _foam_pt = _active_plc.points_by_name['foam_trigger']
    _foam_addr = format_db_address(_foam_pt.data_type, _foam_pt.offset, _foam_pt.bit, db_number=_active_plc.db_number)
    warm_fn = getattr(adapter, 'is_worker_warm', None)
    camera_standby_warm = (warm_fn() is True) if callable(warm_fn) else False
    trigger_received_at = getattr(runtime, 'trigger_received_at', None)
    metadata = {
        'trigger': 'manual' if runtime.recording_source == '手动录制按钮' else _foam_addr,
        'triggered_at': timezone.now().isoformat(),
        'selection': selection,
        'duration_seconds': duration,
        'video_dir': str(target_dir),
        'timestamps': [],
        'camera_standby_warm': camera_standby_warm,
        'status': 'recording',
    }
    with runtime.lock:
        if generation == runtime.generation:
            runtime.recording_duration = duration
            runtime.configured_duration = duration
    try:
        acquire_started_at = time.monotonic()
        # Flush any stale SDK ring-buffer frame on frame 0 so hot standby returns a fresh frame.
        raw = adapter.acquire_frame(
            'CAM-INSPECT-FOAM-01', 'FOAM_INSPECTION', continuous=True, clear_buffer=True,
        )
        frame0_acquired_at = time.monotonic()
        frame0_acquire_ms = round(max(0.0, (frame0_acquired_at - acquire_started_at) * 1000.0), 1)
        if isinstance(trigger_received_at, (int, float)):
            trigger_to_capture_start_ms = round(max(0.0, (acquire_started_at - trigger_received_at) * 1000.0), 1)
            trigger_to_frame0_ms = round(max(0.0, (frame0_acquired_at - trigger_received_at) * 1000.0), 1)
        else:
            trigger_to_capture_start_ms = 0.0
            trigger_to_frame0_ms = frame0_acquire_ms
        if runtime.halt.is_set() or generation != runtime.generation:
            raise RuntimeError('本次 2D 录像已取消')

        start = frame0_acquired_at
        acquire_seconds = max(0.0, frame0_acquired_at - acquire_started_at)
        frame_numbers = []
        if isinstance(raw, dict) and 'frame_number' in raw:
            frame_numbers.append(raw['frame_number'])
        frame0 = adapter.decode_frame(raw)
        frames = [frame0]
        timestamps = [0.0]
        early_stats = [analyze_frame_exposure(frame0)]

        # Publish initial raw preview immediately while capturing frames 1..2.
        raw_preview = encode_preview(frame0)
        with runtime.lock:
            if generation == runtime.generation:
                runtime.preview, runtime.preview_at = raw_preview, frame0_acquired_at

        while len(frames) < EARLY_BURST_MAX_FRAMES:
            if runtime.halt.is_set() or generation != runtime.generation:
                raise RuntimeError('本次 2D 录像已取消')
            if time.monotonic() - start >= duration:
                break
            tick = time.perf_counter()
            raw = adapter.acquire_frame(
                'CAM-INSPECT-FOAM-01', 'FOAM_INSPECTION', continuous=True, clear_buffer=False,
            )
            acquire_seconds += time.perf_counter() - tick
            frame_time = time.monotonic()
            if runtime.halt.is_set() or generation != runtime.generation:
                raise RuntimeError('本次 2D 录像已取消')
            elapsed = max(0.0, frame_time - start)
            if elapsed <= timestamps[-1]:
                elapsed = timestamps[-1] + 1e-6
            decoded = adapter.decode_frame(raw)
            frames.append(decoded)
            timestamps.append(elapsed)
            if isinstance(raw, dict) and 'frame_number' in raw:
                frame_numbers.append(raw['frame_number'])
            early_stats.append(analyze_frame_exposure(decoded))
            if len(frames) == 2 and _is_first_frame_confirmed_stable(early_stats[0], early_stats[1]):
                # Frame 0 is already exposure-stable; stop immediately to minimize latency.
                break

        capture_finished_at = time.monotonic()
        stop_grabbing = getattr(adapter, 'stop_grabbing', None)
        if callable(stop_grabbing):
            stop_grabbing()

        with runtime.lock:
            if runtime.halt.is_set() or generation != runtime.generation:
                raise RuntimeError('本次 2D 分析已取消')
            runtime.trigger_phase = 'analyzing'

        selected_index, skipped_frames, frame_stats = select_earliest_stable_frame(frames)
        selected_frame = frames[selected_index]
        selected_timestamp = timestamps[selected_index]

        detector = FoamStreamInspector(
            profile_path(selection.get('foam_algorithm', 'rack_2_3')),
            foam_color=selection['foam_color'],
            foam_algorithm=selection.get('foam_algorithm', 'rack_2_3'),
            single_frame=True,
        )
        from .algorithms.foam_stream import RecordingWindowDecision
        window = RecordingWindowDecision()
        result = detector.process(selected_frame, timestamp=selected_timestamp, frame_id=selected_index)
        result.update(selection)
        window.update(dict(result), selected_frame)
        result, evidence_frame = window.finish()
        result['window'].update({
            'policy': 'earliest_stable_frame',
            'frames': len(frames),
            'selected_frame_id': selected_index,
            'skipped_frames': skipped_frames,
        })
        preview = encode_preview(evidence_frame, result)
        fallen = result['state'] != 'NORMAL'
        if fallen:
            from .foam_ng_log import record
            record(path.stem, result)

        if len(timestamps) >= 2 and timestamps[-1] > timestamps[0]:
            measured_fps = (len(timestamps) - 1) / (timestamps[-1] - timestamps[0])
        else:
            measured_fps = 5.0
        video_fps = round(max(1.0, min(60.0, measured_fps)), 2)

        encode_tick = time.perf_counter()
        destination = create_record_directory(target_dir, triggered_at, not fallen)
        path = destination / filename
        _write_single_pass_video(path, frames, video_fps)
        encoding_seconds = round(time.perf_counter() - encode_tick, 3)

        completed_at = time.monotonic()
        origin_at = trigger_received_at if isinstance(trigger_received_at, (int, float)) else acquire_started_at
        total_elapsed_ms = round(max(0.0, (completed_at - origin_at) * 1000.0), 1)
        capture_seconds = round(max(0.0, capture_finished_at - acquire_started_at), 3)
        timing = {
            'trigger_to_frame0_ms': trigger_to_frame0_ms,
            'trigger_to_capture_start_ms': trigger_to_capture_start_ms,
            'frame0_acquire_ms': frame0_acquire_ms,
            'total_elapsed_ms': total_elapsed_ms,
            'camera_standby_warm': camera_standby_warm,
        }
        result['timing'] = timing

        metadata.update(
            timestamps=timestamps,
            frame_count=len(frames),
            recorded_fps=video_fps,
            capture_seconds=capture_seconds,
            camera_frame_numbers=frame_numbers,
            camera_frame_gaps=sum(max(0, b - a - 1) for a, b in zip(frame_numbers, frame_numbers[1:])),
            acquisition_seconds=round(acquire_seconds, 3),
            encoding_seconds=encoding_seconds,
            trigger_to_frame0_ms=trigger_to_frame0_ms,
            trigger_to_capture_start_ms=trigger_to_capture_start_ms,
            frame0_acquire_ms=frame0_acquire_ms,
            total_elapsed_ms=total_elapsed_ms,
            analysis_policy='earliest_stable_frame',
            analyzed_frame_count=1,
            selected_frame_id=selected_index,
            skipped_frames=skipped_frames,
            early_frame_stats=frame_stats,
            video_dir=str(destination),
            status='complete',
            result=result,
        )
        logger.info(
            '2D recording %s frames=%s selected=f%s skipped=%s fps=%.2f trigger_to_f0=%.1fms '
            'f0_acq=%.1fms encode_s=%.3f total=%.1fms warm=%s gaps=%s',
            path.name, len(frames), selected_index, len(skipped_frames), video_fps,
            trigger_to_frame0_ms, frame0_acquire_ms, encoding_seconds, total_elapsed_ms,
            camera_standby_warm, metadata['camera_frame_gaps'],
        )
        path.with_suffix('.json').write_text(json.dumps(metadata, ensure_ascii=False), encoding='utf-8')
        published = False
        with runtime.lock:
            if generation == runtime.generation:
                runtime.selection = selection
                runtime.result, runtime.image = result, preview
                runtime.result_at = time.monotonic()
                runtime.processing_error = runtime.error = ''
                runtime.trigger_phase = 'complete'
                runtime.recording_path = str(path)
                if fallen:
                    runtime.ng_event += 1
                published = True
        if published and hasattr(runtime, '_audit'):
            evidence = {
                k: {a: b for a, b in v.items() if a != 'polygon'}
                for k, v in (result.get('sides') or {}).items()
            }
            state_name = result.get('state') or 'UNKNOWN'
            runtime._audit(
                'decision',
                (state_name, tuple((k, v.get('state')) for k, v in sorted((result.get('sides') or {}).items()))),
                '2D 泡棉触发抓拍分析完成',
                f'本次检测判定：{state_name}（选用第 {selected_index + 1} 帧，首帧耗时 {trigger_to_frame0_ms} ms）',
                '依据：' + json.dumps({
                    'sides': evidence,
                    'registration': result.get('registration'),
                    'selected_frame_id': selected_index,
                    'skipped_frames': skipped_frames,
                    'timing': timing,
                }, ensure_ascii=False)
                + '；自动模式由结果线程回写 DB2.DBX96.0 / DB2.DBX96.1',
                'ERROR' if state_name != 'NORMAL' else 'INFO',
                raw_state=state_name, effective_result='NG' if state_name != 'NORMAL' else 'OK',
                trigger_to_frame0_ms=trigger_to_frame0_ms,
                selected_frame_id=selected_index,
            )
    except Exception as exc:
        adapter.close_worker()
        metadata.update(status='failed', error=str(exc))
        try:
            if path.parent == target_dir:
                destination = create_record_directory(target_dir, triggered_at, False)
                if path.exists():
                    path = path.replace(destination / path.name)
                else:
                    path = destination / path.name
                metadata['video_dir'] = str(destination)
            path.with_suffix('.json').write_text(json.dumps(metadata, ensure_ascii=False), encoding='utf-8')
        except OSError:
            logger.warning('保存 2D 失败元数据失败：%s', path, exc_info=True)
        raise
