import json
import logging
import math
import struct

from django.conf import settings
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_POST, require_http_methods

from .models import Device, DeviceSignalRecord
from apps.core.constants import DeviceType, DeviceStatus
from .log_context import traced
from .plc_db100 import (
    DB100_POINTS,
    DB_NUMBER,
    ACTIVE_OUTPUT_NAMES,
    get_db_number,
    get_points,
    get_points_by_name,
)


PLC_POINT_DEFINITIONS = DB100_POINTS
logger = logging.getLogger(__name__)


def api_device_health(request):
    from .health import snapshot
    data = snapshot()
    if request.GET.get('view') == 'inspection':
        import time
        from .health import STALE_AFTER
        from .heartbeat_status import snapshot as heartbeat_snapshot
        from . import plc_simulation
        from apps.workflow.listener import input_status, listener_running
        sample = input_status()
        running = listener_running()
        plc_row = next((item for item in data.get('devices', []) if item.get('kind') == 'plc'), None)
        plc_state = plc_row.get('state') if plc_row else None
        profile = plc_simulation.get_sim_db_profile() if (
            plc_simulation.is_enabled() or plc_simulation.is_real_plc_auto()
        ) else None
        hb_point = profile.points_by_name.get('heartbeat') if profile else None
        default_addr = (
            f'DB{profile.db_number}.DBX{hb_point.offset}.{hb_point.bit}'
            if profile and hb_point else 'DB2.DBX70.0'
        )
        default_short = f'{hb_point.offset}.{hb_point.bit}' if hb_point else '70.0'
        data['heartbeat'] = heartbeat_snapshot(
            listener_running=running,
            plc_state=plc_state,
            default_address=default_addr,
            default_short_address=default_short,
        )
        fresh = bool(running and sample.get('sampled_at') and
                     time.monotonic() - sample['sampled_at'] <= STALE_AFTER and
                     not sample.get('error'))
        names = (
            'product_barcode',
            'scan_complete',
            'rack_barcode',
            'rack_barcode_2',
            'rack_working',
            'rack_working_2',
            'position_trigger',
            'boxing_trigger',
            'boxing_trigger_2',
        )
        data['inputs'] = {
            'fresh': fresh, 'running': running, 'error': sample.get('error', ''),
            'checked_at': sample.get('checked_at'),
            'values': {name: sample.get('values', {}).get(name) for name in names} if fresh else {},
        }
        if request.GET.get('process') == '1':
            from .process_snapshot import enabled, inspection_snapshot
            if enabled():
                data['process'] = inspection_snapshot(sample, fresh)
    response = JsonResponse(data)
    response['Cache-Control'] = 'no-store'
    return response


@require_http_methods(["GET", "POST"])
def api_manual_debug(request):
    from .services import get_plc_adapter
    enabled = None
    if request.method == 'POST':
        value = request.POST.get('enabled')
        if value not in ('true', 'false'):
            return JsonResponse({'error': '请选择是否手动调试'}, status=400)
        enabled = value == 'true'
    adapter = None
    try:
        adapter = get_plc_adapter()
        return JsonResponse({'enabled': adapter.manual_debug(enabled)})
    except Exception as exc:
        logger.exception('读取或更新 PLC 手动调试状态失败')
        return JsonResponse({'error': str(exc)}, status=503)
    finally:
        _close_debug_plc(adapter)


@require_POST
def api_plc_global(request):
    from apps.workflow.listener import start_listener, stop_listener, listener_running, listener_stopping
    action = request.POST.get('action')
    if action not in ('start', 'stop'):
        return JsonResponse({'error': '请选择启动或关闭'}, status=400)
    if action == 'stop' and settings.PLC_LISTENER_AUTO_START:
        return JsonResponse({'error': 'PLC 随软件持续监听，退出软件后结束'}, status=409)
    if action == 'start' and not _get_plc_device():
        return JsonResponse({'error': '请先配置并启用 PLC 设备'}, status=400)
    try:
        if action == 'start':
            start_listener(manual=True)
        else:
            stop_listener(wait=False)
    except Exception:
        logger.exception('PLC 全局监听操作失败')
        return JsonResponse({'error': '操作失败，请检查服务日志后重试'}, status=500)
    return JsonResponse({'running': listener_running(), 'stopping': listener_stopping()})


def _close_debug_plc(adapter):
    if adapter is not None and not getattr(settings, 'AUTOMATIC_ORDER', {}).get('USE_SIMULATED_DEVICES', False):
        try:
            adapter.disconnect()
        except Exception:
            logger.exception('PLC调试连接释放失败')

