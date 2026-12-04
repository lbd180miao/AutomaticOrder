"""Video debugging and live camera controls, with separate I/O ownership."""
import json
from pathlib import Path
import uuid

from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.http import require_GET, require_POST

from . import foam_video_sessions as videos
from .foam_selection import current_selection


def owner(request):
    if not request.session.get('foam_video_owner'):
        request.session['foam_video_owner'] = uuid.uuid4().hex
    return request.session['foam_video_owner']


@require_GET
def configuration(request):
    from .models import RackLocationRecipe
    from .recipe_paths import effective_video_2d_dir_raw, get_global_video_2d_dir_raw
    default_error = ''
    try:
        selection = current_selection()
    except ValueError as exc:
        selection = {'recipe_id': None, 'recipe_name': '尚未自动匹配有效配方', 'foam_color': None,
                     'foam_duration_seconds': None, 'video_2d_dir': get_global_video_2d_dir_raw()}
        default_error = str(exc)
    path = videos.profile_path(selection.get('foam_algorithm', 'rack_2_3'))
    profile = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else None
    recipe_rows = list(RackLocationRecipe.objects.filter(enabled=True).order_by('recipe_name').values(
        'id', 'recipe_name', 'foam_algorithm', 'foam_color', 'foam_duration_seconds', 'video_2d_dir'))
    for row in recipe_rows:
        row['video_2d_dir'] = effective_video_2d_dir_raw(row)
    return JsonResponse({'success':True,'ready':profile is not None,
        'profile_name': selection['recipe_name'],
        'scope': '手动调试使用顶部所选配方；自动运行使用当前工作料框按料框类型自动匹配的配方。',
        'default_error': default_error,
        'recipes': recipe_rows,
        **selection,
        'max_upload_mb':256,
        'plc_enabled':False,
        'auto_start':getattr(settings,'FOAM_STREAM_AUTO_START',False)})


@require_POST
def open_video(request):
    path = None
    owned = False
    try:
        if request.FILES.get('video'):
            upload = request.FILES['video']
            suffix = Path(upload.name).suffix.lower()
            if suffix not in {'.avi','.mp4','.mov','.mkv'} or upload.size > 256*1024*1024:
                raise ValueError('支持 AVI / MP4 / MOV / MKV，文件不超过 256 MB')
            directory = Path(settings.MEDIA_ROOT)/'vision/foam_video_debug'
            directory.mkdir(parents=True,exist_ok=True)
            path = directory/(uuid.uuid4().hex+suffix)
            owned = True
            with path.open('xb') as output:
                for chunk in upload.chunks():
                    output.write(chunk)
        else:
            raise ValueError('请导入视频文件')
        token, metadata = videos.create(path,owned=owned,owner=owner(request), recipe_id=request.POST.get('recipe_id') or None)
        if request.FILES.get('video'):
            metadata['filename'] = Path(request.FILES['video'].name).name
        return JsonResponse({'success':True,'session':token,**metadata})
    except (ValueError,OSError,KeyError) as exc:
        if owned and path:
            path.unlink(missing_ok=True)
        return JsonResponse({'success':False,'error':str(exc)},status=400)


@require_POST
def video_frame(request, token):
    try:
        data = json.loads(request.body or '{}')
        if not isinstance(data, dict):
            raise ValueError('请求内容必须是 JSON 对象')
        options = {'recipe_id': data['recipe_id']} if 'recipe_id' in data else {}
        result = videos.get(token,owner(request)).next(data.get('seek'), **options)
        return JsonResponse({'success':True,**result})
    except (ValueError,OSError,KeyError) as exc:
        return JsonResponse({'success':False,'error':str(exc)},status=400)


@require_POST
def close_video(request, token):
    videos.close(token,owner(request))
    return JsonResponse({'success':True})


@require_POST
def live_control(request):
    from .foam_live import runtime
    try:
        data = json.loads(request.body or '{}')
        if not isinstance(data, dict):
            raise ValueError('请求内容必须是 JSON 对象')
        action = data.get('action')
        if action in ('start', 'enter_manual'):
            if 'recipe_id' in data:
                runtime.set_manual(True, recipe_id=data['recipe_id'])
            else:
                runtime.set_manual(True)
        elif action == 'select_recipe':
            runtime.select_debug_recipe(data.get('recipe_id'))
        elif action in ('stop', 'resume_auto'):
            runtime.set_manual(False)
        elif action == 'manual_record':
            runtime.manual_record()
        elif action == 'reset':
            runtime.reset()
        else:
            raise ValueError('未知相机操作')
        return JsonResponse({'success':True,**runtime.status(),'manual':runtime.manual_status()})
    except (ValueError,OSError,RuntimeError) as exc:
        return JsonResponse({'success':False,'error':str(exc)},status=400)


@require_GET
def live_status(request):
    from .foam_live import runtime
    from apps.devices.plc_position_debug import DebugBusy
    try:
        snapshot = runtime.status()
        try:
            manual = runtime.manual_status()
        except DebugBusy:
            # PLC ownership does not govern read-only camera preview access.
            # Unknown mode must not be reported as automatic or manual.
            manual = None
        return JsonResponse({'success':True,**snapshot,'manual':manual,
                             'mode_pending':manual is None})
    except RuntimeError as exc:
        return JsonResponse({'success':False,'error':str(exc)},status=409)
