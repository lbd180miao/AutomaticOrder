"""In-memory manual PLC simulation mode for self-debugging the station workflow.

When enabled, real S7 PLC auto-polling is stopped and replaced by a shared
byte-accurate DB2 memory buffer controlled from the web debug table.
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
import threading
import time
from typing import Any

from django.conf import settings
from django.utils import timezone

from .adapters.plc import MemoryPLCTransport, PLCAdapter
from .plc_db100 import (
    DB100Point,
    DBMappingProfile,
    DEFAULT_DB_NUMBER,
    DEFAULT_OUTER_PROFILE,
    DEFAULT_POINTS_BY_NAME,
    DEFAULT_RESERVED_INPUT_POINTS,
    DEFAULT_SIM_PROFILE,
    address_prefix,
    decode_value,
    encode_value,
    format_db_address,
    format_offset_text,
    get_sim_db_profile,
    is_custom_sim_mapping,
    load_sim_db_mapping,
    reset_sim_db_mapping,
    save_sim_db_mapping,
    shift_sim_db_mapping,
    validate_distinct_from_outer_db,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SimInputPoint:
    key: str
    label: str
    data_type: str
    codec_type: str
    sim_address: str
    db_offset: int
    db_bit: int
    db_size: int
    db2_address: str
    active_in_workflow: bool
    note: str
    supports_pulse: bool = True

    def as_db_point(self) -> DB100Point:
        return DB100Point(
            name=self.key,
            offset=self.db_offset,
            data_type=self.codec_type,
            direction='IN',
            description=self.label,
            size=self.db_size,
            bit=self.db_bit,
        )


SIM_INPUT_POINTS: tuple[SimInputPoint, ...] = (
    SimInputPoint(
        key='product_barcode',
        label='当前产品条码',
        data_type='String[20]',
        codec_type='STRING[20]',
        sim_address='102.0',
        db_offset=0,
        db_bit=0,
        db_size=22,
        db2_address='DB2.DBB0',
        active_in_workflow=True,
        note='先写入条码，再翻转「扫码完成」为 true 锁定本次产品条码',
    ),
    SimInputPoint(
        key='scan_complete',
        label='扫码完成',
        data_type='Bool',
        codec_type='BOOL',
        sim_address='124.0',
        db_offset=22,
        db_bit=0,
        db_size=1,
        db2_address='DB2.DBX22.0',
        active_in_workflow=True,
        note='false → true 上升沿读取并锁定当前产品条码（允许同码重扫）；按当前为 true 的料箱工作状态立即绑定并上传 MES',
    ),
    SimInputPoint(
        key='rack_barcode',
        label='料框码 1',
        data_type='String[20]',
        codec_type='STRING[20]',
        sim_address='126.0',
        db_offset=24,
        db_bit=0,
        db_size=22,
        db2_address='DB2.DBB24',
        active_in_workflow=True,
        note='写入新有效料框码后自动触发料框 1 MES 查询并回写料架种类 1',
    ),
    SimInputPoint(
        key='rack_barcode_2',
        label='料框码 2',
        data_type='String[20]',
        codec_type='STRING[20]',
        sim_address='148.0',
        db_offset=46,
        db_bit=0,
        db_size=22,
        db2_address='DB2.DBB46',
        active_in_workflow=True,
        note='写入新有效料框码后自动触发料框 2 MES 查询并回写料架种类 2',
    ),
    SimInputPoint(
        key='rack_arrive_trigger_1',
        label='料框到位触发 1',
        data_type='Bool',
        codec_type='BOOL',
        sim_address='170.0',
        db_offset=68,
        db_bit=0,
        db_size=1,
        db2_address='DB2.DBX68.0',
        active_in_workflow=False,
        note='保留位（当前自动流程按「料框码 1」变化直接触发 MES 查询）',
    ),
    SimInputPoint(
        key='rack_arrive_trigger_2',
        label='料框到位触发 2',
        data_type='Bool',
        codec_type='BOOL',
        sim_address='170.1',
        db_offset=68,
        db_bit=1,
        db_size=1,
        db2_address='DB2.DBX68.1',
        active_in_workflow=False,
        note='保留位（当前自动流程按「料框码 2」变化直接触发 MES 查询）',
    ),
    SimInputPoint(
        key='recipe_verify_trigger',
        label='配方校验触发',
        data_type='Bool',
        codec_type='BOOL',
        sim_address='170.2',
        db_offset=68,
        db_bit=2,
        db_size=1,
        db2_address='DB2.DBX68.2',
        active_in_workflow=False,
        note='保留位（当前自动流程未启用独立配方校验触发）',
    ),
    SimInputPoint(
        key='position_trigger',
        label='3D 定位触发',
        data_type='Bool',
        codec_type='BOOL',
        sim_address='170.3',
        db_offset=68,
        db_bit=3,
        db_size=1,
        db2_address='DB2.DBX68.3',
        active_in_workflow=True,
        note='false → true 上升沿触发 3D 定位并回写两组 XYZ（DBD72~92）',
    ),
    SimInputPoint(
        key='foam_trigger',
        label='泡棉视觉检测触发',
        data_type='Bool',
        codec_type='BOOL',
        sim_address='170.4',
        db_offset=68,
        db_bit=4,
        db_size=1,
        db2_address='DB2.DBX68.4',
        active_in_workflow=True,
        note='false → true 上升沿触发 2D 泡棉录像检测并回写 DB2.DBX96.1',
    ),
    SimInputPoint(
        key='boxing_trigger',
        label='MES 封箱上传触发 1',
        data_type='Bool',
        codec_type='BOOL',
        sim_address='170.5',
        db_offset=68,
        db_bit=5,
        db_size=1,
        db2_address='DB2.DBX68.5',
        active_in_workflow=True,
        note='false → true 上升沿触发料框 1 MES 封箱上传',
    ),
    SimInputPoint(
        key='boxing_trigger_2',
        label='MES 封箱上传触发 2',
        data_type='Bool',
        codec_type='BOOL',
        sim_address='170.6',
        db_offset=68,
        db_bit=6,
        db_size=1,
        db2_address='DB2.DBX68.6',
        active_in_workflow=True,
        note='false → true 上升沿触发料框 2 MES 封箱上传',
    ),
    SimInputPoint(
        key='rack_working',
        label='料箱 1 工作中',
        data_type='Bool',
        codec_type='BOOL',
        sim_address='170.7',
        db_offset=68,
        db_bit=7,
        db_size=1,
        db2_address='DB2.DBX68.7',
        active_in_workflow=True,
        note='料箱 1 工作状态位（非触发脉冲）：只要为 true 即执行料箱 1 流程（扫码完成即绑定料框 1，3D/2D 选用料框 1 默认配方）',
        supports_pulse=False,
    ),
    SimInputPoint(
        key='rack_working_2',
        label='料箱 2 工作中',
        data_type='Bool',
        codec_type='BOOL',
        sim_address='171.0',
        db_offset=69,
        db_bit=0,
        db_size=1,
        db2_address='DB2.DBX69.0',
        active_in_workflow=True,
        note='料箱 2 工作状态位（非触发脉冲）：只要为 true 即执行料箱 2 流程（扫码完成即绑定料框 2，3D/2D 选用料框 2 默认配方）',
        supports_pulse=False,
    ),
)

SIM_INPUT_POINTS_BY_KEY: dict[str, SimInputPoint] = {
    point.key: point for point in SIM_INPUT_POINTS
}


def _live_input_points(profile: DBMappingProfile | None = None) -> tuple[SimInputPoint, ...]:
    profile = profile or get_sim_db_profile()
    db_number = profile.db_number
    active_map = profile.points_by_name
    reserved_map = profile.reserved_by_name
    resolved: list[SimInputPoint] = []
    for base in SIM_INPUT_POINTS:
        live = active_map.get(base.key) or reserved_map.get(base.key)
        offset = live.offset if live is not None else base.db_offset
        bit = live.bit if live is not None else base.db_bit
        size = live.size if live is not None else base.db_size
        resolved.append(SimInputPoint(
            key=base.key,
            label=base.label,
            data_type=base.data_type,
            codec_type=base.codec_type,
            sim_address=base.sim_address,
            db_offset=offset,
            db_bit=bit,
            db_size=size,
            db2_address=format_db_address(base.codec_type, offset, bit, db_number=db_number),
            active_in_workflow=base.active_in_workflow,
            note=base.note,
            supports_pulse=base.supports_pulse and base.active_in_workflow and base.codec_type == 'BOOL',
        ))
    return tuple(resolved)


def _live_input_point(key: str, profile: DBMappingProfile | None = None) -> SimInputPoint:
    for pt in _live_input_points(profile):
        if pt.key == key:
            return pt
    raise ValueError(f'未知的模拟点位：{key}')


def _live_output_points(profile: DBMappingProfile | None = None) -> tuple[DB100Point, ...]:
    profile = profile or get_sim_db_profile()
    return tuple(
        sorted(
            (point for point in profile.points if point.direction == 'OUT'),
            key=lambda point: (point.offset, point.bit),
        )
    )


def input_range_summary(profile: DBMappingProfile | None = None) -> str:
    profile = profile or get_sim_db_profile()
    in_pts = [p for p in profile.points if p.direction == 'IN']
    start = min(p.offset for p in in_pts)
    end = max(p.offset + p.size for p in in_pts) - 1
    return f'DB{profile.db_number}.DBB{start}～{end}'


class SharedSimulatedPLCTransport(MemoryPLCTransport):
    """Thread-safe shared DB memory buffer for manual PLC simulation."""

    def __init__(self, size: int | None = None):
        super().__init__(size=get_sim_db_profile().db_size if size is None else size)
        self._io_lock = threading.RLock()
        self.connected = True
        self.reset()

    def connect(self):
        with self._io_lock:
            self.connected = True
            return True

    def disconnect(self):
        # Shared across listener, 2D foam thread and web views; never drop the
        # in-memory buffer when one short-lived adapter closes.
        return None

    def is_connected(self):
        return True

    def read(self, db_number, offset, size):
        with self._io_lock:
            self._ensure_capacity(max(get_sim_db_profile().db_size, offset + size))
            return bytes(self.buffer[offset:offset + size])

    def write(self, db_number, offset, data):
        with self._io_lock:
            self._ensure_capacity(max(get_sim_db_profile().db_size, offset + len(data)))
            self.buffer[offset:offset + len(data)] = data

    def reset(self):
        profile = get_sim_db_profile()
        with self._io_lock:
            self.buffer = bytearray(profile.db_size)
            for point in _live_input_points(profile):
                if point.codec_type == 'STRING[20]':
                    self._ensure_capacity(point.db_offset + point.db_size)
                    encoded = encode_value(point.as_db_point(), '')
                    self.buffer[point.db_offset:point.db_offset + point.db_size] = encoded
            self._heartbeat_at = None
            self._heartbeat_paused = False

    def rebuild_for_mapping(self, saved_inputs: dict[str, Any], saved_outputs: dict[str, Any]):
        """Rebuild buffer using newly configured page DB offsets while preserving logical values."""
        profile = get_sim_db_profile()
        with self._io_lock:
            self.buffer = bytearray(profile.db_size)
            for point in _live_input_points(profile):
                self._ensure_capacity(point.db_offset + point.db_size)
                val = saved_inputs.get(point.key, False if point.codec_type == 'BOOL' else '')
                if point.codec_type == 'BOOL':
                    if bool(val):
                        self.buffer[point.db_offset] |= (1 << point.db_bit)
                else:
                    encoded = encode_value(point.as_db_point(), val)
                    self.buffer[point.db_offset:point.db_offset + point.db_size] = encoded
            for point in _live_output_points(profile):
                self._ensure_capacity(point.offset + point.size)
                if point.name not in saved_outputs:
                    continue
                val = saved_outputs[point.name]
                if point.data_type == 'BOOL':
                    if bool(val):
                        self.buffer[point.offset] |= (1 << point.bit)
                else:
                    encoded = encode_value(point, val)
                    self.buffer[point.offset:point.offset + point.size] = encoded

    def read_sim_input(self, point: SimInputPoint) -> Any:
        with self._io_lock:
            self._ensure_capacity(point.db_offset + point.db_size)
            raw = bytes(self.buffer[point.db_offset:point.db_offset + point.db_size])
            if point.codec_type == 'STRING[20]' and raw[0] == 0:
                encoded = encode_value(point.as_db_point(), '')
                self.buffer[point.db_offset:point.db_offset + point.db_size] = encoded
                raw = encoded
            return decode_value(point.as_db_point(), raw)

    def write_sim_input(self, point: SimInputPoint, value: Any) -> Any:
        db_point = point.as_db_point()
        with self._io_lock:
            self._ensure_capacity(point.db_offset + point.db_size)
            if point.codec_type == 'BOOL':
                bool_val = bool(value)
                mask = 1 << point.db_bit
                if bool_val:
                    self.buffer[point.db_offset] |= mask
                else:
                    self.buffer[point.db_offset] &= ~mask
                return bool_val
            encoded = encode_value(db_point, value)
            self.buffer[point.db_offset:point.db_offset + point.db_size] = encoded
            return decode_value(db_point, encoded)

    def toggle_sim_input(self, point: SimInputPoint) -> tuple[bool, bool]:
        if point.codec_type != 'BOOL':
            raise ValueError(f'{point.label} 不是 Bool 类型，不能翻转')
        with self._io_lock:
            self._ensure_capacity(point.db_offset + point.db_size)
            previous = bool(self.buffer[point.db_offset] & (1 << point.db_bit))
            current = not previous
            mask = 1 << point.db_bit
            if current:
                self.buffer[point.db_offset] |= mask
            else:
                self.buffer[point.db_offset] &= ~mask
            return previous, current

    def read_all_inputs(self) -> dict[str, Any]:
        with self._io_lock:
            return {
                point.key: self.read_sim_input(point)
                for point in _live_input_points()
            }

    def read_all_outputs(self) -> dict[str, Any]:
        with self._io_lock:
            result = {}
            for point in _live_output_points():
                self._ensure_capacity(point.offset + point.size)
                result[point.name] = decode_value(
                    point,
                    bytes(self.buffer[point.offset:point.offset + point.size]),
                )
            return result


_transition_lock = threading.Lock()
_state_lock = threading.RLock()
_enabled = False
_real_plc_auto = False
_generation = 0
_started_at: str | None = None
_restore_auto_listener = False
_saved_rack_observed: dict[str, Any] | None = None
_pulse_timers: dict[str, tuple[int, threading.Timer]] = {}
_pulse_seq = 0
_live_outputs: dict[str, Any] = {}
_transport = SharedSimulatedPLCTransport()


def is_enabled() -> bool:
    with _state_lock:
        return _enabled


def is_real_plc_auto() -> bool:
    with _state_lock:
        return _enabled and _real_plc_auto


def mode_generation() -> int:
    with _state_lock:
        return _generation


def get_transport() -> SharedSimulatedPLCTransport:
    return _transport


def _record_live_output(name: str, value: Any) -> None:
    with _state_lock:
        _live_outputs[name] = value


def _resolve_real_plc_device():
    from apps.core.constants import DeviceType
    from .models import Device
    device = Device.objects.filter(
        device_type=DeviceType.PLC, enabled=True,
    ).order_by('code').first()
    if device is None:
        raise ValueError('未配置启用的真实 PLC 设备，请先在「设备设置」中启用并配置 PLC IP')
    if not device.address:
        raise ValueError('真实 PLC IP 地址未配置，请先在「设备设置」中填写 PLC IP')
    if (device.protocol or 'S7').upper() not in {'S7', 'S7COMM'}:
        raise ValueError(f'自动读取真实 PLC 当前仅支持 S7 协议，现配置为 {device.protocol}')
    return device


def get_adapter() -> PLCAdapter:
    profile = get_sim_db_profile()
    with _state_lock:
        use_real = _enabled and _real_plc_auto
    if use_real:
        validate_distinct_from_outer_db(profile)
        device = _resolve_real_plc_device()
        config = device.configuration or {}
        return PLCAdapter(
            address=device.address,
            rack=config.get('rack', 0),
            slot=config.get('slot', 1),
            tcp_port=config.get('tcp_port', 102),
            heartbeat_interval=config.get('heartbeat_interval', 1),
            db_profile=profile,
            on_output_written=_record_live_output,
            audit_heartbeat=True,
        )
    return PLCAdapter(transport=_transport, db_profile=profile, audit_heartbeat=True)


def _format_output_address(point: DB100Point, *, db_number: int | None = None) -> str:
    return format_db_address(point.data_type, point.offset, point.bit, db_number=db_number)


def _cancel_pulse_timers(key: str | None = None) -> None:
    if key is not None:
        entry = _pulse_timers.pop(key, None)
        if entry is not None:
            entry[1].cancel()
        return
    for _k, (_seq, timer) in list(_pulse_timers.items()):
        timer.cancel()
    _pulse_timers.clear()


def _format_output_value(point: DB100Point, value: Any) -> str:
    if point.data_type == 'BOOL':
        if point.name == 'foam_ok':
            return 'true（合格）' if value else 'false（不合格 / 未完成）'
        return 'true' if value else 'false'
    if point.data_type == 'REAL':
        return f'{float(value):+.3f} mm'
    return str(value)


def _parse_input_value(point: SimInputPoint, raw_value: Any) -> Any:
    if point.codec_type == 'BOOL':
        if isinstance(raw_value, bool):
            return raw_value
        if isinstance(raw_value, int) and raw_value in (0, 1):
            return bool(raw_value)
        if isinstance(raw_value, str) and raw_value.strip().lower() in ('true', 'false', '1', '0'):
            return raw_value.strip().lower() in ('true', '1')
        raise ValueError(f'{point.label} 仅支持 true / false')
    if point.codec_type == 'STRING[20]':
        text = '' if raw_value is None else str(raw_value).strip()
        try:
            encoded = text.encode('ascii')
        except UnicodeEncodeError as exc:
            raise ValueError(f'{point.label} 仅支持 ASCII 字符（字母、数字及常见符号）') from exc
        if len(encoded) > 20:
            raise ValueError(f'{point.label} 长度不能超过 20 个字符（当前 {len(encoded)}）')
        return text
    raise ValueError(f'不支持的点位类型：{point.data_type}')


def _record_audit(cause: str, action: str, outcome: str, **context):
    try:
        from .listener_logs import event
        event('plc', cause, action, outcome, event_code='plc.manual_sim', **context)
    except Exception:
        logger.debug('记录 PLC 手动模拟日志失败', exc_info=True)


_RACK_OBSERVED_KEYS = (
    'rack_barcode',
    'rack_barcode_2',
    'rack_barcode_round',
    'rack_barcode_2_round',
)


def _snapshot_and_clear_observed_racks(*, fields: tuple[str, ...] | None = None) -> dict[str, Any]:
    """Allow re-testing identical rack barcodes during simulation without touching real history."""
    try:
        from apps.workflow.models import StationCycle, StationPhase
        cycle = (
            StationCycle.objects
            .exclude(phase=StationPhase.COMPLETED)
            .order_by('-created_at')
            .first()
        )
        if cycle is None or not isinstance(cycle.io_state, dict):
            return {}
        observed = cycle.io_state.get('listener_inputs')
        if not isinstance(observed, dict):
            return {}
        saved = {key: observed[key] for key in _RACK_OBSERVED_KEYS if key in observed}
        targets = fields if fields is not None else ('rack_barcode', 'rack_barcode_2')
        changed = False
        for field in targets:
            if field in observed:
                observed.pop(field, None)
                changed = True
            round_key = field + '_round'
            if round_key in observed:
                observed.pop(round_key, None)
                changed = True
        if fields is None and observed.get('product_pending'):
            observed['product_pending'] = False
            changed = True
        if changed:
            cycle.save(update_fields=['io_state', 'updated_at'])
        return saved
    except Exception:
        logger.debug('更新模拟料框监听基线跳过', exc_info=True)
        return {}


def _restore_observed_racks(saved: dict[str, Any] | None) -> None:
    if saved is None:
        return
    try:
        from apps.workflow.models import StationCycle, StationPhase
        cycle = (
            StationCycle.objects
            .exclude(phase=StationPhase.COMPLETED)
            .order_by('-created_at')
            .first()
        )
        if cycle is None or not isinstance(cycle.io_state, dict):
            return
        observed = cycle.io_state.setdefault('listener_inputs', {})
        for key in _RACK_OBSERVED_KEYS:
            if key in saved:
                observed[key] = saved[key]
            else:
                observed.pop(key, None)
        observed['product_pending'] = False
        cycle.save(update_fields=['io_state', 'updated_at'])
    except Exception:
        logger.debug('恢复自动料框监听基线跳过', exc_info=True)


def _debug_lock_status() -> dict[str, Any]:
    try:
        from .plc_position_debug import active, ownership
        with ownership() as (state, _save):
            if state.get('foam_manual'):
                return {
                    'active': True,
                    'reason': '2D 泡棉手动连续调试正在运行，自动业务分派已暂停；请先退出 2D 手动调试。',
                }
            if active(state):
                return {
                    'active': True,
                    'reason': '其他 PLC 调试监听正在占用通道，自动业务分派已暂停；请先停止原调试监听。',
                }
    except Exception:
        return {'active': False, 'reason': ''}
    return {'active': False, 'reason': ''}


def _foam_runtime_running() -> bool:
    try:
        from apps.vision.foam_live import runtime
        return bool(runtime.threads) and not runtime.halt.is_set() and any(
            thread.is_alive() for thread in runtime.threads
        )
    except Exception:
        return False


def _wait_for_baseline(timeout: float = 0.35) -> None:
    from apps.workflow.listener import input_status, listener_running
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not listener_running():
            time.sleep(0.01)
            continue
        sample = input_status()
        if sample.get('values') and not sample.get('error'):
            return
        time.sleep(0.01)


def enable_simulation(*, reset: bool = True, manage_listener: bool = True) -> dict[str, Any]:
    """Stop real PLC auto mode and switch to in-memory manual PLC simulation."""
    global _enabled, _real_plc_auto, _generation, _started_at, _restore_auto_listener, _saved_rack_observed
    from apps.workflow import listener

    with _transition_lock:
        if is_enabled():
            if is_real_plc_auto():
                # Never silently cancel an active real-PLC debug session if another tab
                # or stale confirm dialog submits 'enable'; explicit disable_real_plc is required.
                if manage_listener and not listener.listener_running():
                    listener.switch_listener_mode(start_after=True, manual=True)
                    _wait_for_baseline(timeout=0.5)
                return get_snapshot()
            if manage_listener and not listener.listener_running():
                listener.switch_listener_mode(start_after=True, manual=True)
                _wait_for_baseline()
            return get_snapshot()

        restore_auto = bool(
            getattr(settings, 'PLC_LISTENER_AUTO_START', False)
            or listener.listener_running()
        )
        if manage_listener:
            listener.switch_listener_mode(start_after=False)
        saved_racks = _snapshot_and_clear_observed_racks() if reset else None
        with _state_lock:
            _cancel_pulse_timers()
            _live_outputs.clear()
            if reset:
                _transport.reset()
            _restore_auto_listener = restore_auto
            _saved_rack_observed = saved_racks
            _enabled = True
            _real_plc_auto = False
            _generation += 1
            generation = _generation
            _started_at = timezone.now().isoformat()
        if manage_listener:
            listener.switch_listener_mode(start_after=True, manual=True)
            _wait_for_baseline()

    _record_audit(
        '人工确认进入 PLC 手动模拟模式',
        f'停止外边真实 PLC 自动监听，切换为本机内存模拟（{input_range_summary()}）',
        '手动模拟模式已启动，可通过配置表修改点位驱动业务流程',
        generation=generation,
    )
    logger.info('PLC 手动模拟模式已启动（generation=%s）', generation)
    return get_snapshot()


def enable_real_plc_auto(*, manage_listener: bool = True) -> dict[str, Any]:
    """Listen directly to the REAL PLC using this page's configured DB input block.

    Page DB input addresses must be distinct from outer auto mode (DB2.DBB0..69).
    """
    global _enabled, _real_plc_auto, _generation, _started_at, _restore_auto_listener, _saved_rack_observed
    from apps.workflow import listener

    profile = get_sim_db_profile()
    validate_distinct_from_outer_db(profile)
    device = _resolve_real_plc_device()

    with _transition_lock:
        if is_real_plc_auto():
            if manage_listener and not listener.listener_running():
                listener.switch_listener_mode(start_after=True, manual=True)
                _wait_for_baseline(timeout=0.5)
            return get_snapshot()

        was_enabled = is_enabled()
        restore_auto = (
            _restore_auto_listener if was_enabled else bool(
                getattr(settings, 'PLC_LISTENER_AUTO_START', False)
                or listener.listener_running()
            )
        )
        if manage_listener:
            listener.switch_listener_mode(start_after=False)
        saved_racks = _saved_rack_observed if was_enabled else _snapshot_and_clear_observed_racks()
        if was_enabled:
            _snapshot_and_clear_observed_racks()
        with _state_lock:
            _cancel_pulse_timers()
            _live_outputs.clear()
            _restore_auto_listener = restore_auto
            _saved_rack_observed = saved_racks
            _enabled = True
            _real_plc_auto = True
            _generation += 1
            generation = _generation
            if not _started_at:
                _started_at = timezone.now().isoformat()
        if manage_listener:
            listener.switch_listener_mode(start_after=True, manual=True)
            _wait_for_baseline(timeout=0.5)

    addr_summary = input_range_summary(profile)
    _record_audit(
        '人工开启本页「自动读取真实 PLC」',
        f'连接真实 PLC（{device.address}）并监听本页 DB 输入点位 {addr_summary}',
        '已切换为真实 PLC 自动读取模式（与外边自动模式逻辑一致，地址完全隔离）',
        generation=generation,
        plc_address=device.address,
        db_number=profile.db_number,
        input_range=addr_summary,
    )
    logger.info('本页真实 PLC 自动读取已启动：%s %s (generation=%s)', device.address, addr_summary, generation)
    return get_snapshot()


def disable_real_plc_auto(*, manage_listener: bool = True) -> dict[str, Any]:
    """Cancel real-PLC auto-read on this page and return to in-memory manual simulation."""
    global _real_plc_auto, _generation
    from apps.workflow import listener

    with _transition_lock:
        if not is_real_plc_auto():
            return get_snapshot()
        if manage_listener:
            listener.switch_listener_mode(start_after=False)
        _snapshot_and_clear_observed_racks()
        with _state_lock:
            _cancel_pulse_timers()
            _live_outputs.clear()
            _transport.reset()
            _real_plc_auto = False
            _generation += 1
            generation = _generation
        if manage_listener:
            listener.switch_listener_mode(start_after=True, manual=True)
            _wait_for_baseline()

    _record_audit(
        '人工取消本页「自动读取真实 PLC」',
        '停止读取本页调试 DB 的真实 PLC 监听，退回本页手动模拟状态',
        '已切回本页手动模拟模式；如需恢复外边正式自动模式请点击「停止手动模拟，恢复自动模式」',
        generation=generation,
    )
    logger.info('本页真实 PLC 自动读取已取消，切回手动模拟 (generation=%s)', generation)
    return get_snapshot()


def disable_simulation(*, manage_listener: bool = True) -> dict[str, Any]:
    """Stop page simulation / real-PLC debug mode and restore outer real PLC auto mode."""
    global _enabled, _real_plc_auto, _generation, _started_at, _restore_auto_listener, _saved_rack_observed
    from apps.workflow import listener

    with _transition_lock:
        if not is_enabled():
            return get_snapshot()
        with _state_lock:
            should_restore = bool(
                _restore_auto_listener or getattr(settings, 'PLC_LISTENER_AUTO_START', False)
            )
            saved_racks = _saved_rack_observed
        if manage_listener:
            listener.switch_listener_mode(start_after=False)
        with _state_lock:
            _cancel_pulse_timers()
            _live_outputs.clear()
            _transport.reset()
            _enabled = False
            _real_plc_auto = False
            _generation += 1
            generation = _generation
            _started_at = None
            _restore_auto_listener = False
            _saved_rack_observed = None
        _restore_observed_racks(saved_racks)
        if manage_listener and should_restore:
            listener.switch_listener_mode(start_after=True, manual=True)

    _record_audit(
        '人工退出 PLC 手动模拟模式',
        '关闭本页模拟/调试监听并恢复外边正式 PLC 自动模式（DB2.DBB0～69）',
        '已恢复外边真实 PLC 自动监听' if (manage_listener and should_restore) else '已退出手动模拟模式',
        generation=generation,
    )
    logger.info('PLC 手动模拟模式已退出，restore_auto=%s', should_restore)
    return get_snapshot()


def set_input_value(key: str, raw_value: Any) -> dict[str, Any]:
    with _state_lock:
        if not _enabled:
            raise RuntimeError('当前为 PLC 自动模式，请先确认进入手动模拟 PLC 模式后再修改点位')
        if _real_plc_auto:
            raise RuntimeError('当前正在自动读取真实 PLC，输入值由真实 PLC 驱动；请先取消「自动读取真实 PLC」后再手动写入')
        profile = get_sim_db_profile()
        point = _live_input_point(key, profile)
        _cancel_pulse_timers(point.key)
        parsed = _parse_input_value(point, raw_value)
        previous = _transport.read_sim_input(point)
        current = _transport.write_sim_input(point, parsed)
        if point.key in ('rack_barcode', 'rack_barcode_2') and current == '':
            _snapshot_and_clear_observed_racks(fields=(point.key,))

    _record_audit(
        'PLC 手动模拟修改点位',
        f'设置 {point.label}（{point.db2_address}）= {current!r}',
        f'已写入模拟 DB{profile.db_number}',
        point=point.key,
        sim_address=point.sim_address,
        db_address=point.db2_address,
        previous=previous,
        value=current,
    )
    return {
        'key': point.key,
        'label': point.label,
        'sim_address': point.sim_address,
        'db2_address': point.db2_address,
        'previous': previous,
        'value': current,
        'snapshot': get_snapshot(),
    }


def toggle_input_value(key: str) -> dict[str, Any]:
    with _state_lock:
        if not _enabled:
            raise RuntimeError('当前为 PLC 自动模式，请先确认进入手动模拟 PLC 模式后再操作布尔按钮')
        if _real_plc_auto:
            raise RuntimeError('当前正在自动读取真实 PLC，输入值由真实 PLC 驱动；请先取消「自动读取真实 PLC」后再手动翻转')
        profile = get_sim_db_profile()
        point = _live_input_point(key, profile)
        _cancel_pulse_timers(point.key)
        previous, current = _transport.toggle_sim_input(point)

    _record_audit(
        'PLC 手动模拟翻转布尔值',
        f'翻转 {point.label}（{point.db2_address}）：'
        f'{"true" if previous else "false"} → {"true" if current else "false"}',
        f'已写入模拟 DB{profile.db_number}',
        point=point.key,
        sim_address=point.sim_address,
        db_address=point.db2_address,
        previous=previous,
        value=current,
    )
    return {
        'key': point.key,
        'label': point.label,
        'sim_address': point.sim_address,
        'db2_address': point.db2_address,
        'previous': previous,
        'value': current,
        'snapshot': get_snapshot(),
    }


def pulse_input_value(key: str, *, duration_ms: int = 350) -> dict[str, Any]:
    """Emit a clean false -> true -> false rising edge on a simulated Bool point."""
    global _pulse_seq
    try:
        ms = int(duration_ms)
    except (TypeError, ValueError) as exc:
        raise ValueError('脉冲保持时间必须为整数（毫秒）') from exc
    ms = max(50, min(5000, ms))

    with _state_lock:
        if not _enabled:
            raise RuntimeError('当前为 PLC 自动模式，请先确认进入手动模拟 PLC 模式后再触发脉冲')
        if _real_plc_auto:
            raise RuntimeError('当前正在自动读取真实 PLC，请先取消「自动读取真实 PLC」后再手动触发脉冲')
        profile = get_sim_db_profile()
        point = _live_input_point(key, profile)
        if point.codec_type != 'BOOL':
            raise ValueError(f'{point.label} 不是 Bool 类型，不能发送脉冲')
        _cancel_pulse_timers(point.key)
        previous = _transport.read_sim_input(point)
        if previous:
            _transport.write_sim_input(point, False)
            time.sleep(0.03)
        current = _transport.write_sim_input(point, True)
        gen = _generation
        _pulse_seq += 1
        seq = _pulse_seq

        def _auto_reset():
            with _state_lock:
                active = _pulse_timers.get(point.key)
                if not _enabled or _real_plc_auto or _generation != gen or active is None or active[0] != seq:
                    return
                _pulse_timers.pop(point.key, None)
                live_pt = _live_input_point(point.key)
                _transport.write_sim_input(live_pt, False)

        timer = threading.Timer(ms / 1000.0, _auto_reset)
        timer.daemon = True
        _pulse_timers[point.key] = (seq, timer)
        timer.start()

    _record_audit(
        'PLC 手动模拟脉冲触发',
        f'触发 {point.label}（{point.db2_address}）上升沿脉冲（保持 {ms}ms 后自动归零）',
        f'已写入模拟 DB{profile.db_number}',
        point=point.key,
        db_address=point.db2_address,
        duration_ms=ms,
    )
    return {
        'key': point.key,
        'label': point.label,
        'sim_address': point.sim_address,
        'db2_address': point.db2_address,
        'duration_ms': ms,
        'previous': previous,
        'value': current,
        'snapshot': get_snapshot(),
    }


def _remap_with_listener_paused(mutate_fn):
    """Stop active simulation listener before rebuilding buffer to prevent spurious edge reads."""
    global _generation
    from apps.workflow import listener
    with _transition_lock:
        with _state_lock:
            active_sim = _enabled and not _real_plc_auto
        was_running = False
        if active_sim and listener.listener_running():
            listener.switch_listener_mode(start_after=False)
            was_running = True
        try:
            with _state_lock:
                result = mutate_fn()
                _generation += 1
        finally:
            if was_running:
                try:
                    listener.switch_listener_mode(start_after=True, manual=True)
                    _wait_for_baseline()
                except Exception:
                    logger.debug('重建模拟监听跳过', exc_info=True)
    return result


def update_db_addresses(
    *,
    db_number: Any = None,
    inputs: dict[str, Any] | None = None,
    outputs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Update persistent page-scoped DB block number and offsets (distinct from outer DB2.DBB0..69)."""
    def _mutate():
        if _enabled and _real_plc_auto:
            raise RuntimeError('当前正在自动读取真实 PLC，请先取消「自动读取真实 PLC」后再修改 DB 地址')
        saved_inputs = _transport.read_all_inputs()
        saved_outputs = _transport.read_all_outputs()
        current_profile = get_sim_db_profile()
        target_db = current_profile.db_number if db_number is None or str(db_number).strip() == '' else db_number

        point_updates: dict[str, Any] = {}
        reserved_updates: dict[str, Any] = {}

        if inputs is not None:
            if not isinstance(inputs, dict):
                raise ValueError('输入点位地址配置必须是对象')
            for key, raw_addr in inputs.items():
                if key in DEFAULT_RESERVED_INPUT_POINTS:
                    reserved_updates[key] = raw_addr
                elif key in DEFAULT_POINTS_BY_NAME:
                    point_updates[key] = raw_addr
                else:
                    raise ValueError(f'未知的输入点位：{key}')

        if outputs is not None:
            if not isinstance(outputs, dict):
                raise ValueError('输出点位地址配置必须是对象')
            for key, raw_addr in outputs.items():
                if key not in DEFAULT_POINTS_BY_NAME or DEFAULT_POINTS_BY_NAME[key].direction != 'OUT':
                    raise ValueError(f'未知的输出点位：{key}')
                point_updates[key] = raw_addr

        profile = save_sim_db_mapping(target_db, point_updates, reserved_updates)
        _transport.rebuild_for_mapping(saved_inputs, saved_outputs)
        return profile

    profile = _remap_with_listener_paused(_mutate)
    _record_audit(
        '人工修改本页 PLC DB 地址配置',
        f'更新本页 DB 块号为 DB{profile.db_number}（输入区 {input_range_summary(profile)}），与外边自动 DB2.DBB0～69 隔离',
        f'新 DB{profile.db_number} 地址映射已保存并生效',
        db_number=profile.db_number,
        db_size=profile.db_size,
    )
    return {
        'db_number': profile.db_number,
        'db_size': profile.db_size,
        'input_range': input_range_summary(profile),
        'is_custom': is_custom_sim_mapping(),
        'snapshot': get_snapshot(),
    }