PLC_SCENES = (
    {
        'key': 'barcode', 'number': 1, 'name': '产品条码读取与绑定',
        'subtitle': '扫码完成 22.0 上升沿读取新条码（允许同码）；料箱 1/2 工作中为 true 即绑定对应料框',
        'phases': ('WAIT_PRODUCT', 'WAIT_MARK_RESET'),
        'points': (
            ('当前产品条码', 'product_barcode', 'DBB0', 'IN', 'text'),
            ('扫码完成', 'scan_complete', 'DBX22.0', 'IN', 'trigger'),
            ('料箱 1 工作中', 'rack_working', 'DBX68.7', 'IN', 'state'),
            ('料箱 2 工作中', 'rack_working_2', 'DBX69.0', 'IN', 'state'),
        ),
    },
    {
        'key': 'rack', 'number': 2, 'name': '料框入站检查',
        'subtitle': '两路料框码 DBB24 / DBB46：分别读取并查询 MES',
        'phases': ('WAIT_RACK', 'WAIT_RACK_RESET', 'WAIT_RECIPE_VERIFY', 'WAIT_RECIPE_RESET'),
        'points': (
            ('料框码 1', 'rack_barcode', 'DBB24', 'IN', 'text'),
            ('料框码 2', 'rack_barcode_2', 'DBB46', 'IN', 'text'),
            ('料架种类 1', 'rack_type_code', 'DBW98', 'OUT', 'text'),
            ('料架种类 2', 'rack_type_code_2', 'DBW100', 'OUT', 'text'),
        ),
    },
    {
        'key': 'position', 'number': 3, 'name': '料架定位补偿',
        'subtitle': 'DB2.DBX68.3：仅 0→1 触发，回写两组 XYZ',
        'phases': ('WAIT_POSITION', 'WAIT_POSITION_RESET'),
        'points': (
            ('3D 定位触发', 'position_trigger', 'DBX68.3', 'IN', 'trigger'),
            ('当前层补偿 ΔX', 'layer_delta_x', 'DBD72', 'OUT', 'real'),
            ('当前层补偿 ΔY', 'layer_delta_y', 'DBD76', 'OUT', 'real'),
            ('当前层补偿 ΔZ', 'layer_delta_z', 'DBD80', 'OUT', 'real'),
            ('当前层补偿 ΔX2', 'layer_delta_x2', 'DBD84', 'OUT', 'real'),
            ('当前层补偿 ΔY2', 'layer_delta_y2', 'DBD88', 'OUT', 'real'),
            ('当前层补偿 ΔZ2', 'layer_delta_z2', 'DBD92', 'OUT', 'real'),
        ),
    },
    {
        'key': 'product', 'number': 4, 'name': '泡棉视觉检测',
        'subtitle': 'DB2.DBX68.4 上升沿按配方检测时间录制并检测，结果写 DBX96.1',
        'phases': ('WAIT_PRODUCT', 'WAIT_MARK_RESET', 'WAIT_FOAM', 'WAIT_FOAM_RESET'),
        'points': (('2D 触发', 'foam_trigger', 'DBX68.4', 'IN', 'trigger'), ('泡棉检测结果', 'foam_ok', 'DBX96.1', 'OUT', 'result'),),
    },
    {
        'key': 'upload', 'number': 5, 'name': '装箱完成与 MES 上传',
        'subtitle': 'DB2.DBX68.5 / 68.6：分别上升沿上传料框 1 / 2',
        'phases': ('WAIT_BOXING', 'WAIT_BOXING_RESET', 'COMPLETED'),
        'points': (
            ('MES 封箱上传触发 1', 'boxing_trigger', 'DBX68.5', 'IN', 'trigger'),
            ('MES 封箱上传触发 2', 'boxing_trigger_2', 'DBX68.6', 'IN', 'trigger'),
        ),
    },
)


def _format_signal_value(value, kind):
    if value is None or value == '':
        return '—'
    if kind == 'result':
        return 'OK' if str(value).lower() in ('1', 'true', 'ok') else 'NG'
    if kind == 'lock':
        return '已锁定' if str(value).lower() in ('1', 'true') else '正常'
    if kind == 'real':
        try:
            return f'{float(value):+.3f} mm'
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def _build_station_snapshot(plc, plc_connected, heartbeat_age, cycle, recent_signals):
    from apps.workflow.listener import listener_running, listener_stopping
    from apps.workflow.models import StationPhase

    records_by_name = {}
    for record in recent_signals:
        records_by_name.setdefault(record.signal_name, record)

    phase = cycle.phase if cycle else ''
    effective_phase = cycle.resume_phase if cycle and phase == StationPhase.LOCKED else phase
    active_index = next(
        (index for index, scene in enumerate(PLC_SCENES) if effective_phase in scene['phases']),
        None,
    )
    if phase == StationPhase.COMPLETED:
        active_index = len(PLC_SCENES) - 1

    rack = cycle.rack if cycle and cycle.rack_id else None
    product = cycle.product if cycle and cycle.workflow_id else None
    overrides = {
        'rack_result': True if rack else None,
        'boxing_allowed': cycle.recipe_verified if cycle else None,
        'layer_delta_z': cycle.position_delta_z if cycle else None,
        'position_success': True if cycle and cycle.position_delta_z is not None else None,
        'product_barcode_valid': True if product else None,
        'mes_upload_success': cycle.mes_upload_success if cycle else None,
        'workstation_locked': cycle.is_locked if cycle else False,
    }

    scenes = []
    for index, definition in enumerate(PLC_SCENES):
        if phase == StationPhase.COMPLETED:
            scene_status = 'done'
        elif active_index is None:
            scene_status = 'pending'
        elif index < active_index:
            scene_status = 'done'
        elif index == active_index:
            scene_status = 'failed' if cycle and cycle.is_locked else 'active'
        else:
            scene_status = 'pending'
        interactions = []
        scene_time = None
        for label, name, address, direction, kind in definition['points']:
            record = records_by_name.get(name)
            value = overrides.get(name, record.signal_value if record else None)
            recorded_at = record.recorded_at if record else None
            if recorded_at and (scene_time is None or recorded_at > scene_time):
                scene_time = recorded_at
            interactions.append({
                'label': label, 'name': name, 'address': address,
                'direction': direction,
                'direction_label': 'PLC → 上位机' if direction == 'IN' else '上位机 → PLC',
                'value': _format_signal_value(value, kind),
                'raw_value': '—' if value is None else str(value),
                'kind': kind,
                'time': recorded_at.strftime('%H:%M:%S.%f')[:-3] if recorded_at else '—',
            })
        scenes.append({
            'key': definition['key'], 'number': definition['number'],
            'name': definition['name'], 'subtitle': definition['subtitle'],
            'status': scene_status,
            'status_label': {
                'pending': '等待', 'active': '执行中', 'done': '已完成', 'failed': '失败',
            }[scene_status],
            'time': scene_time.strftime('%H:%M:%S') if scene_time else '—',
            'interactions': interactions,
        })

    return {
        'connected': plc_connected,
        'connection_label': 'PLC 通信正常' if plc_connected else ('PLC 离线' if plc else 'PLC 未配置'),
        'address': plc.address if plc and plc.address else '—',
        'heartbeat_age': heartbeat_age,
        'last_seen': plc.last_seen_at.strftime('%H:%M:%S') if plc and plc.last_seen_at else '—',
        'global_running': listener_running(),
        'global_stopping': listener_stopping(),
        'phase': phase,
        'phase_label': cycle.get_phase_display() if cycle else '等待料框到位',
        'cycle_id': cycle.pk if cycle else None,
        'locked': bool(cycle and cycle.is_locked),
        'error': cycle.last_error if cycle else '',
        'rack_code': rack.rack_code if rack else '—',
        'product_code': product.product_code if product else '—',
        'progress': f'{cycle.loaded_quantity} / {cycle.planned_quantity}' if cycle else '0 / —',
        'scenes': scenes,
        'events': [
            {
                'time': record.recorded_at.strftime('%H:%M:%S.%f')[:-3] if record.recorded_at else '—',
                'direction': record.direction,
                'direction_label': 'PLC → 上位机' if record.direction == 'IN' else '上位机 → PLC',
                'name': record.signal_name,
                'value': record.signal_value,
            }
            for record in recent_signals[:8]
        ],
    }


