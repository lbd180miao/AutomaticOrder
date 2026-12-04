"""PLC-triggered recordings; only recorded frames enter automatic inference."""
import json
import logging
import queue
import threading
import time
import uuid
from pathlib import Path

import cv2
from django.conf import settings
from django.utils import timezone

from .algorithms.foam_stream import FoamStreamInspector
from .foam_selection import DEFAULT_FOAM_DURATION_SECONDS, validate_duration_seconds
from .foam_video_sessions import encode_preview, profile_path
from .recipe_paths import resolve_video_2d_dir


logger = logging.getLogger(__name__)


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
        for path in folder.glob('foam_trigger_*'):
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
    path = target_dir / ('foam_trigger_' + timezone.localtime().strftime('%Y%m%d_%H%M%S_') + uuid.uuid4().hex + '.avi')
    raw_path = path.with_suffix('.recording.avi')
    from apps.devices.plc_db100 import format_db_address, get_active_profile
    _active_plc = get_active_profile()
    _foam_pt = _active_plc.points_by_name['foam_trigger']
    _foam_addr = format_db_address(_foam_pt.data_type, _foam_pt.offset, _foam_pt.bit, db_number=_active_plc.db_number)
    metadata = {'trigger': 'manual' if runtime.recording_source == '手动录制按钮' else _foam_addr, 'triggered_at': timezone.now().isoformat(),
                'selection': selection, 'duration_seconds': duration, 'video_dir': str(target_dir),
                'timestamps': [], 'status': 'recording'}
    writer = capture = encoder = None
    with runtime.lock:
        if generation == runtime.generation:
            runtime.recording_duration = duration
            runtime.configured_duration = duration
    try:
        # Start the configured recording window at the first valid frame, after camera opening.
        frame = adapter.acquire_frame('CAM-INSPECT-FOAM-01', 'FOAM_INSPECTION', continuous=True)
        start = time.monotonic()
        encoder = _RecordingEncoder(raw_path, adapter, runtime, generation, frame)
        frame_numbers = []
        acquire_seconds = 0.0
        while True:
            elapsed = time.monotonic() - start
            if runtime.halt.is_set() or generation != runtime.generation:
                raise RuntimeError('本次 2D 录像已取消')
            if elapsed >= duration:
                break
            encoder.submit(frame)
            metadata['timestamps'].append(elapsed)
            if isinstance(frame, dict) and 'frame_number' in frame:
                frame_numbers.append(frame['frame_number'])
            tick = time.perf_counter()
            frame = adapter.acquire_frame('CAM-INSPECT-FOAM-01', 'FOAM_INSPECTION', continuous=True)
            acquire_seconds += time.perf_counter() - tick
        adapter.close_worker()
        encoder.finish()
        size = encoder.size
        metadata.update(
            frame_count=encoder.count, recorded_fps=encoder.count / duration,
            camera_frame_numbers=frame_numbers,
            camera_frame_gaps=sum(max(0, b - a - 1) for a, b in zip(frame_numbers, frame_numbers[1:])),
            acquisition_seconds=round(acquire_seconds, 3),
            encoding_seconds=round(encoder.processing_seconds, 3),
            queue_high_water=encoder.high_water,
        )
        logger.info('2D recording %s frames=%s fps=%.2f acquire_s=%.3f encode_s=%.3f queue=%s gaps=%s',
                    path.name, encoder.count, metadata['recorded_fps'], acquire_seconds,
                    encoder.processing_seconds, encoder.high_water, metadata['camera_frame_gaps'])
        if not metadata['timestamps']:
            raise RuntimeError('本次 2D 录像没有有效帧')
        # Re-encode at the measured frame rate so playback matches the configured duration.
        # Inference uses original acquisition timestamps, never nominal video FPS.
        capture = cv2.VideoCapture(str(raw_path))
        writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*'MJPG'), len(metadata['timestamps']) / duration, size)
        if not capture.isOpened() or not writer.isOpened():
            raise RuntimeError(f'无法保存本次 {duration} 秒录像')
        for _ in metadata['timestamps']:
            ok, frame = capture.read()
            if not ok:
                raise RuntimeError('本次 2D 录像解码不完整')
            writer.write(frame)
        writer.release()
        writer = None
        capture.release()
        raw_path.unlink()
        capture = cv2.VideoCapture(str(path))
        if not capture.isOpened():
            raise RuntimeError('无法读取本次 2D 录像')
        with runtime.lock:
            if runtime.halt.is_set() or generation != runtime.generation:
                raise RuntimeError('本次 2D 分析已取消')
            runtime.trigger_phase = 'analyzing'
        detector = FoamStreamInspector(profile_path(selection.get('foam_algorithm', 'rack_2_3')), foam_color=selection['foam_color'], foam_algorithm=selection.get('foam_algorithm', 'rack_2_3'))
        from .algorithms.foam_stream import RecordingWindowDecision
        confirm_frames = getattr(getattr(detector, 'temporal', None), 'confirm_frames', 3)
        if isinstance(confirm_frames, int) and len(metadata['timestamps']) < confirm_frames:
            warning = (
                f'本次 {duration} 秒录像仅采集到 {len(metadata["timestamps"])} 帧，'
                f'少于多帧确认所需的 {confirm_frames} 帧，建议适当延长检测时间或检查 2D 相机帧率'
            )
            metadata['low_frame_warning'] = warning
            logger.warning('2D recording %s low frame count: %s', path.name, warning)
        window = RecordingWindowDecision()
        result = None
        for index, timestamp in enumerate(metadata['timestamps']):
            if runtime.halt.is_set() or generation != runtime.generation:
                raise RuntimeError('本次 2D 分析已取消')
            ok, frame = capture.read()
            if not ok:
                raise RuntimeError('本次 2D 录像解码不完整')
            result = detector.process(frame, timestamp=timestamp, frame_id=index)
            result.update(selection)
            window.update(dict(result), frame)
        if result is None:
            raise RuntimeError('本次 2D 录像没有有效帧')
        result, evidence_frame = window.finish()
        preview = encode_preview(evidence_frame, result)
        fallen = result['state'] != 'NORMAL'
        # A confirmed fall anywhere in this recording must not be hidden by recovery.
        if fallen:
            from .foam_ng_log import record
            record(path.stem, result)
        metadata.update(status='complete', result=result)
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
                '2D 泡棉触发录像分析完成',
                f'本次检测判定：{state_name}',
                '依据：' + json.dumps({'sides': evidence, 'registration': result.get('registration')}, ensure_ascii=False)
                + '；自动模式由结果线程回写 DB2.DBX96.0 / DB2.DBX96.1',
                'ERROR' if state_name != 'NORMAL' else 'INFO',
                raw_state=state_name, effective_result='NG' if state_name != 'NORMAL' else 'OK',
            )
    except Exception as exc:
        metadata.update(status='failed', error=str(exc))
        try:
            path.with_suffix('.json').write_text(json.dumps(metadata, ensure_ascii=False), encoding='utf-8')
        except OSError:
            logger.warning('保存 2D 失败元数据失败：%s', path, exc_info=True)
        raise
    finally:
        if encoder is not None:
            if not encoder.done.is_set():
                encoder.cancel()
            else:
                encoder.thread.join(timeout=5)
        if writer is not None:
            writer.release()
        if capture is not None:
            capture.release()
        try:
            raw_path.unlink(missing_ok=True)
        except OSError:
            pass
        adapter.close_worker()