def shift_db_addresses(*, base_offset: Any, db_number: Any = None) -> dict[str, Any]:
    """Shift standard point offsets uniformly by base_offset on the page DB profile."""
    def _mutate():
        if _enabled and _real_plc_auto:
            raise RuntimeError('当前正在自动读取真实 PLC，请先取消「自动读取真实 PLC」后再平移 DB 地址')
        saved_inputs = _transport.read_all_inputs()
        saved_outputs = _transport.read_all_outputs()
        target_db = None if db_number is None or str(db_number).strip() == '' else db_number
        profile = shift_sim_db_mapping(base_offset, db_number=target_db)
        _transport.rebuild_for_mapping(saved_inputs, saved_outputs)
        return profile

    profile = _remap_with_listener_paused(_mutate)
    _record_audit(
        '人工批量平移本页 PLC DB 地址',
        f'按起始偏移 +{int(base_offset)} 平移本页 DB{profile.db_number} 全部点位地址',
        f'新 DB{profile.db_number} 地址映射已保存并生效',
        db_number=profile.db_number,
        base_offset=int(base_offset),
    )
    return {
        'db_number': profile.db_number,
        'base_offset': int(base_offset),
        'db_size': profile.db_size,
        'input_range': input_range_summary(profile),
        'is_custom': is_custom_sim_mapping(),
        'snapshot': get_snapshot(),
    }