def _get_plc_device():
    """获取PLC设备对象（取第一个PLC类型设备）。"""
    return Device.objects.filter(device_type=DeviceType.PLC, enabled=True).first()


def _inspection_log(result, passed, verdict):
    if result is None:
        return []
    task = result.vision_task
    entries = [(task.created_at, 'INFO', f'创建视觉任务 #{task.pk}')]
    if task.started_at:
        entries.append((task.started_at, 'INFO', '开始检测'))
    for image in task.images.all():
        if image.file:
            entries.append((image.created_at, 'INFO', f'保存{image.get_image_type_display()}：{image.file.name}'))
    entries.append((result.created_at, 'INFO' if passed else 'WARN', verdict))
    for message in (getattr(result, 'error_message', ''), getattr(result, 'plc_error_message', '')):
        if message:
            entries.append((result.created_at, 'ERROR', message))
    if task.finished_at:
        entries.append((task.finished_at, 'INFO', f'任务结束 · {task.get_status_display()}'))
    if task.error_message:
        entries.append((task.finished_at or task.updated_at, 'ERROR', task.error_message))
    return sorted(entries, key=lambda entry: entry[0])


def _rack_overlay(record, image):
    from math import isfinite

    width, height = image.width, image.height
    config = record.roi_data or {}
    result = (record.result_data or {}).get('result') or {}
    if not width or not height:
        return None
    regions, centers = [], []
    try:
        rw, rh = config.get('imageSize') or (width, height)
        sx, sy = width / float(rw), height / float(rh)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    for index, roi in enumerate(config.get('rois') or []):
        try:
            x, y = float(roi['x']) * sx, float(roi['y']) * sy
            w = float(roi.get('width', roi.get('w'))) * sx
            h = float(roi.get('height', roi.get('h'))) * sy
            if all(map(isfinite, (x, y, w, h))) and w > 0 and h > 0:
                number = {'P1_cross': 1, 'P2_cross': 2}.get(roi.get('target'), index + 1)
                regions.append(dict(x=x, y=y, w=w, h=h, number=number))
        except (KeyError, TypeError, ValueError):
            continue
    for number, pixel in enumerate(result.get('pixels') or [], 1):
        if isinstance(pixel, list) and len(pixel) == 2 and all(isinstance(v, (int, float)) and isfinite(v) for v in pixel):
            centers.append(dict(x=pixel[0], y=pixel[1], number=number))
    if regions or centers:
        return dict(width=width, height=height, regions=regions, centers=centers,
                    center_label='匹配中心' if result.get('success') else '候选中心')


