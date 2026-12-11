"""Siemens DB2 adapter.

``Snap7Transport`` imports python-snap7 lazily so development and unit tests can
run without the native PLC dependency. ``MemoryPLCTransport`` is a byte-accurate
DB simulator used for offline end-to-end testing.
"""
from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager

from apps.devices.plc_db100 import (
    DEFAULT_OUTER_PROFILE,
    DBMappingProfile,
    decode_value,
    encode_value,
    format_db_address,
    get_active_profile,
)

from .base import BaseDeviceAdapter


class Snap7Transport:
    def __init__(self, address, rack=0, slot=1, tcp_port=102, *, heartbeat_db=None, heartbeat_offset=None):
        self.address = str(address).strip()
        self.rack = int(rack)
        self.slot = int(slot)
        self.tcp_port = int(tcp_port)
        active_profile = get_active_profile()
        self.heartbeat_db = active_profile.db_number if heartbeat_db is None else int(heartbeat_db)
        default_hb = active_profile.points_by_name['heartbeat'].offset
        self.heartbeat_offset = default_hb if heartbeat_offset is None else int(heartbeat_offset)
        self.client = None
        self.connected = False
        self.read_only = False

    def connect(self):
        try:
            import snap7
        except ImportError as exc:
            raise RuntimeError('真实 PLC 模式需要安装 python-snap7') from exc
        if self.client is None:
            client_class = getattr(snap7, 'Client', None) or snap7.client.Client
            self.client = client_class()
        try:
            try:
                self.client.connect(self.address, self.rack, self.slot, self.tcp_port)
            except TypeError:
                # Older clients expose a three-argument connect API.
                if self.tcp_port != 102:
                    raise
                self.client.connect(self.address, self.rack, self.slot)
        except Exception as exc:
            self.connected = False
            try:
                self.disconnect()
            except Exception:
                pass
            hint = ''
            if 'Connection closed by peer' in str(exc):
                hint = ('；对端在 S7 握手时关闭连接，请核对目标是否为 PLC、'
                        'Rack/Slot 及 PLC 可用连接数')
            raise ConnectionError(
                f'PLC {self.address}:{self.tcp_port} S7连接失败 '
                f'(Rack {self.rack}/Slot {self.slot})：{exc}{hint}'
            ) from exc
        self.connected = True
        if not self.is_connected():
            self.disconnect()
            raise ConnectionError(f'PLC {self.address}:{self.tcp_port} S7 客户端未确认连接成功')
        return True

    def disconnect(self):
        client, self.client = self.client, None
        self.connected = False
        if client is not None:
            try:
                client.disconnect()
            finally:
                destroy = getattr(client, 'destroy', None)
                if callable(destroy):
                    destroy()

    def is_connected(self):
        if not (self.client and self.connected):
            return False
        getter = getattr(self.client, 'get_connected', None)
        return bool(getter()) if getter else True

    def read(self, db_number, offset, size):
        # Heartbeat byte reads must not inherit the input scan's rate limit.
        # The adapter still serializes this read/modify/write with all PLC I/O.
        try:
            if db_number == self.heartbeat_db and offset == self.heartbeat_offset and size == 1:
                return bytes(self.client.db_read(db_number, offset, size))
            from apps.devices.plc_io import plc_read_interval
            with plc_read_interval(self):
                return bytes(self.client.db_read(db_number, offset, size))
        except Exception:
            self.connected = False
            raise

    def write(self, db_number, offset, data):
        if self.read_only:
            raise ValueError('PLC 读取连接禁止写入')
        profile = get_active_profile()
        if db_number == profile.db_number:
            for point in profile.points:
                if (point.direction == 'IN' and point.data_type != 'BOOL'
                        and offset < point.offset + point.size and point.offset < offset + len(data)):
                    raise ValueError(f'PLC 写入范围与只读输入 {point.name} 重叠，禁止写入')
        try:
            self.client.db_write(db_number, offset, bytearray(data))
        except Exception:
            self.connected = False
            raise