def reset_db_addresses() -> dict[str, Any]:
    """Restore default page DB profile (DB2 inputs 102..171, outputs 70..101)."""
    def _mutate():
        if _enabled and _real_plc_auto:
            raise RuntimeError('当前正在自动读取真实 PLC，请先取消「自动读取真实 PLC」后再恢复默认地址')
        saved_inputs = _transport.read_all_inputs()
        saved_outputs = _transport.read_all_outputs()
        profile = reset_sim_db_mapping(delete_file=True)
        _transport.rebuild_for_mapping(saved_inputs, saved_outputs)
        return profile

    profile = _remap_with_listener_paused(_mutate)
    _record_audit(
        '恢复本页默认 DB2 调试地址',
        '重置本页 DB 地址为默认 DB2（输入 102.0～171.0，输出 70.0～100）',
        '已恢复本页默认 DB 地址',
        db_number=profile.db_number,
    )
    return {
        'db_number': profile.db_number,
        'db_size': profile.db_size,
        'input_range': input_range_summary(profile),
        'is_custom': False,
        'snapshot': get_snapshot(),
    }


def reset_inputs() -> dict[str, Any]:
    with _state_lock:
        if not _enabled:
            raise RuntimeError('当前为 PLC 自动模式，无法复位模拟数据')
        if _real_plc_auto:
            raise RuntimeError('当前正在自动读取真实 PLC，不可执行模拟复位；请先取消「自动读取真实 PLC」')
        _cancel_pulse_timers()
        _transport.reset()
        _snapshot_and_clear_observed_racks()
        db_num = get_sim_db_profile().db_number

    _record_audit(
        'PLC 手动模拟复位',
        '清空所有模拟条码并将全部布尔位复位为 false',
        f'模拟 DB{db_num} 已复位',
    )
    return get_snapshot()