def status(request):
    from datetime import datetime, time, timedelta

    from apps.vision.models import VisionTask

    section = request.GET.get('section')
    from .process_snapshot import enabled, snapshot as process_snapshot
    show_process = enabled()
    if section == 'process':
        response = JsonResponse(process_snapshot() if show_process else {'racks': []})
        response['Cache-Control'] = 'no-store'
        return response
    if section == 'log':
        from .inspection_events import log_response
        return log_response(request)

    today = timezone.localdate()
    start = timezone.make_aware(datetime.combine(today, time.min))
    end = timezone.make_aware(datetime.combine(today + timedelta(days=1), time.min))
    day_filter = {'created_at__gte': start, 'created_at__lt': end}
    tasks = VisionTask.objects.filter(is_production=True, **day_filter).order_by('-created_at', '-pk')
    rack_task = tasks.filter(task_type='RACK_LOCATING').first() if section != 'foam' else None
    rack = rack_task.rack_results.order_by('-created_at', '-pk').first() if rack_task else None
    rack_overlay = None
    rack_image = None
    if rack_task:
        images = rack_task.images.exclude(file='').order_by('-pk')
        rack_image = (images.filter(image_type='RESULT').first() or images.filter(image_type='DEPTH').first()
                      or images.filter(image_type='ORIGINAL').first())
        original = images.filter(image_type='ORIGINAL').first()
        if original and rack:
            rack_overlay = _rack_overlay(rack, original)
            if rack_overlay:
                rack_image = original
    rack_error = rack_task.error_message if rack_task else ''
    if not rack_error and rack and not rack.is_success:
        rack_error = rack.error_message or rack.error_code
    if not rack_error and rack_task and rack_task.status == 'FAILED':
        rack_error = '本次定位失败，任务未记录具体原因，请检查检测日志。'
    template = 'devices/status.html'
    if section in ('inspections', 'rack', 'foam'):
        template = 'devices/latest_inspections.html'
    context = {
        'show_process': show_process,
        'section': section, 'rack': rack, 'rack_task': rack_task, 'rack_image': rack_image, 'rack_overlay': rack_overlay,
        'rack_error': rack_error,
        'entries': [],
    }
    if not section or section == 'inspections':
        from django.http import HttpResponseBadRequest
        from .inspection_events import log_context
        try:
            context.update(log_context(request))
        except ValueError as exc:
            return HttpResponseBadRequest(str(exc))
    return render(request, template, context)


def alarm_records(request):
    return render(request, 'devices/alarm_records.html')


def signals(request):
    device_filter = request.GET.get('device', '').strip()
    direction_filter = request.GET.get('direction', '').strip()
    query = request.GET.get('q', '').strip()
    records = DeviceSignalRecord.objects.select_related('device').order_by('-recorded_at')
    if device_filter:
        records = records.filter(device__code=device_filter)
    if direction_filter:
        records = records.filter(direction=direction_filter)
    if query:
        records = records.filter(
            Q(signal_name__icontains=query) | Q(signal_value__icontains=query)
        )
    records = list(records[:200])
    for record in records:
        record.raw_payload_pretty = json.dumps(
            record.raw_payload or {}, ensure_ascii=False, indent=2, sort_keys=True,
        )
    return render(request, 'devices/signals.html', {
        'records': records,
        'devices': Device.objects.order_by('code'),
        'device_filter': device_filter,
        'direction_filter': direction_filter,
        'query': query,
    })


def plc_config(request):
    """PLC点位配置页面。"""
    plc = _get_plc_device()
    if request.method == 'POST':
        # 保存PLC连接参数到设备记录
        if plc and request.POST.get('action') == 'save_connection':
            plc.address = request.POST.get('address', plc.address)
            plc.protocol = request.POST.get('protocol', plc.protocol)
            rack_slot = request.POST.get('rack_slot', '0 / 1').replace(' ', '')
            try:
                rack, slot = [int(item) for item in rack_slot.split('/', 1)]
            except (TypeError, ValueError):
                rack, slot = 0, 1
            try:
                heartbeat_interval = int(request.POST.get('heartbeat_interval', 2))
            except (TypeError, ValueError):
                heartbeat_interval = 2
            plc.configuration = {
                **(plc.configuration or {}),
                'rack': rack,
                'slot': slot,
                'heartbeat_interval': max(1, min(10, heartbeat_interval)),
                'db_number': get_db_number(),
                'tcp_port': 102,
                'model': 'S7-1200',
            }
            plc.save(update_fields=['address', 'protocol', 'configuration', 'updated_at'])
    return render(request, 'devices/plc_config.html', {
        'plc': plc,
        'plc_points': get_points(),
    })


def api_plc_status(request):
    """Return one operator-facing station snapshot for the 2-second UI poll."""
    from apps.workflow.listener import listener_running, listener_stopping
    # The device overview only needs listener state, not production history.
    if request.GET.get('view') == 'controls':
        response = JsonResponse({
            'global_running': listener_running(),
            'global_stopping': listener_stopping(),
        })
        response['Cache-Control'] = 'no-store'
        return response
    plc = _get_plc_device()
    if not plc:
        return JsonResponse({
            'connected': False, 'connection_label': 'PLC 未配置',
            'global_running': listener_running(), 'global_stopping': listener_stopping(),
            'error': '未找到 PLC 设备配置', 'scenes': [], 'events': [],
        })

    # 最近10条信号记录
    recent_records = list(
        DeviceSignalRecord.objects
        .filter(device=plc)
        .order_by('-recorded_at')[:80]
    )

    # 心跳：距上次通信不超过10s视为在线
    is_connected = False
    heartbeat_age = None
    if plc.last_seen_at:
        delta = (timezone.now() - plc.last_seen_at).total_seconds()
        heartbeat_age = round(delta, 1)
        is_connected = delta < 10 and plc.status == DeviceStatus.ONLINE
    from apps.workflow.models import StationCycle
    cycle = (
        StationCycle.objects
        .select_related('rack__current_recipe', 'workflow__product')
        .order_by('-created_at').first()
    )
    return JsonResponse(_build_station_snapshot(
        plc, is_connected, heartbeat_age, cycle, recent_records,
    ))


