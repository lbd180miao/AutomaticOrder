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


def recordings(query_date=None):
    rows = []
    for folder in configured_video_2d_dirs():
        for path in folder.glob('foam_trigger_*.json'):
            if not NAME.fullmatch(path.stem) or path.is_symlink():
                continue
            try:
                data = json.loads(path.read_text(encoding='utf-8'))
                stamp = parse_datetime(data.get('triggered_at', ''))
                if not stamp:
                    continue
                if timezone.is_naive(stamp):
                    stamp = timezone.make_aware(stamp)
                stamp = timezone.localtime(stamp)
                if query_date and stamp.date() != query_date:
                    continue
                video = path.with_suffix('.avi')
                state = (data.get('result') or {}).get('state')
                rows.append(dict(time=stamp, name=path.stem,
                    recipe=(data.get('selection') or {}).get('recipe_name', '—'),
                    duration=data.get('duration_seconds'),
                    source='手动录制' if data.get('trigger') == 'manual' else 'PLC 触发',
                    result='检测失败' if data.get('status') == 'failed' else
                           {'NORMAL': 'OK', 'FALLEN': 'NG'}.get(state, '未判定'),
                    error=data.get('error', ''),
                    available=video.is_file() and not video.is_symlink(),
                    token=signing.dumps(str(video.resolve()), salt=SALT)))
            except (OSError, ValueError, TypeError, AttributeError):
                continue
    return sorted(rows, key=lambda row: row['time'], reverse=True)[:200]


def resolve(token):
    try:
        path = Path(signing.loads(token, salt=SALT))
        roots = {folder.resolve() for folder in configured_video_2d_dirs()}
        if (path.suffix != '.avi' or not NAME.fullmatch(path.stem) or path.is_symlink()
                or path.resolve().parent not in roots or not path.is_file()):
            raise ValueError
        return path
    except (signing.BadSignature, ValueError, OSError):
        raise Http404('录像不存在或已清理')


@require_GET
def player(request, token):
    path = resolve(token)
    return render(request, 'vision/video_history_player.html', {'token': token, 'filename': path.name})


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