def _real_plc_device_summary() -> dict[str, Any] | None:
    try:
        device = _resolve_real_plc_device()
    except Exception:
        return None
    cfg = device.configuration or {}
    return {
        'code': device.code,
        'name': device.name,
        'address': device.address,
        'rack': cfg.get('rack', 0),
        'slot': cfg.get('slot', 1),
        'tcp_port': cfg.get('tcp_port', 102),
    }


def get_snapshot() -> dict[str, Any]:
    from apps.workflow.listener import input_status, listener_running

    profile = get_sim_db_profile()
    with _state_lock:
        enabled = _enabled
        real_plc = _enabled and _real_plc_auto
        started_at = _started_at
        generation = _generation
        custom_map = is_custom_sim_mapping()
        live_inputs = _live_input_points(profile)
        live_outputs = _live_output_points(profile)
        if real_plc:
            live_out_copy = dict(_live_outputs)
        else:
            input_values = _transport.read_all_inputs()
            output_values = _transport.read_all_outputs()

    sample = input_status() if real_plc else {}
    real_plc_status = {'connected': False, 'error': '', 'warnings': {}, 'checked_at': None}
    if real_plc:
        sample_vals = sample.get('values') or {}
        input_values = {
            pt.key: sample_vals.get(pt.key, False if pt.codec_type == 'BOOL' else '')
            for pt in live_inputs
        }
        output_values = {
            pt.name: live_out_copy.get(
                pt.name,
                False if pt.data_type == 'BOOL' else (0.0 if pt.data_type == 'REAL' else 0),
            )
            for pt in live_outputs
        }
        err_text = str(sample.get('error') or '')
        warnings_map = dict(sample.get('warnings') or {})
        real_plc_status = {
            'connected': bool(sample_vals) and not err_text,
            'error': err_text,
            'warnings': warnings_map,
            'checked_at': sample.get('checked_at'),
        }

    db_number = profile.db_number
    inputs = []
    for point in live_inputs:
        default_pt = (
            DEFAULT_SIM_PROFILE.points_by_name.get(point.key)
            or DEFAULT_SIM_PROFILE.reserved_by_name.get(point.key)
        )
        default_off = default_pt.offset if default_pt else point.db_offset
        default_bit = default_pt.bit if default_pt else point.db_bit
        default_addr = format_db_address(point.codec_type, default_off, default_bit, db_number=DEFAULT_SIM_PROFILE.db_number)
        inputs.append({
            'key': point.key,
            'label': point.label,
            'data_type': point.data_type,
            'codec_type': point.codec_type,
            'sim_address': point.sim_address,
            'db_offset': point.db_offset,
            'db_bit': point.db_bit,
            'db_size': point.db_size,
            'address_prefix': address_prefix(point.codec_type, db_number),
            'offset_text': format_offset_text(point.codec_type, point.db_offset, point.db_bit),
            'db2_address': point.db2_address,
            'default_address': default_addr,
            'is_custom': db_number != DEFAULT_SIM_PROFILE.db_number or (point.db_offset, point.db_bit) != (default_off, default_bit),
            'active_in_workflow': point.active_in_workflow,
            'supports_pulse': point.supports_pulse,
            'note': point.note,
            'value': input_values[point.key],
        })

    outputs = []
    for point in live_outputs:
        default_pt = DEFAULT_SIM_PROFILE.points_by_name[point.name]
        default_addr = format_db_address(point.data_type, default_pt.offset, default_pt.bit, db_number=DEFAULT_SIM_PROFILE.db_number)
        outputs.append({
            'name': point.name,
            'label': point.description,
            'data_type': point.data_type,
            'db_offset': point.offset,
            'db_bit': point.bit,
            'db_size': point.size,
            'address_prefix': address_prefix(point.data_type, db_number),
            'offset_text': format_offset_text(point.data_type, point.offset, point.bit),
            'address': _format_output_address(point, db_number=db_number),
            'default_address': default_addr,
            'is_custom': db_number != DEFAULT_SIM_PROFILE.db_number or (point.offset, point.bit) != (default_pt.offset, default_pt.bit),
            'value': output_values[point.name],
            'display_value': _format_output_value(point, output_values[point.name]),
        })

    mode = 'real_plc_auto' if real_plc else ('manual_simulation' if enabled else 'auto')
    mode_label = (
        f'真实 PLC 自动读取（{input_range_summary(profile)}）'
        if real_plc else ('PLC 手动模拟模式' if enabled else 'PLC 自动模式')
    )
    return {
        'enabled': enabled,
        'real_plc_auto': real_plc,
        'mode': mode,
        'mode_label': mode_label,
        'db_number': db_number,
        'default_db_number': DEFAULT_SIM_PROFILE.db_number,
        'outer_db_range': f'DB{DEFAULT_OUTER_PROFILE.db_number}.DBB0～69',
        'input_range': input_range_summary(profile),
        'db_size': profile.db_size,
        'is_custom_mapping': custom_map,
        'real_plc_device': _real_plc_device_summary(),
        'real_plc_status': real_plc_status,
        'started_at': started_at,
        'generation': generation,
        'listener_running': listener_running(),
        'auto_start_configured': bool(getattr(settings, 'PLC_LISTENER_AUTO_START', False)),
        'foam_runtime_running': _foam_runtime_running(),
        'debug_lock': _debug_lock_status(),
        'inputs': inputs,
        'outputs': outputs,
    }


def reset_state_for_tests() -> None:
    """Reset module globals cleanly inside unit tests without spawning threads."""
    global _enabled, _real_plc_auto, _generation, _started_at, _restore_auto_listener, _saved_rack_observed
    with _state_lock:
        _cancel_pulse_timers()
        _live_outputs.clear()
        _enabled = False
        _real_plc_auto = False
        _generation += 1
        _started_at = None
        _restore_auto_listener = False
        _saved_rack_observed = None
        load_sim_db_mapping(force=True)
        _transport.reset()