def plc_debug(request):
    """PLC调试页面"""
    from apps.vision.models import RackLocationRecipe, VisionRecipe
    plc = _get_plc_device()
    return render(request, 'devices/plc_debug.html', {
        'plc': plc,
        'plc_points': get_points(),
        'db_number': get_db_number(),
        'foam_recipes': VisionRecipe.objects.filter(recipe_type='FOAM_2D', is_active=True).order_by('name'),
        'position_recipes': RackLocationRecipe.objects.filter(enabled=True).order_by('recipe_name'),
        'simulated': getattr(settings, 'AUTOMATIC_ORDER', {}).get('USE_SIMULATED_DEVICES', False),
    })


def api_plc_read(request):
    """读取PLC点位数据的API"""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': '仅支持POST请求'}, status=405)

    try:
        data = json.loads(request.body)
        point_name = data.get('point_name')

        if not point_name:
            return JsonResponse({'success': False, 'error': '缺少点位名称'})

        # 验证点位名称是否存在
        from apps.devices.plc_db100 import POINTS_BY_NAME
        if point_name not in POINTS_BY_NAME:
            return JsonResponse({'success': False, 'error': f'未知的点位名称: {point_name}'})

        point = POINTS_BY_NAME[point_name]

        # 读取PLC数据
        from apps.devices.services import get_plc_adapter

        adapter = None
        try:
            adapter = get_plc_adapter()
            value = adapter.read_point(point_name)
            return JsonResponse({
                'success': True,
                'point_name': point_name,
                'point_description': point.description,
                'data_type': point.data_type,
                'direction': point.direction,
                'offset': point.offset,
                'bit': point.bit,
                'db_number': get_db_number(),
                'value': value,
                'timestamp': timezone.now().strftime('%Y-%m-%d %H:%M:%S.%f')[:-3],
            })
        except Exception as e:
            return JsonResponse({
                'success': False,
                'error': f'读取失败: {str(e)}'
            })
        finally:
            _close_debug_plc(adapter)

    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': '无效的JSON数据'})
    except Exception as e:
        return JsonResponse({'success': False, 'error': f'服务器错误: {str(e)}'})


def _api_plc_write(request):
    """写入PLC点位数据的API"""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': '仅支持POST请求'}, status=405)

    try:
        data = json.loads(request.body)
        point_name = data.get('point_name')
        value = data.get('value')

        if not point_name:
            return JsonResponse({'success': False, 'error': '缺少点位名称'})

        if value is None:
            return JsonResponse({'success': False, 'error': '缺少写入值'})

        # 验证点位名称是否存在
        from apps.devices.plc_db100 import POINTS_BY_NAME
        if point_name not in POINTS_BY_NAME:
            return JsonResponse({'success': False, 'error': f'未知的点位名称: {point_name}'})

        point = POINTS_BY_NAME[point_name]

        # 检查点位方向（只能写入OUT方向的点位）
        if point.direction != 'OUT':
            return JsonResponse({
                'success': False,
                'error': f'该点位方向为 {point.direction}，只能写入 OUT 方向的点位'
            })

        # 写入PLC数据
        from apps.devices.services import get_plc_adapter

        adapter = None
        try:
            adapter = get_plc_adapter()

            # 类型转换和验证
            if point.data_type == 'BOOL':
                if isinstance(value, str) and value.strip().lower() in ('true', 'false', '1', '0'):
                    value = value.strip().lower() in ('true', '1')
                elif isinstance(value, bool):
                    pass
                elif type(value) is int and value in (0, 1):
                    value = bool(value)
                else:
                    raise ValueError('BOOL 仅支持 true/false 或 1/0')
            elif point.data_type == 'INT':
                value = int(value)
                if not (-32768 <= value <= 32767):
                    return JsonResponse({'success': False, 'error': 'INT 值必须在 -32768 到 32767 之间'})
            elif point.data_type == 'REAL':
                if isinstance(value, bool):
                    raise ValueError('REAL 必须为有限数值')
                value = float(value)
                if not math.isfinite(value):
                    raise ValueError('REAL 必须为有限数值')
                try:
                    value = struct.unpack('>f', struct.pack('>f', value))[0]
                except (OverflowError, struct.error):
                    raise ValueError('REAL 超出 32 位浮点数范围')
            elif point.data_type.startswith('STRING'):
                value = str(value)
                max_len = int(point.data_type.split('[')[1].rstrip(']'))
                if len(value) > max_len:
                    return JsonResponse({'success': False, 'error': f'字符串长度超过 {max_len}'})

            # 写入点位
            from .listener_logs import event
            db_number = get_db_number()
            event('plc', '人工调试请求', f'写入 {point_name}', '开始写入及回读', value=value, db=db_number, offset=point.offset, bit=point.bit)
            adapter.write_point(point_name, value)

            # 回读验证
            read_back = adapter.read_point(point_name)
            verified = read_back == value
            event('plc', '人工写入已发送', f'回读 {point_name}', '回读一致' if verified else '回读不一致，未确认成功',
                  level='INFO' if verified else 'ERROR', expected=value, actual=read_back, db=db_number, offset=point.offset)

            return JsonResponse({
                'success': verified,
                'verified': verified,
                'error': '' if verified else '写入已发送，但回读值不一致，请检查 PLC 程序或自动任务是否改写该点位',
                'point_name': point_name,
                'point_description': point.description,
                'data_type': point.data_type,
                'direction': point.direction,
                'offset': point.offset,
                'bit': point.bit,
                'db_number': db_number,
                'written_value': value,
                'read_back_value': read_back,
                'timestamp': timezone.now().strftime('%Y-%m-%d %H:%M:%S.%f')[:-3],
            })
        except ValueError as e:
            from .listener_logs import event
            event('plc', str(e), '处理人工写入请求', '校验或执行失败，未确认成功', level='ERROR', point=point_name)
            return JsonResponse({
                'success': False,
                'error': f'值类型转换失败: {str(e)}'
            })
        except Exception as e:
            from .listener_logs import event
            event('plc', str(e), '处理人工写入请求', '写入或回读失败，未确认成功', level='ERROR', point=point_name)
            return JsonResponse({
                'success': False,
                'error': f'写入失败: {str(e)}'
            })
        finally:
            _close_debug_plc(adapter)

    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': '无效的JSON数据'})
    except Exception as e:
        return JsonResponse({'success': False, 'error': f'服务器错误: {str(e)}'})


