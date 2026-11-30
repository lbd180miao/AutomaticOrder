"""PLC-triggered recordings; only recorded frames enter automatic inference."""
import json
import time
import uuid
from pathlib import Path

import cv2
from django.conf import settings
from django.utils import timezone

from .algorithms.foam_stream import FoamStreamInspector
from .foam_selection import DEFAULT_FOAM_DURATION_SECONDS, validate_duration_seconds
from .foam_video_sessions import encode_preview, profile_path


def recording_directory():
    base = getattr(settings, 'DATA_DIR', settings.BASE_DIR)
    path = Path(base) / '2d_SDK' / 'pic'
    path.mkdir(parents=True, exist_ok=True)
    return path


def cleanup_recordings(now=None):
    """Retain two days; never touch SDK samples, templates or camera cache."""
    cutoff = (time.time() if now is None else now) - 2 * 86400
    for path in recording_directory().glob('foam_trigger_*'):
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
    path = recording_directory() / ('foam_trigger_' + timezone.localtime().strftime('%Y%m%d_%H%M%S_') + uuid.uuid4().hex + '.avi')
    raw_path = path.with_suffix('.recording.avi')
    metadata = {'trigger': 'DB2.DBX68.4', 'triggered_at': timezone.now().isoformat(),
                'selection': selection, 'duration_seconds': duration, 'timestamps': [], 'status': 'recording'}
    writer = capture = None
    with runtime.lock:
        if generation == runtime.generation:
            runtime.recording_duration = duration
            runtime.configured_duration = duration
    try:
        # Start the configured recording window at the first valid frame, after camera opening.
        frame = adapter.decode_frame(adapter.acquire_frame('CAM-INSPECT-FOAM-01', 'FOAM_INSPECTION', continuous=True))
        start = time.monotonic()
        size = (frame.shape[1], frame.shape[0])
        writer = cv2.VideoWriter(str(raw_path), cv2.VideoWriter_fourcc(*'MJPG'), 20, size, isColor=frame.ndim == 3)
        if not writer.isOpened():
            raise RuntimeError('无法创建 2D 触发录像')
        last_preview_at = 0.0
        while True:
            elapsed = time.monotonic() - start
            if runtime.halt.is_set() or generation != runtime.generation:
                raise RuntimeError('本次 2D 录像已取消')
            if elapsed >= duration:
                break
            writer.write(frame)
            metadata['timestamps'].append(elapsed)
            now = time.monotonic()
            if len(metadata['timestamps']) == 1 or now - last_preview_at >= 0.1:
                preview = encode_preview(frame)
                last_preview_at = now
                with runtime.lock:
                    if generation == runtime.generation:
                        runtime.preview, runtime.preview_at = preview, now
            frame = adapter.decode_frame(adapter.acquire_frame('CAM-INSPECT-FOAM-01', 'FOAM_INSPECTION', continuous=True))
        writer.release()
        writer = None
        adapter.close_worker()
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
            runtime.trigger_phase = 'analyzing'
        detector = FoamStreamInspector(profile_path(), foam_color=selection['foam_color'])
        result = preview = None
        fallen = None
        for index, timestamp in enumerate(metadata['timestamps']):
            if runtime.halt.is_set() or generation != runtime.generation:
                raise RuntimeError('本次 2D 分析已取消')
            ok, frame = capture.read()
            if not ok:
                raise RuntimeError('本次 2D 录像解码不完整')
            result = detector.process(frame, timestamp=timestamp, frame_id=index)
            result.update(selection)
            preview = encode_preview(frame, result)
            if result['state'] == 'FALLEN':
                fallen = (dict(result), preview)
        if result is None:
            raise RuntimeError('本次 2D 录像没有有效帧')
        # A confirmed fall anywhere in this recording must not be hidden by recovery.
        if fallen:
            result, preview = fallen
            from .foam_ng_log import record
            record(path.stem, result)
        metadata.update(status='complete', result=result)
        path.with_suffix('.json').write_text(json.dumps(metadata, ensure_ascii=False), encoding='utf-8')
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
    except Exception as exc:
        metadata.update(status='failed', error=str(exc))
        path.with_suffix('.json').write_text(json.dumps(metadata, ensure_ascii=False), encoding='utf-8')
        raise
    finally:
        if writer is not None:
            writer.release()
        if capture is not None:
            capture.release()
        try:
            raw_path.unlink(missing_ok=True)
        except OSError:
            pass
        adapter.close_worker()