class MemoryPLCTransport:
    """In-memory Siemens DB transport for deterministic integration tests."""

    def __init__(self, size=None):
        self.buffer = bytearray(get_active_profile().db_size if size is None else size)
        self.connected = False

    def _ensure_capacity(self, needed):
        if needed > len(self.buffer):
            self.buffer.extend(bytearray(needed - len(self.buffer)))

    def connect(self):
        self.connected = True
        return True

    def disconnect(self):
        self.connected = False

    def is_connected(self):
        return self.connected

    def read(self, db_number, offset, size):
        if not self.connected:
            raise ConnectionError('PLC 未连接')
        self._ensure_capacity(offset + size)
        return bytes(self.buffer[offset:offset + size])

    def write(self, db_number, offset, data):
        if not self.connected:
            raise ConnectionError('PLC 未连接')
        self._ensure_capacity(offset + len(data))
        self.buffer[offset:offset + len(data)] = data


class PLCAdapter(BaseDeviceAdapter):
    """Typed read/write facade for a DB mapping profile (defaults to outer DB2)."""

    def __init__(
        self,
        transport=None,
        *,
        address='',
        rack=0,
        slot=1,
        tcp_port=102,
        heartbeat_interval=1,
        db_profile: DBMappingProfile | None = None,
        audit_heartbeat=False,
    ):
        self._explicit_db_profile = db_profile
        self.audit_heartbeat = audit_heartbeat
        active_profile = self.db_profile
        hb_point = active_profile.points_by_name.get('heartbeat')
        self.transport = transport or Snap7Transport(
            address,
            rack,
            slot,
            tcp_port,
            heartbeat_db=active_profile.db_number,
            heartbeat_offset=hb_point.offset if hb_point else 70,
        )
        self.heartbeat_interval = 0.5  # Fixed half-period, including legacy DB settings.
        self._scan_complete = None
        self.last_decode_warnings: dict[str, str] = {}
        self._heartbeat_external_suppressed = False

    @property
    def db_profile(self) -> DBMappingProfile:
        return self._explicit_db_profile or get_active_profile()

    @db_profile.setter
    def db_profile(self, value: DBMappingProfile | None) -> None:
        self._explicit_db_profile = value

    @property
    def db_number(self) -> int:
        return self.db_profile.db_number

    @property
    def points_by_name(self):
        return self.db_profile.points_by_name

    def connect(self):
        self._scan_complete = None
        self.last_decode_warnings = {}
        return self.transport.connect()

    def disconnect(self):
        from apps.devices.plc_io import plc_io
        self._scan_complete = None
        self.last_decode_warnings = {}
        with plc_io(self.transport):
            self.transport.disconnect()
        return True

    def is_online(self):
        return self.transport.is_connected()

    def read(self, key):
        return self.read_point(key)

    def write(self, key, value):
        self.write_point(key, value)
        return True

    def execute(self, command, payload=None):
        if command == 'snapshot':
            return self.read_snapshot()
        raise ValueError(f'不支持的 PLC 命令: {command}')

    def _ensure_connected(self):
        if not self.is_online():
            self.connect()

    def read_point(self, name):
        from apps.devices.plc_io import plc_io
        db_number = self.db_profile.db_number
        point = self.db_profile.points_by_name[name]
        with plc_io(self.transport):
            self._ensure_connected()
            data = self.transport.read(db_number, point.offset, point.size)
        return decode_value(point, data)

    def write_point(self, name, value):
        from apps.devices.plc_io import plc_io
        db_number = self.db_profile.db_number
        point = self.db_profile.points_by_name[name]
        # PLC owns all inputs. Only the in-memory simulator may seed them.
        if point.direction != 'OUT' and not isinstance(self.transport, MemoryPLCTransport):
            raise ValueError(f'PLC 输入点位 {name} 只允许读取，禁止写入')
        self._check_output_overlap(point)
        data = encode_value(point, value)
        with plc_io(self.transport):
            self._ensure_connected()
            if point.data_type == 'BOOL':
                current = bytearray(self.transport.read(db_number, point.offset, 1))
                mask = 1 << point.bit
                current[0] = (current[0] | mask) if bool(value) else (current[0] & ~mask)
                data = bytes(current)
            self.transport.write(db_number, point.offset, data)
            if name == 'heartbeat':
                from apps.devices.heartbeat_status import publish
                publish(
                    bool(value),
                    f'DB{db_number}.DBX{point.offset}.{point.bit}',
                    interval=self.heartbeat_interval,
                    short_address=f'{point.offset}.{point.bit}',
                )

    def _check_output_overlap(self, point):
        if point.direction != 'OUT':
            return
        db_number = self.db_profile.db_number
        for other in self.db_profile.points_by_name.values():
            if other.name == point.name:
                continue
            if point.data_type == other.data_type == 'BOOL' and point.bit != other.bit:
                continue
            if point.offset < other.offset + other.size and other.offset < point.offset + point.size:
                raise ValueError(
                    f'PLC 地址冲突：输出 {point.name} DB{db_number}.DBB{point.offset} '
                    f'与{other.direction} {other.description} DB{db_number}.DBB{other.offset} 重叠；'
                    '请核对 PLC 地址后再写回，禁止覆盖其他点位')

    def read_snapshot(self):
        from apps.devices.plc_io import plc_io
        db_number = self.db_profile.db_number
        points = self.db_profile.points_by_name
        target_points = {
            name: point for name, point in points.items()
            if point.direction == 'IN' or name in ('heartbeat', 'workstation_locked')
        }
        db_size = self.db_profile.db_size
        with plc_io(self.transport):
            self._ensure_connected()
            if db_size <= 200:
                raw = self.transport.read(db_number, 0, db_size)
                return {
                    name: decode_value(point, raw[point.offset:point.offset + point.size])
                    for name, point in target_points.items()
                }
            return {
                name: decode_value(point, self.transport.read(db_number, point.offset, point.size))
                for name, point in target_points.items()
            }

    def _decode_listener_point(self, point, chunk, warnings):
        if len(chunk) < point.size:
            raise ValueError(f'{point.name} 数据不足: {len(chunk)} < {point.size}')
        try:
            return decode_value(point, chunk)
        except ValueError as exc:
            if point.data_type != 'STRING[20]':
                raise
            addr = format_db_address(
                point.data_type,
                point.offset,
                point.bit,
                db_number=self.db_profile.db_number,
            )
            warnings[point.name] = f'{point.description}（{addr}）格式异常：{exc}'
            # Unknown is distinct from a successfully read empty PLC string.
            return None

    def read_listener_snapshot(self):
        """Sample input levels, then read the barcode after a scan-complete edge."""
        from apps.devices.plc_io import plc_io
        db_number = self.db_profile.db_number
        points = self.db_profile.points_by_name
        in_points = {name: point for name, point in points.items() if point.direction == 'IN'}
        start_offset = min(point.offset for point in in_points.values())
        end_offset = max(point.offset + point.size for point in in_points.values())
        span = end_offset - start_offset
        scan = in_points['scan_complete']
        product = in_points['product_barcode']
        warnings = {}
        with plc_io(self.transport):
            self._ensure_connected()
            if span <= 200:
                raw = self.transport.read(db_number, start_offset, span)
                if len(raw) != span:
                    raise ConnectionError(
                        f'PLC 输入读取长度不完整：DB{db_number}.DBB{start_offset}～{end_offset - 1}'
                    )
                s_rel = scan.offset - start_offset
                complete = decode_value(scan, raw[s_rel:s_rel + scan.size])
                if complete and self._scan_complete is False:
                    # Read the actual S7 STRING only after seeing scan_complete rise.
                    # Keep it in this sample so delayed MES work cannot read a later code.
                    barcode = self.transport.read(db_number, product.offset, product.size)
                    if len(barcode) < product.size:
                        raise ValueError(f'{product.name} 数据不足: {len(barcode)} < {product.size}')
                    p_rel = product.offset - start_offset
                    raw = raw[:p_rel] + barcode + raw[p_rel + product.size:]
                values = {
                    name: self._decode_listener_point(
                        point,
                        raw[point.offset - start_offset:point.offset - start_offset + point.size],
                        warnings,
                    )
                    for name, point in in_points.items()
                }
            else:
                values = {}
                for name, point in in_points.items():
                    chunk = self.transport.read(db_number, point.offset, point.size)
                    values[name] = self._decode_listener_point(point, chunk, warnings)
                complete = bool(values['scan_complete'])
                if complete and self._scan_complete is False:
                    barcode = self.transport.read(db_number, product.offset, product.size)
                    warnings.pop('product_barcode', None)
                    values['product_barcode'] = self._decode_listener_point(product, barcode, warnings)
            self.last_decode_warnings = warnings
            self._scan_complete = complete
            return values

    def manual_debug(self, enabled=None):
        from apps.devices.plc_io import plc_io, read_shared_state, write_shared_state
        db_number = self.db_profile.db_number
        point = self.db_profile.points_by_name['heartbeat']
        with plc_io(self.transport) as handle:
            if handle is None:
                paused = getattr(self.transport, '_heartbeat_paused', False)
            else:
                paused = read_shared_state(handle) == b'paused'
            if enabled is None:
                return paused
            if enabled:
                self._check_output_overlap(point)
                self._ensure_connected()
                data = bytearray(self.transport.read(db_number, point.offset, 1))
                data[0] &= ~(1 << point.bit)
                self.transport.write(db_number, point.offset, data)
                from apps.devices.heartbeat_status import publish_paused
                publish_paused(
                    f'DB{db_number}.DBX{point.offset}.{point.bit}',
                    short_address=f'{point.offset}.{point.bit}',
                )
            if handle is None:
                self.transport._heartbeat_paused = enabled
            elif paused != enabled:
                write_shared_state(handle, b'paused' if enabled else b'')
            if not enabled:
                from apps.devices.heartbeat_status import clear_paused
                clear_paused(
                    f'DB{db_number}.DBX{point.offset}.{point.bit}',
                    short_address=f'{point.offset}.{point.bit}',
                )
            return enabled

    def tick_heartbeat(self):
        """Toggle heartbeat bit every 0.5s, shared across local channels."""
        from apps.devices.plc_io import plc_io, read_shared_state, read_timestamp, write_shared_state
        points = self.db_profile.points_by_name
        if 'heartbeat' not in points:
            return False
        db_number = self.db_profile.db_number
        point = points['heartbeat']
        if self._explicit_db_profile is None and hasattr(self.transport, 'heartbeat_db'):
            self.transport.heartbeat_db = db_number
            self.transport.heartbeat_offset = point.offset
        address = f'DB{db_number}.DBX{point.offset}.{point.bit}'
        short_address = f'{point.offset}.{point.bit}'
        self._check_output_overlap(point)
        from apps.devices import heartbeat_status
        written = False
        try:
            with plc_io(self.transport) as handle:
                self._ensure_connected()
                now = time.time()
                if handle is None:
                    if getattr(self.transport, '_heartbeat_paused', False):
                        heartbeat_status.publish_paused(address, short_address=short_address)
                        return False
                    previous = getattr(self.transport, '_heartbeat_at', None)
                else:
                    saved = read_shared_state(handle)
                    if saved == b'paused':
                        heartbeat_status.publish_paused(address, short_address=short_address)
                        return False
                    previous = read_timestamp(saved)
                from apps.devices.health import external_heartbeat_gate
                allowed, external_detail = external_heartbeat_gate()
                if not allowed:
                    data = bytearray(self.transport.read(db_number, point.offset, 1))
                    if data[0] & (1 << point.bit):
                        data[0] &= ~(1 << point.bit)
                        self.transport.write(db_number, point.offset, data)
                    heartbeat_status.publish_external_offline(
                        address,
                        short_address=short_address,
                        detail=external_detail,
                    )
                    if not self._heartbeat_external_suppressed:
                        self._heartbeat_external_suppressed = True
                        logging.getLogger('plc_listener').warning(
                            '检测到外部电脑不在线，已停止向 PLC 发送心跳（%s）：%s',
                            address,
                            external_detail or '外部电脑离线',
                        )
                    return False
                if self._heartbeat_external_suppressed:
                    self._heartbeat_external_suppressed = False
                    logging.getLogger('plc_listener').info(
                        '检测到外部电脑已恢复在线，恢复向 PLC 发送心跳（%s）',
                        address,
                    )
                data = bytearray(self.transport.read(db_number, point.offset, 1))
                if (previous is None or now < previous
                        or now - previous >= self.heartbeat_interval):
                    data[0] ^= 1 << point.bit
                    self.transport.write(db_number, point.offset, data)
                    written = True
                    heartbeat_status.publish(
                        decode_value(point, data),
                        address,
                        interval=self.heartbeat_interval,
                        short_address=short_address,
                    )
                    if handle is None:
                        self.transport._heartbeat_at = now
                    else:
                        write_shared_state(handle, str(now).encode('ascii'))
                val = decode_value(point, data)
        except Exception as exc:
            heartbeat_status.publish_error(exc, address=address, short_address=short_address)
            if self.audit_heartbeat:
                from apps.devices.listener_logs import event
                event('plc', '心跳通信异常', '翻转心跳', str(exc), level='ERROR',
                      event_code='plc.heartbeat_failed', point='heartbeat', address=address)
            raise
        if written and self.audit_heartbeat:
            from apps.devices.listener_logs import event
            event('plc', '每 0.5 秒心跳翻转', '向 PLC 写入在线心跳', '写调用完成',
                  event_code='plc.output_written', point='heartbeat', value=val,
                  db=db_number, offset=point.offset, bit=point.bit, address=address)
        return val

    @contextmanager
    def maintain_heartbeat(self):
        """Keep heartbeat alive during camera/MES work, using serialized PLC I/O."""
        if 'heartbeat' not in self.db_profile.points_by_name:
            yield
            return
        self.tick_heartbeat()
        stop = threading.Event()
        errors = []

        def run():
            while not stop.wait(self.heartbeat_interval):
                try:
                    self.tick_heartbeat()
                except Exception as exc:
                    errors.append(exc)
                    return

        thread = threading.Thread(target=run, name='plc-heartbeat', daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=max(2.0, float(self.heartbeat_interval or 0.5) * 4.0))
        if errors:
            raise ConnectionError(f'PLC 心跳失败：{errors[0]}') from errors[0]

    def read_signal(self, signal_name):
        return self.read_point(signal_name)

    def write_signal(self, signal_name, value):
        self.write_point(signal_name, value)
        return True

    def read_robot_pose(self, robot_code: str = 'ROBOT-01') -> dict:
        """
        从PLC读取机器人当前位姿（T_base_flange）

        Args:
            robot_code: 机器人设备代码

        Returns:
            机器人位姿字典 {
                'success': bool,
                'pose': {'x': float, 'y': float, 'z': float, 'rx': float, 'ry': float, 'rz': float},
                'timestamp': str
            }
        """
        raise NotImplementedError

    def send_rack_offsets(self, payload: dict, *, rack_slot: int | None = None) -> dict:
        """下发指定料架层高视觉补偿 Z[0..4]；Z[0] 固定为 0，未计算的层默认写 0。"""
        from apps.devices.plc_db100 import normalize_rack_slot, position_z_values
        slot = normalize_rack_slot(
            rack_slot if rack_slot is not None else (payload.get('rack_slot', 1) if isinstance(payload, dict) else 1)
        )
        values = position_z_values(payload, rack_slot=slot)
        for name, value in values.items():
            self.write_point(name, value)
        for name, value in values.items():
            actual = self.read_point(name)
            if actual != value:
                raise ValueError(f'{name} 写后回读不一致：期望值={value}，实际值={actual}')
        return {'success': True, 'rack_slot': slot, 'echo': payload, 'sent': values}

    def send_offsets(self, product_code, side, x, y, z):
        """已废弃，请改用 send_rack_offsets()。保留以兼容旧代码。"""
        raise NotImplementedError

    def send_workstation_lock(self, reason):
        self.write_point('workstation_locked', True)
        return {'success': True, 'locked': True, 'reason': reason}

    def send_workstation_unlock(self):
        self.write_point('workstation_locked', False)
        return {'success': True, 'locked': False}