@traced
def api_plc_write(request):
    from .plc_position_debug import ownership, active, DebugBusy
    try:
        with ownership() as (state, save):
            if active(state):
                return JsonResponse({'success': False, 'error': '自动联调运行中，请先停止监听再手动写入'})
            return _api_plc_write(request)
    except DebugBusy as exc:
        return JsonResponse({'success': False, 'error': str(exc)})


@require_POST
def api_plc_position_debug(request, mode="position"):
    import secrets
    import time
    from .plc_position_debug import ownership, active, DebugBusy, step, capture_position
    from .services import get_plc_adapter
    from apps.vision.models import RackLocationRecipe, VisionRecipe
    from . import plc_foam_debug
    foam = mode == "foam"
    trigger_point = "foam_trigger" if foam else "position_trigger"
    trigger_address = "DB2.DBX68.4" if foam else "DB2.DBX68.3"
    try:
        data = json.loads(request.body)
        action = data.get('action')
        with ownership(mode=mode, stopping=action == 'stop') as (state, save):
            if action == 'start':
                if active(state):
                    raise ValueError('已有页面正在监听，请先在原页面停止或等待租约到期')
                recipe = (plc_foam_debug.get_recipe(int(data['recipe_id'])) if foam else
                          RackLocationRecipe.objects.get(pk=int(data['recipe_id']), enabled=True))
                layer = 0 if foam else int(data['layer_no'])
                if not foam and not 1 <= layer <= recipe.layer_count:
                    raise ValueError(f'层号必须在 1 到 {recipe.layer_count} 之间')
                plc = None
                try:
                    plc = get_plc_adapter()
                    trigger = bool(plc.read_point(trigger_point))
                except Exception as exc:
                    return JsonResponse({
                        'success': False,
                        'error': f'PLC通信检查失败，监听未启动：{exc}。请确认PLC已连接、IP及Rack/Slot正确，并检查DB2访问权限。此时尚未触发相机拍照。',
                    })
                finally:
                    _close_debug_plc(plc)
                state.clear()
                state.update(token=secrets.token_hex(24), mode=mode, recipe_id=recipe.pk, layer_no=layer,
                             phase='ARMING' if trigger else 'WAIT_TRIGGER', trigger=trigger,
                             count=0, expires=time.time()+15, done=False, ok=False,
                             message=(f'PLC通信正常，触发位为1；请先将{trigger_address}复位为0，再置1拍照'
                                      if trigger else f'PLC通信正常，触发位为0；等待PLC将{trigger_address}置1拍照'))
                save()
                return JsonResponse({'success': True, **state})
            if action not in ('poll', 'stop'):
                raise ValueError('不支持的操作')
            if not state.get('token') or not secrets.compare_digest(str(data.get('token', '')), state['token']):
                raise ValueError('监听会话已失效，请重新开始')
            if state.get('mode', 'position') != mode:
                raise ValueError('监听类型不匹配')
            if action == 'stop':
                state['expires'] = 0
                save()
                return JsonResponse({'success': True, 'stopped': True, 'message': '监听已停止，已完成的握手信号保留'})
            if not active(state):
                raise ValueError('监听已超时停止，请重新开始')
            plc = None
            try:
                plc = get_plc_adapter()
                with plc.maintain_heartbeat():
                    if foam:
                        plc_foam_debug.step(state, plc, plc_foam_debug.capture_foam, save)
                    else:
                        step(state, plc, capture_position, save)
            except Exception as exc:
                if state.get('phase') == 'WRITE_PENDING':
                    state.update(error=str(exc), message='PLC 通讯失败，保留本次结果，等待重连回写')
                else:
                    state.update(expires=0, error=str(exc), message='PLC 通讯失败，监听已停止')
                    save()
                    return JsonResponse({'success': False, 'error': str(exc), 'stopped': True})
            finally:
                _close_debug_plc(plc)
            state['expires'] = time.time()+15
            save()
            return JsonResponse({'success': True, **{k:v for k,v in state.items() if k != 'token'}})
    except DebugBusy as exc:
        return JsonResponse({'success': False, 'busy': True, 'error': str(exc)})
    except (ValueError, TypeError, KeyError, RackLocationRecipe.DoesNotExist, VisionRecipe.DoesNotExist) as exc:
        return JsonResponse({'success': False, 'error': str(exc)})


