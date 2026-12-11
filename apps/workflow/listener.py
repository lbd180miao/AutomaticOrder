"""Server-owned PLC polling; never starts during migrations or packaging."""
import atexit
import logging
from log_storage import DailyLevelHandler
import threading
import time
import uuid
from pathlib import Path

from django.conf import settings
from django.db import close_old_connections

from apps.devices.plc_db100 import PLC_SCAN_INTERVAL

logger = logging.getLogger('plc_listener')
_lock = threading.Lock()
_stop = threading.Event()
_thread = None
_input_status = {}
_atexit_registered = False
_debug_lock = threading.Lock()
_debug_enabled = False
_debug_generation = uuid.uuid4().hex


def debug_status():
    with _debug_lock:
        return {'enabled': _debug_enabled, 'generation': _debug_generation}


def set_debug_enabled(enabled):
    global _debug_enabled, _debug_generation
    with _debug_lock:
        if _debug_enabled != enabled:
            _debug_enabled = enabled
            _debug_generation = uuid.uuid4().hex
        return {'enabled': _debug_enabled, 'generation': _debug_generation}



def publish_inputs(sample=None, error='', warnings=None):
    from django.utils import timezone
    global _input_status
    values = dict(_input_status.get('values', {}))
    if sample is not None:
        values.update({name: value for name, value in sample.items()
                       if value is not None and name not in (warnings or {})})
    elif not error:
        values = {}
    _input_status = {
        # Display cache only. Workflow consumes raw sampler samples, never this cache.
        'values': values,
        'error': error,
        'warnings': dict(warnings or {}),
        'checked_at': timezone.now().isoformat(),
        'sampled_at': time.monotonic(),
    }


def input_status():
    return dict(_input_status)


class PLCInputSampler:
    """Keep sampling while the workflow is busy capturing/calculating images."""
    def __init__(self, plc, interval=PLC_SCAN_INTERVAL):
        from collections import deque
        self.plc = plc
        self.interval = interval
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.changed = threading.Event()
        plc.tick_heartbeat()
        self.latest = plc.read_listener_snapshot()
        self.warnings = dict(getattr(plc, 'last_decode_warnings', None) or {})
        publish_inputs(self.latest, warnings=self.warnings)
        self.samples = deque([self.latest], maxlen=256)
        self.error = None
        self.thread = threading.Thread(target=self._run, name='plc-inputs', daemon=True)
        self.heartbeat_thread = threading.Thread(
            target=self._heartbeat, name='plc-heartbeat', daemon=True)
        self.heartbeat_thread.start()
        self.thread.start()

    def _heartbeat(self):
        # Add 20ms margin so Windows timer/time.time() granularity never wakes
        # slightly before heartbeat_interval and causes tick_heartbeat() to skip.
        interval = max(0.1, float(getattr(self.plc, 'heartbeat_interval', 0.5) or 0.5))
        while not self.stop.wait(interval + 0.02):
            try:
                self.plc.tick_heartbeat()
            except Exception as exc:
                if not self.stop.is_set():
                    publish_inputs(error=str(exc))
                    from apps.devices.heartbeat_status import publish_error
                    publish_error(exc)
                with self.lock:
                    self.error = exc
                    self.changed.set()
                return

    def _run(self):
        while not self.stop.wait(self.interval):
            try:
                sample = self.plc.read_listener_snapshot()
                warnings = dict(getattr(self.plc, 'last_decode_warnings', None) or {})
                if not self.stop.is_set():
                    publish_inputs(sample, warnings=warnings)
                with self.lock:
                    if sample != self.latest or warnings != self.warnings:
                        if sample != self.latest:
                            self.samples.append(sample)
                        self.changed.set()
                    self.latest = sample
                    self.warnings = warnings
            except Exception as exc:
                if not self.stop.is_set():
                    publish_inputs(error=str(exc))
                with self.lock:
                    self.error = exc
                    self.changed.set()
                return

    def latest_warnings(self):
        with self.lock:
            return dict(self.warnings)

    def drain(self):
        with self.lock:
            # Deliver already observed edges before reporting a later disconnect.
            # Otherwise a low/high pulse during camera work can vanish on reconnect.
            if self.error is not None and not self.samples:
                raise self.error
            samples = list(self.samples) or [self.latest]
            self.samples.clear()
            self.changed.clear()
            return samples

    def close(self):
        self.stop.set()
        self.changed.set()
        self.thread.join(timeout=3.0)
        self.heartbeat_thread.join(timeout=3.0)


