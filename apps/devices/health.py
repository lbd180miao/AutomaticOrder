"""Per-process, single-flight heartbeat snapshots; no production writes."""
import json
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

from django.conf import settings
from .models import Device

INTERVAL = 1
STALE_AFTER = 5
_lock = threading.Lock()
_entries = {}


def _isolated(payload):
    command = ([sys.executable, '--hik-capture'] if getattr(sys, 'frozen', False)
               else [sys.executable, '-m', 'apps.devices.adapters.hik_capture_worker'])
    try:
        result = subprocess.run(command + [json.dumps(dict(payload, health_probe=True))],
                                cwd=str(settings.BASE_DIR), capture_output=True, text=True,
                                encoding='utf-8', errors='replace', timeout=12 if payload.get('kind') == 'plc' else 7,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except subprocess.TimeoutExpired:
        raise RuntimeError('设备检测超时：PLC 检测上限 12 秒，相机检测上限 7 秒；设备或 SDK 未响应，请检查网络和驱动')
    for line in reversed(result.stdout.splitlines()):
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if not data.get('success'):
            raise RuntimeError(data.get('error', '设备检测失败'))
        return data
    raise RuntimeError(f'检测进程异常退出（{result.returncode}）：{result.stderr[-500:]}')


def _probe(spec):
    if spec.get('blocked'):
        return {'state': spec['blocked'], 'detail': spec['reason']}
    if spec['kind'] == 'external':
        from apps.mes.remote_client import health
        health()
        return {'state': 'online', 'detail': '外部电脑通信服务在线，可接收请求并返回结果'}
    if spec['simulated']:
        return {'state': 'simulated', 'detail': '已启用模拟模式，未检测真实硬件'}
    if spec['kind'] == 'rvc':
        from apps.rvc_camera.client import RvcCameraClient
        client = RvcCameraClient(base_url=spec['service_url'], timeout=3)
        try:
            data = client._get('/status', timeout=2)
            discovered = client._get('/find_devices?heartbeat=1', timeout=2).get('devices', [])
            target = data.get('device') or {}
            ip = spec.get('camera_ip') or target.get('ip')
            sn = spec.get('serial') or target.get('sn')
            if not (ip or sn) or not any(
                (not ip or item.get('ip') == ip) and (not sn or item.get('sn') == sn)
                for item in discovered
            ):
                raise RuntimeError('实时设备发现未找到目标 3D 相机，已判定离线')
        finally:
            client._session.close()
        if not data.get('connected'):
            raise RuntimeError('3D 相机服务可访问，但相机未连接。' + (data.get('last_error') or '请检查供电、网络及相机连接配置'))
        return {'state': 'online', 'detail': 'RVC 服务正常，SDK 报告相机已连接'}
    return {'state': 'online', **_isolated(spec)}


def _run(key, spec):
    try:
        result = _probe(spec)
    except Exception as exc:
        result = {'state': 'offline', 'detail': str(exc)}
    now = time.monotonic()
    stamp = datetime.now(timezone.utc).isoformat()
    with _lock:
        entry = _entries[key]
        previous_result = entry.get('result')
        entry.update(result=result, completed=now, checked_at=stamp, running=False)
        if result['state'] == 'online':
            entry['last_online'] = stamp

    if result['state'] != (previous_result or {}).get('state'):
        from django.db import close_old_connections
        from .listener_logs import record
        try:
            label = {'online': '连接成功', 'offline': '检测到断线', 'simulated': '模拟模式',
                     'disabled': '已禁用', 'unconfigured': '未配置'}.get(result['state'], result['state'])
            record('connection', f"{spec['name']} {spec['address']}：{label}；{result.get('detail', '')}")
        finally:
            close_old_connections()


def snapshot():
    conf = settings.AUTOMATIC_ORDER
    plcs = Device.objects.filter(device_type='PLC').order_by('code')
    plc = plcs.filter(enabled=True).first() or plcs.first()
    cfg = (plc.configuration or {}) if plc else {}
    rvc, hik = conf.get('RVC_CAMERA', {}), conf.get('HIK_CAMERA', {})
    specs = [dict(kind='plc', name='PLC', address=plc.address if plc else '',
                  connection={k: cfg.get(k, v) for k, v in [('rack', 0), ('slot', 1), ('tcp_port', 102)]}),
             dict(kind='rvc', name='RVC 3D 相机', address=rvc.get('CAMERA_IP') or rvc.get('CAMERA_SN') or '',
                  camera_ip=rvc.get('CAMERA_IP') or '', serial=rvc.get('CAMERA_SN') or '',
                  service_url=rvc.get('SERVICE_URL') or 'http://127.0.0.1:8001'),
             dict(kind='hik', name='海康 2D 相机', address=hik.get('CAMERA_IP') or '',
                  serial=hik.get('SERIAL_NUMBER') or '', sdk_lib_dir=str(hik.get('SDK_LIB_DIR') or ''))]
    if not plc or not plc.address:
        specs[0].update(blocked='unconfigured', reason='未配置 PLC IP，请在连接与点位配置中设置')
    elif not plc.enabled:
        specs[0].update(blocked='disabled', reason='PLC 已在设备配置中禁用')
    elif (plc.protocol or 'S7').upper() not in ('S7', 'S7COMM'):
        specs[0].update(blocked='unconfigured', reason=f'不支持的 PLC 协议：{plc.protocol}，需要 S7')
    from apps.mes.remote_client import config as gateway_config
    try:
        gateway_address = gateway_config()['gateway_url']
        specs.append(dict(kind='external', name='外部电脑', address=gateway_address))
    except (OSError, ValueError, KeyError):
        specs.append(dict(kind='external', name='外部电脑', address='192.168.3.10:8001',
                          blocked='unconfigured', reason='未配置外部电脑通信地址或认证，请检查 agv_gateway.json'))
    rows = []
    with _lock:
        for spec in specs:
            if spec['kind'] == 'plc':
                from . import plc_simulation
                if plc_simulation.is_real_plc_auto():
                    from apps.workflow.listener import listener_running, input_status
                    sample = input_status()
                    age = time.monotonic() - sample.get('sampled_at', 0)
                    addr_range = plc_simulation.input_range_summary()
                    if not listener_running():
                        state, detail = 'offline', f'本页真实 PLC 自动读取（{addr_range}）监听未运行'
                    elif sample.get('error'):
                        state, detail = 'offline', f'本页真实 PLC（{addr_range}）读取失败，正在重连：' + sample['error']
                    elif age > STALE_AFTER or not sample.get('values'):
                        state, detail = 'offline', f'本页真实 PLC（{addr_range}）未收到有效采样或已超时'
                    else:
                        state, detail = 'online', f'本页真实 PLC 自动读取正常（监听 {addr_range}，与外边 DB2.DBB0～69 隔离）'
                        warnings = sample.get('warnings') or {}
                        if warnings:
                            detail += '；注意（已忽略异常条码，未断连）：' + '；'.join(warnings.values())
                    rows.append(dict(
                        name=spec['name'], kind='plc',
                        address=f'{spec["address"]}（{addr_range}）',
                        state=state, detail=detail,
                        checked_at=sample.get('checked_at') or datetime.now(timezone.utc).isoformat(),
                        last_online=sample.get('checked_at') if state == 'online' else None,
                    ))
                    continue
                if plc_simulation.is_enabled():
                    from apps.workflow.listener import listener_running, input_status
                    sample = input_status()
                    running = listener_running()
                    addr_range = plc_simulation.input_range_summary()
                    detail = (
                        f'已启用 PLC 手动模拟模式，真实 PLC 自动模式已停止；当前使用本地模拟 {addr_range} 驱动业务流程'
                        if running else
                        '已启用 PLC 手动模拟模式，模拟监听未运行'
                    )
                    rows.append(dict(
                        name=spec['name'], kind='plc',
                        address=f'手动模拟 ({addr_range})',
                        state='simulated', detail=detail,
                        checked_at=sample.get('checked_at') or datetime.now(timezone.utc).isoformat(),
                        last_online=sample.get('checked_at'),
                    ))
                    continue
            spec['simulated'] = spec['kind'] != 'external' and conf.get('USE_SIMULATED_DEVICES', False)
            if spec['kind'] == 'plc' and not spec.get('blocked') and not spec['simulated']:
                from apps.workflow.listener import listener_running, input_status
                if listener_running():
                    sample = input_status()
                    age = time.monotonic() - sample.get('sampled_at', 0)
                    if sample.get('error'):
                        state, detail = 'offline', '后台 PLC 读取失败，正在重连：' + sample['error']
                    elif age > STALE_AFTER or not sample.get('values'):
                        state, detail = 'offline', '未收到有效 PLC 采样或采样已超时，已判定离线'
                    else:
                        state, detail = 'online', '后台 PLC 九项读取正常（复用监听采样，不另建 S7 连接）'
                        warnings = sample.get('warnings') or {}
                        if warnings:
                            detail += '；注意（已忽略异常条码，未断连）：' + '；'.join(warnings.values())
                    rows.append(dict(name=spec['name'], kind='plc', address=spec['address'],
                                     state=state, detail=detail, checked_at=sample.get('checked_at'),
                                     last_online=sample.get('checked_at') if state == 'online' else None))
                    continue
            key = json.dumps(spec, sort_keys=True)
            entry = _entries.setdefault(key, dict(running=False, completed=0, checked_at=None, last_online=None))
            age = time.monotonic() - entry['completed']
            if not entry['running'] and age >= INTERVAL:
                entry['running'] = True
                threading.Thread(target=_run, args=(key, spec), daemon=True).start()
            result = dict(entry.get('result') or {'state': 'offline', 'detail': '尚未检测到设备，后台持续检测中'})
            if entry['completed'] and age > STALE_AFTER:
                result.update(state='offline', detail='设备心跳已超时，已判定离线，后台持续检测中')
            rows.append(dict(dict(name=spec['name'], kind=spec['kind'], address=spec['address'] or spec.get('serial') or '未配置',
                                  checked_at=entry['checked_at'], last_online=entry['last_online']), **result))
    return {'devices': rows, 'interval': INTERVAL}


_monitor_lock = threading.Lock()
_monitor_thread = None
_monitor_stop = threading.Event()


def _monitor_loop():
    from django.db import close_old_connections
    import logging
    while not _monitor_stop.is_set():
        try:
            close_old_connections()
            snapshot()
        except Exception:
            logging.getLogger(__name__).exception('持续设备检测失败，下一轮自动重试')
        finally:
            close_old_connections()
        _monitor_stop.wait(INTERVAL)


def start_monitor():
    global _monitor_thread
    with _monitor_lock:
        if _monitor_thread is not None and _monitor_thread.is_alive():
            return
        _monitor_stop.clear()
        _monitor_thread = threading.Thread(target=_monitor_loop, daemon=True, name='device-health')
        _monitor_thread.start()


def stop_monitor():
    _monitor_stop.set()