@require_POST
def api_plc_foam_debug(request):
    return JsonResponse({'success': False, 'error': '旧版单张泡棉联调接口已停用；68.4 按配方检测时间自动触发录像，请在检测页查看结果'}, status=410)


def api_plc_logs(request):
    from .listener_logs import cleanup
    from .models import PLCListenerLog, PLCLogWindow
    from apps.workflow.listener import listener_running, input_status, debug_status
    cleanup()
    category = request.GET.get('category', '')
    rows = PLCListenerLog.objects.all()
    if category in ('2d', '3d', 'mes', 'rack', 'connection', 'plc'):
        rows = rows.filter(category=category)
    alarms = PLCListenerLog.objects.filter(level='ERROR')
    from django.utils.dateparse import parse_date
    from django.utils import timezone
    from datetime import datetime, time, timedelta
    raw = request.GET.get('alarm_from', '').strip()
    try:
        if raw:
            day = parse_date(raw)
            if day is None:
                raise ValueError('日期格式无效，请按年、月、日选择')
            start = timezone.make_aware(datetime.combine(day, time.min))
            end = timezone.make_aware(datetime.combine(day + timedelta(days=1), time.min))
            alarms = alarms.filter(created_at__gte=start, created_at__lt=end)
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    window = PLCLogWindow.objects.get(pk=1)
    from . import plc_simulation
    from .plc_db100 import DEFAULT_OUTER_PROFILE, format_db_address, get_sim_db_profile
    active_profile = get_sim_db_profile() if plc_simulation.is_enabled() else DEFAULT_OUTER_PROFILE
    point_addresses = {
        pt.name: f'{format_db_address(pt.data_type, pt.offset, pt.bit, db_number=active_profile.db_number)} · '
                 f'{"Bool" if pt.data_type == "BOOL" else "String[20]" if pt.data_type == "STRING[20]" else pt.data_type}'
        for pt in active_profile.points if pt.direction == 'IN'
    }
    response = JsonResponse({'records': list(rows.order_by('-pk').values(
        'id', 'created_at', 'category', 'message', 'level', 'event_code', 'trace_id', 'cause', 'action', 'outcome', 'context')[:200]),
        'alarms': list(alarms.order_by('-pk').values(
            'id', 'created_at', 'category', 'message', 'level', 'event_code', 'trace_id')[:50]),
        'debug': debug_status(),
        'manual_simulation': plc_simulation.is_enabled(),
        'real_plc_auto': plc_simulation.is_real_plc_auto(),
        'sim_input_range': plc_simulation.input_range_summary(),
        'point_addresses': point_addresses,
        'inputs': input_status(), 'auto_start': settings.PLC_LISTENER_AUTO_START, 'running': listener_running(), 'next_clear_at': None})
    response['Cache-Control'] = 'no-store'
    return response


@require_http_methods(["GET", "POST"])
def settings_page(request):
    from . import plc_simulation
    from camera_network import load, save, DEFAULTS
    current = settings.AUTOMATIC_ORDER
    camera_values = load(settings.DATA_DIR) or {
        'rvc_ip': current.get('RVC_CAMERA', {}).get('CAMERA_IP') or DEFAULTS['rvc_ip'],
        'hik_ip': current.get('HIK_CAMERA', {}).get('CAMERA_IP') or DEFAULTS['hik_ip'],
    }
    camera_error = ''
    camera_saved = False
    if request.method == 'POST':
        camera_values = {key: request.POST.get(key, '') for key in DEFAULTS}
        try:
            camera_values = save(settings.DATA_DIR, camera_values)
            camera_saved = True
        except ValueError as exc:
            camera_error = str(exc)
        except OSError:
            logger.exception('保存相机网络配置失败')
            camera_error = '保存失败，请检查软件数据目录的写入权限后重试'
    return render(request, 'devices/settings.html', {
        'camera_values': camera_values,
        'camera_error': camera_error,
        'camera_saved': camera_saved,
        'manual_simulation': plc_simulation.is_enabled(),
        'real_plc_auto': plc_simulation.is_real_plc_auto(),
        'sim_input_range': plc_simulation.input_range_summary(),
    })


def plc_simulation_page(request):
    from . import plc_simulation
    return render(request, 'devices/plc_simulation.html', {
        'snapshot': plc_simulation.get_snapshot(),
    })


def _recent_simulation_logs():
    from .listener_logs import cleanup
    from .models import PLCListenerLog
    try:
        cleanup()
    except Exception:
        pass
    return list(
        PLCListenerLog.objects
        .exclude(category='connection')
        .order_by('-pk')
        .values('id', 'created_at', 'category', 'level', 'message', 'event_code')[:25]
    )