def sync_decode_warnings(incidents, warned_points, warnings):
    """Record throttled single-point barcode decode warnings without disconnecting PLC."""
    warnings = dict(warnings) if isinstance(warnings, dict) else {}
    if not warnings and not warned_points:
        return set()
    for name, msg in warnings.items():
        incidents.observe(
            f'plc.decode.{name}',
            'invalid',
            'plc',
            msg,
            '忽略该异常条码并保持 PLC 连接，其他点位继续监听',
            '请检查 PLC 中该条码点位的写入格式',
            level='WARN',
            point=name,
        )
        if name not in warned_points:
            logger.warning('PLC 单点解码异常（已忽略，不断开连接）：%s', msg)
    for name in list(warned_points - set(warnings)):
        incidents.observe(
            f'plc.decode.{name}',
            'ok',
            'plc',
            f'{name} 条码格式恢复正常',
            '恢复该点位条码解析',
            '监听运行中',
            level='INFO',
            point=name,
        )
        logger.info('PLC 单点解码恢复正常：%s', name)
    return set(warnings)


def poll_loop(stop, interval, retry_interval, factory=None):
    if factory is None:
        from .station_service import StationWorkflowService
        factory = StationWorkflowService
    from apps.devices.listener_logs import record, cleanup
    from apps.devices.repeated_events import RepeatedEvents
    from apps.devices.health import _same_device_status_logged_today
    incidents = RepeatedEvents(emit_summaries=False)
    warned_points = set()
    service = None
    previous_phase = None
    connection_reported = False
    plc_addr = ''
    last_error = None
    last_error_at = 0.0
    last_cleanup_at = 0.0
    failure_count = 0
    try:
        while not stop.is_set():
            delay = max(PLC_SCAN_INTERVAL, interval)
            try:
                close_old_connections()
                now_mono = time.monotonic()
                if now_mono - last_cleanup_at >= 60.0:
                    cleanup()
                    last_cleanup_at = now_mono
                if service is None:
                    service = factory()
                    transport = service.plc.transport
                    plc_addr = str(getattr(transport, 'address', '') or '')
                    logger.debug('PLC 监听目标 %s:%s Rack=%s Slot=%s DB=%s',
                                getattr(transport, 'address', 'memory'),
                                getattr(transport, 'tcp_port', 102),
                                getattr(transport, 'rack', 0), getattr(transport, 'slot', 1),
                                getattr(service.plc, 'db_number', 2))
                    service.input_sampler = PLCInputSampler(service.plc)
                cycle, changed = service.poll_once()
                sampler_ref = getattr(service, 'input_sampler', None)
                if sampler_ref is not None:
                    if not getattr(service, 'last_scan_succeeded', False) and sampler_ref.error is not None:
                        raise sampler_ref.error
                    warned_points = sync_decode_warnings(
                        incidents,
                        warned_points,
                        sampler_ref.latest_warnings(),
                    )
                if not connection_reported and getattr(service, 'last_scan_succeeded', False):
                    if ('plc.connection' not in incidents.states
                            and _same_device_status_logged_today('plc', 'online', plc_addr)):
                        from apps.devices.log_context import new_trace
                        incidents.states['plc.connection'] = dict(
                            state='online', count=1, start=now_mono, reported=now_mono,
                            level='INFO', trace=new_trace(),
                        )
                    else:
                        incidents.observe('plc.connection', 'online', 'connection', 'PLC 扫描成功',
                                          '恢复输入扫描和业务分派', '监听运行中',
                                          device='plc', device_name='PLC', address=plc_addr, device_state='online')
                    logger.info('PLC 扫描成功，监听运行中（此前连续失败 %s 次）', failure_count)
                    last_error = None
                    failure_count = 0
                    connection_reported = True
                phase = (cycle.pk, cycle.phase) if cycle else None
                if changed or phase != previous_phase:
                    logger.info('PLC 工位状态 %s changed=%s', phase, changed)
                    previous_phase = phase
            except Exception as exc:
                if stop.is_set():
                    break
                publish_inputs(error=str(exc))
                from apps.devices.heartbeat_status import publish_error
                publish_error(exc)
                failure_count += 1
                if ('plc.connection' not in incidents.states
                        and _same_device_status_logged_today('plc', 'offline', plc_addr)):
                    from apps.devices.log_context import new_trace
                    incidents.states['plc.connection'] = dict(
                        state='offline', count=1, start=time.monotonic(), reported=time.monotonic(),
                        level='ERROR', trace=new_trace(),
                    )
                else:
                    incidents.observe('plc.connection', 'offline', 'connection', str(exc),
                                      '暂停扫描并安排重连', f'{retry_interval} 秒后重试，其他服务继续', level='ERROR',
                                      device='plc', device_name='PLC', address=plc_addr, device_state='offline')
                error_key = (type(exc), str(exc))
                now = time.monotonic()
                if error_key != last_error or now - last_error_at >= 60:
                    message = (f'PLC 监听失败，{retry_interval} 秒后重连'
                               f'（连续失败 {failure_count} 次，同类告警每 60 秒汇总）：{exc}')
                    logger.error(message, exc_info=not isinstance(exc, (ConnectionError, TimeoutError)))
                    last_error, last_error_at = error_key, now
                if service is not None:
                    try:
                        service.devices.mark_offline(service.plc_device_code)
                    except Exception:
                        logger.exception('更新 PLC 离线状态失败')
                    try:
                        if getattr(service, 'input_sampler', None):
                            service.input_sampler.close()
                        if callable(getattr(service, 'close', None)):
                            service.close()
                        service.plc.disconnect()
                    except Exception:
                        logger.exception('关闭 PLC 连接失败')
                service = None
                previous_phase = None
                connection_reported = False
                delay = max(PLC_SCAN_INTERVAL, retry_interval)
            finally:
                close_old_connections()
            sampler = getattr(service, 'input_sampler', None) if service is not None else None
            if sampler is not None and getattr(service, 'last_scan_succeeded', False):
                sampler.changed.wait(delay)
            else:
                stop.wait(delay)
    finally:
        if service is not None:
            try:
                if getattr(service, 'input_sampler', None):
                    service.input_sampler.close()
                if callable(getattr(service, 'close', None)):
                    service.close()
                service.plc.disconnect()
            except Exception:
                logger.exception('停止 PLC 连接失败')
        close_old_connections()


