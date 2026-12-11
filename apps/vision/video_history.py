"""Read-only recorded inspections: playback never runs inference or PLC writes."""
import json
import math
import re
from pathlib import Path
import cv2
from django.core import signing
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_GET
from .recipe_paths import configured_video_2d_dirs
from .foam_video_sessions import encode_preview

NAME = re.compile(r'^foam_trigger_\d{8}_\d{6}_[0-9a-f]{32}$')
SALT = 'vision-recording-history'


def _parse_record(meta_path):
    data = json.loads(meta_path.read_text(encoding='utf-8'))
    stamp = parse_datetime(data.get('triggered_at', ''))
    if not stamp:
        return None
    if timezone.is_naive(stamp):
        stamp = timezone.make_aware(stamp)
    stamp = timezone.localtime(stamp)
    video = meta_path.with_suffix('.avi')
    selection = data.get('selection') or {}
    result_detail = data.get('result') if isinstance(data.get('result'), dict) else {}
    state = result_detail.get('state')
    raw_status = data.get('status') or 'complete'
    if raw_status == 'failed':
        status_code, status_label = 'FAILED', '失败'
    elif raw_status == 'recording':
        status_code, status_label = 'RUNNING', '录制中'
    else:
        status_code, status_label = 'SUCCESS', '成功'
    result_text = (
        '检测失败' if raw_status == 'failed'
        else {'NORMAL': 'OK', 'FALLEN': 'NG'}.get(state, '未判定')
    )
    result_level = (
        'ok' if result_text == 'OK'
        else ('fail' if result_text in ('NG', '检测失败') else 'muted')
    )
    foam_color = selection.get('foam_color') or result_detail.get('foam_color')
    foam_color_label = {'gray': '灰色', 'white': '白色'}.get(foam_color, '')
    recorded_fps = data.get('recorded_fps')
    try:
        recorded_fps = round(float(recorded_fps), 2) if recorded_fps is not None else None
    except (TypeError, ValueError):
        recorded_fps = None
    return dict(
        time=stamp,
        name=meta_path.stem,
        recipe=selection.get('recipe_name') or '—',
        foam_color_label=foam_color_label,
        duration=data.get('duration_seconds'),
        source='手动录制' if data.get('trigger') == 'manual' else 'PLC 触发',
        status=raw_status,
        status_code=status_code,
        status_label=status_label,
        result=result_text,
        result_level=result_level,
        error=data.get('error', ''),
        frame_count=data.get('frame_count'),
        recorded_fps=recorded_fps,
        capture_seconds=data.get('capture_seconds'),
        analysis_policy=data.get('analysis_policy'),
        selected_frame_id=data.get('selected_frame_id'),
        trigger_to_frame0_ms=data.get('trigger_to_frame0_ms'),
        result_detail=result_detail,
        available=video.is_file() and not video.is_symlink(),
        video_path=str(video.resolve()),
        video_dir=str(video.parent.resolve()),
        token=signing.dumps(str(video.resolve()), salt=SALT),
    )


def recordings(query_date=None):
    rows = []
    for folder in configured_video_2d_dirs():
        for path in folder.rglob('foam_trigger_*.json'):
            if not NAME.fullmatch(path.stem) or path.is_symlink():
                continue
            try:
                record = _parse_record(path)
                if not record:
                    continue
                if query_date and record['time'].date() != query_date:
                    continue
                rows.append(record)
            except (OSError, ValueError, TypeError, AttributeError):
                continue
    return sorted(rows, key=lambda row: (row['time'], row['name']), reverse=True)[:200]


def resolve_record(token):
    try:
        path = Path(signing.loads(token, salt=SALT))
        meta_path = path.with_suffix('.json')
        roots = {folder.resolve() for folder in configured_video_2d_dirs()}
        if (path.suffix != '.avi' or not NAME.fullmatch(path.stem)
                or path.is_symlink() or meta_path.is_symlink()
                or not any(path.resolve().is_relative_to(root) for root in roots)
                or not any(meta_path.resolve().is_relative_to(root) for root in roots)
                or not (path.is_file() or meta_path.is_file())):
            raise ValueError
        return path, meta_path
    except (signing.BadSignature, ValueError, OSError):
        raise Http404('录像不存在或已清理')


def resolve(token):
    path, _ = resolve_record(token)
    if not path.is_file():
        raise Http404('录像不存在或已清理')
    return path


def _extract_side_summaries(result_detail):
    sides = result_detail.get('sides') if isinstance(result_detail, dict) else None
    if not isinstance(sides, dict):
        return []
    side_labels = {'left': '左侧', 'right': '右侧'}
    state_labels = {'NORMAL': '正常 (OK)', 'FALLEN': '泡棉异常 (NG)', 'UNKNOWN': '未判定'}
    rows = []
    for key, info in sides.items():
        if not isinstance(info, dict):
            continue
        state = info.get('state') or info.get('observation') or ''
        rows.append({
            'side': side_labels.get(key, str(key)),
            'state': '缺棉 (NG)' if state == 'FALLEN' and info.get('defect_type') == 'MISSING' else state_labels.get(state, state or '—'),
            'is_ng': state == 'FALLEN',
            'is_ok': state == 'NORMAL',
            'reason': info.get('reason') or '',
        })
    return rows


@require_GET
def player(request, token):
    from .history_raw_paths import collect_video_raw_data_paths

    path, meta_path = resolve_record(token)
    available = path.is_file() and not path.is_symlink()
    record = None
    if meta_path.is_file():
        try:
            record = _parse_record(meta_path)
        except (OSError, ValueError, TypeError, AttributeError):
            record = None
    side_summaries = _extract_side_summaries(record.get('result_detail') if record else None)
    registration = (record.get('result_detail') or {}).get('registration') if record else None
    registration_reason = registration.get('reason', '') if isinstance(registration, dict) else ''
    raw_data_paths = collect_video_raw_data_paths(path, meta_path)
    return render(request, 'vision/video_history_player.html', {
        'token': token,
        'filename': path.name,
        'video_path': str(path.resolve()),
        'available': available,
        'record': record,
        'side_summaries': side_summaries,
        'registration_reason': registration_reason,
        'raw_data_paths': raw_data_paths,
    })


@require_GET
def download(request, token):
    path = resolve(token)
    try:
        return FileResponse(path.open('rb'), as_attachment=True, filename=path.name)
    except OSError:
        raise Http404('录像不存在或已清理')


@require_GET
def frame(request, token):
    path = resolve(token)
    capture = cv2.VideoCapture(str(path))
    try:
        fps = capture.get(cv2.CAP_PROP_FPS)
        total = int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
        if not capture.isOpened() or not math.isfinite(fps) or fps <= 0 or total <= 0:
            raise ValueError('录像无法解码，可下载原始文件检查')
        seconds = float(request.GET.get('time', '0'))
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError('无效的播放位置')
        index = min(int(seconds * fps), total - 1)
        capture.set(cv2.CAP_PROP_POS_FRAMES, index)
        ok, image = capture.read()
        if not ok:
            raise ValueError('该位置画面无法读取')
        return JsonResponse({'image': encode_preview(image), 'time': index / fps, 'duration': total / fps})
    except (ValueError, cv2.error) as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    finally:
        capture.release()