@require_http_methods(["GET", "POST"])
def api_plc_simulation(request):
    from . import plc_simulation

    if request.method == 'GET':
        response = JsonResponse({
            'success': True,
            **plc_simulation.get_snapshot(),
            'logs': _recent_simulation_logs(),
        })
        response['Cache-Control'] = 'no-store'
        return response

    if request.content_type and 'application/json' in request.content_type:
        try:
            payload = json.loads(request.body.decode('utf-8') or '{}')
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JsonResponse({'success': False, 'error': '无效的 JSON 请求数据'}, status=400)
        if not isinstance(payload, dict):
            return JsonResponse({'success': False, 'error': '请求体必须为 JSON 对象'}, status=400)
    else:
        payload = request.POST

    action = str(payload.get('action') or '').strip()
    try:
        if action == 'enable':
            snapshot = plc_simulation.enable_simulation(reset=True)
            msg = (
                f'当前已在「自动读取真实 PLC」模式（{snapshot["input_range"]}），已保留真实 PLC 调试监听'
                if snapshot.get('real_plc_auto') else
                '已停止外边 PLC 自动模式，进入本页手动模拟模式'
            )
            data = {'success': True, 'message': msg, **snapshot}
        elif action == 'enable_real_plc':
            snapshot = plc_simulation.enable_real_plc_auto()
            data = {
                'success': True,
                'message': f'已开启「自动读取真实 PLC」，正在监听本页 DB 输入点位 {snapshot["input_range"]}（与外边 {snapshot["outer_db_range"]} 隔离）',
                **snapshot,
            }
        elif action == 'disable_real_plc':
            snapshot = plc_simulation.disable_real_plc_auto()
            data = {
                'success': True,
                'message': '已取消「自动读取真实 PLC」，退回本页手动模拟模式；如需恢复外边正式自动模式，请点击「停止手动模拟，恢复自动模式」',
                **snapshot,
            }
        elif action == 'disable':
            snapshot = plc_simulation.disable_simulation()
            data = {'success': True, 'message': '已停止本页模式，恢复外边正式 PLC 自动模式（DB2.DBB0～69）', **snapshot}
        elif action == 'reset':
            snapshot = plc_simulation.reset_inputs()
            data = {'success': True, 'message': '已清空所有条码并将全部布尔位复位为 false', **snapshot}
        elif action == 'set':
            key = str(payload.get('key') or '').strip()
            result = plc_simulation.set_input_value(key, payload.get('value', ''))
            snapshot = result.pop('snapshot')
            data = {
                'success': True,
                'message': f'已写入 {result["label"]}（{result["db2_address"]}）= {result["value"] if result["value"] != "" else "空"}',
                'changed': result,
                **snapshot,
            }
        elif action == 'toggle':
            key = str(payload.get('key') or '').strip()
            result = plc_simulation.toggle_input_value(key)
            snapshot = result.pop('snapshot')
            prev_text = 'true' if result['previous'] else 'false'
            curr_text = 'true' if result['value'] else 'false'
            data = {
                'success': True,
                'message': f'已翻转 {result["label"]}（{result["db2_address"]}）：{prev_text} → {curr_text}',
                'changed': result,
                **snapshot,
            }
        elif action == 'pulse':
            key = str(payload.get('key') or '').strip()
            duration_ms = payload.get('duration_ms', 350)
            result = plc_simulation.pulse_input_value(key, duration_ms=duration_ms)
            snapshot = result.pop('snapshot')
            data = {
                'success': True,
                'message': f'已发送脉冲 {result["label"]}（{result["db2_address"]}）：false → true → false（约 {result["duration_ms"]}ms 后自动复位）',
                'changed': result,
                **snapshot,
            }
        elif action == 'update_addresses':
            result = plc_simulation.update_db_addresses(
                db_number=payload.get('db_number'),
                inputs=payload.get('inputs'),
                outputs=payload.get('outputs'),
            )
            snapshot = result.pop('snapshot')
            data = {
                'success': True,
                'message': f'已保存 DB{result["db_number"]} 地址配置（缓冲区 {result["db_size"]} 字节），已立即生效',
                'changed': result,
                **snapshot,
            }
        elif action == 'shift_addresses':
            result = plc_simulation.shift_db_addresses(
                base_offset=payload.get('base_offset'),
                db_number=payload.get('db_number'),
            )
            snapshot = result.pop('snapshot')
            data = {
                'success': True,
                'message': f'已按起始字节 +{result["base_offset"]} 平移 DB{result["db_number"]} 全部点位地址并保存',
                'changed': result,
                **snapshot,
            }
        elif action == 'reset_addresses':
            result = plc_simulation.reset_db_addresses()
            snapshot = result.pop('snapshot')
            data = {
                'success': True,
                'message': '已恢复本页默认 DB2 调试地址（输入 DB2.DBB102～171，输出 DB2.DBX70.0～DBW100）',
                'changed': result,
                **snapshot,
            }
        else:
            return JsonResponse({'success': False, 'error': f'不支持的操作：{action or "空"}'}, status=400)
    except ValueError as exc:
        return JsonResponse({'success': False, 'error': str(exc)}, status=400)
    except RuntimeError as exc:
        return JsonResponse({'success': False, 'error': str(exc)}, status=409)
    except Exception as exc:
        logger.exception('PLC 手动模拟接口操作失败')
        return JsonResponse({'success': False, 'error': f'操作失败：{exc}'}, status=500)

    data['logs'] = _recent_simulation_logs()
    response = JsonResponse(data)
    response['Cache-Control'] = 'no-store'
    return response


@require_POST
def api_plc_listener_debug(request):
    from apps.workflow.listener import set_debug_enabled
    raw = request.POST.get('enabled')
    if raw not in ('true', 'false'):
        return JsonResponse({'error': '请选择调试开关状态'}, status=400)
    enabled = raw == 'true'
    if enabled:
        return JsonResponse({'error': '双料框协议仅允许上升沿触发，不支持高电平重复提交'}, status=409)
    state = set_debug_enabled(enabled)
    from .listener_logs import record
    record('connection', '已恢复正常 PLC 上升沿触发逻辑')
    return JsonResponse(state)