def listener_running():
    with _lock:
        thread = _thread
        return thread is not None and thread.is_alive() and not _stop.is_set()


def listener_stopping():
    with _lock:
        thread = _thread
        return thread is not None and thread.is_alive() and _stop.is_set()


def _start_thread_locked():
    global _thread, _atexit_registered
    import param_storage
    log_path = param_storage.runtime_data_dir(settings.DATA_DIR) / 'logs' / 'plc-listener.log'
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if not logger.handlers:
        handler = DailyLevelHandler(log_path.parent, log_path.name)
        handler.setFormatter(logging.Formatter('[%(asctime)s] %(levelname)s %(message)s'))
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    set_debug_enabled(False)
    _stop.clear()
    publish_inputs()
    _thread = threading.Thread(target=poll_loop, args=(_stop, PLC_SCAN_INTERVAL, 5.0),
                               name='plc-listener', daemon=True)
    _thread.start()
    if not _atexit_registered:
        atexit.register(stop_listener)
        _atexit_registered = True
    logger.info('后台 PLC 监听已启动；扫描间隔 0.02 秒（输入变化立即唤醒分派），失败重连间隔 5 秒')


def start_listener(*, manual=False):
    if not manual and not getattr(settings, 'PLC_LISTENER_AUTO_START', False):
        return
    with _lock:
        if _thread is not None and _thread.is_alive():
            return
        _start_thread_locked()


def stop_listener(*, wait=True):
    with _lock:
        set_debug_enabled(False)
        _stop.set()
        thread = _thread
    if wait and thread is not None:
        thread.join(timeout=3)
