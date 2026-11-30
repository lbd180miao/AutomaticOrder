"""Siemens DB2 adapter.

``Snap7Transport`` imports python-snap7 lazily so development and unit tests can
run without the native PLC dependency. ``MemoryPLCTransport`` is a byte-accurate
DB simulator used for offline end-to-end testing.
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager

from apps.devices.plc_db100 import (
    DB_NUMBER, DB_SIZE, POINTS_BY_NAME, decode_value, encode_value,
)

from .base import BaseDeviceAdapter


class Snap7Transport:
    def __init__(self, address, rack=0, slot=1, tcp_port=102):
        self.address = str(address).strip()
        self.rack = int(rack)
        self.slot = int(slot)
        self.tcp_port = int(tcp_port)
        self.client = None
        self.connected = False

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
        if db_number == DB_NUMBER and offset == 70 and size == 1:
            return bytes(self.client.db_read(db_number, offset, size))
        from apps.devices.plc_io import plc_read_interval
        with plc_read_interval(self):
            return bytes(self.client.db_read(db_number, offset, size))

    def write(self, db_number, offset, data):
        self.client.db_write(db_number, offset, bytearray(data))


class MemoryPLCTransport:
    """In-memory Siemens DB transport for deterministic integration tests."""

    def __init__(self, size=DB_SIZE):
        self.buffer = bytearray(size)
        self.connected = False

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
        return bytes(self.buffer[offset:offset + size])

    def write(self, db_number, offset, data):
        if not self.connected:
            raise ConnectionError('PLC 未连接')
        self.buffer[offset:offset + len(data)] = data


class PLCAdapter(BaseDeviceAdapter):
    """Typed read/write facade for the fixed DB2 contract."""

    def __init__(self, transport=None, *, address='', rack=0, slot=1, tcp_port=102, heartbeat_interval=1):
        self.transport = transport or Snap7Transport(address, rack, slot, tcp_port)
        self.heartbeat_interval = 0.5  # Fixed half-period, including legacy DB settings.
        self._scan_complete = None

    def connect(self):
        self._scan_complete = None
        return self.transport.connect()

    def disconnect(self):
        self._scan_complete = None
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
        from apps.devices.plc_io import plc_io, read_shared_state, read_timestamp, write_shared_state
        point = POINTS_BY_NAME[name]
        with plc_io(self.transport):
            self._ensure_connected()
            data = self.transport.read(DB_NUMBER, point.offset, point.size)
        return decode_value(point, data)

    def write_point(self, name, value):
        from apps.devices.plc_io import plc_io, read_shared_state, read_timestamp, write_shared_state
        point = POINTS_BY_NAME[name]
        self._check_output_overlap(point)
        data = encode_value(point, value)
        with plc_io(self.transport):
            self._ensure_connected()
            if point.data_type == 'BOOL':
                current = bytearray(self.transport.read(DB_NUMBER, point.offset, 1))
                mask = 1 << point.bit
                current[0] = (current[0] | mask) if bool(value) else (current[0] & ~mask)
                data = bytes(current)
            self.transport.write(DB_NUMBER, point.offset, data)

    @staticmethod
    def _check_output_overlap(point):
        if point.direction != 'OUT':
            return
        for other in POINTS_BY_NAME.values():
            if other.name == point.name:
                continue
            if point.data_type == other.data_type == 'BOOL' and point.bit != other.bit:
                continue
            if point.offset < other.offset + other.size and other.offset < point.offset + point.size:
                raise ValueError(
                    f'PLC 地址冲突：输出 {point.name} DB2.DBB{point.offset} '
                    f'与{other.direction} {other.description} DB2.DBB{other.offset} 重叠；'
                    '请核对 PLC 地址后再写回，禁止覆盖其他点位')

    def read_snapshot(self):
        from apps.devices.plc_io import plc_io, read_shared_state, read_timestamp, write_shared_state
        with plc_io(self.transport):
            self._ensure_connected()
            raw = self.transport.read(DB_NUMBER, 0, DB_SIZE)
        return {
            name: decode_value(point, raw[point.offset:point.offset + point.size])
            for name, point in POINTS_BY_NAME.items()
            if point.direction == 'IN' or name in ('heartbeat', 'workstation_locked')
        }

    def read_listener_snapshot(self):
        """Sample input levels, then read the barcode after a scan-complete edge."""
        from apps.devices.plc_io import plc_io, read_shared_state, read_timestamp, write_shared_state
        with plc_io(self.transport):
            self._ensure_connected()
            raw = self.transport.read(DB_NUMBER, 0, 70)
            if len(raw) != 70:
                raise ConnectionError('PLC 输入读取长度不完整：DB2.DBB0～69')
            scan = POINTS_BY_NAME['scan_complete']
            complete = decode_value(scan, raw[scan.offset:scan.offset + scan.size])
            if complete and self._scan_complete is False:
                # Read the actual S7 STRING only after seeing DB2.DBX22.0 rise.
                # Keep it in this sample so delayed MES work cannot read a later code.
                product = POINTS_BY_NAME['product_barcode']
                barcode = self.transport.read(DB_NUMBER, product.offset, product.size)
                decode_value(product, barcode)  # Do not consume an edge on a failed read.
                raw = barcode + raw[product.size:]
            values = {
                name: decode_value(point, raw[point.offset:point.offset + point.size])
                for name, point in POINTS_BY_NAME.items() if point.direction == 'IN'
            }
            self._scan_complete = complete
            return values

    def manual_debug(self, enabled=None):
        from apps.devices.plc_io import plc_io, read_shared_state, read_timestamp, write_shared_state
        point = POINTS_BY_NAME['heartbeat']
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
                data = bytearray(self.transport.read(DB_NUMBER, point.offset, 1))
                data[0] &= ~(1 << point.bit)
                self.transport.write(DB_NUMBER, point.offset, data)
            if handle is None:
                self.transport._heartbeat_paused = enabled
            elif paused != enabled:
                write_shared_state(handle, b'paused' if enabled else b'')
            return enabled

    def tick_heartbeat(self):
        """Toggle DB2.DBX70.0 every 0.5s, shared across local channels."""
        from apps.devices.plc_io import plc_io, read_shared_state, read_timestamp, write_shared_state
        if 'heartbeat' not in POINTS_BY_NAME:
            return False
        point = POINTS_BY_NAME['heartbeat']
        self._check_output_overlap(point)
        with plc_io(self.transport) as handle:
            self._ensure_connected()
            now = time.time()
            if handle is None:
                if getattr(self.transport, '_heartbeat_paused', False):
                    return False
                previous = getattr(self.transport, '_heartbeat_at', None)
            else:
                saved = read_shared_state(handle)
                if saved == b'paused':
                    return False
                previous = read_timestamp(saved)
            data = bytearray(self.transport.read(DB_NUMBER, point.offset, 1))
            if (previous is None or now < previous
                    or now - previous >= self.heartbeat_interval):
                data[0] ^= 1 << point.bit
                self.transport.write(DB_NUMBER, point.offset, data)
                if handle is None:
                    self.transport._heartbeat_at = now
                else:
                    write_shared_state(handle, str(now).encode('ascii'))
            return decode_value(point, data)

    @contextmanager
    def maintain_heartbeat(self):
        """Keep heartbeat alive during camera/MES work, using serialized PLC I/O."""
        if 'heartbeat' not in POINTS_BY_NAME:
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
            thread.join()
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

    def send_rack_offsets(self, payload: dict) -> dict:
        """下发 XYZ；第二组整体缺省时写零，部分缺失时拒绝写入。"""
        from apps.devices.plc_db100 import position_values
        values = position_values(payload)
        for axis, value in values.items():
            self.write_point(f'layer_delta_{axis}', value)
        for axis, value in values.items():
            if self.read_point(f'layer_delta_{axis}') != value:
                raise ValueError(f'{axis} 写后回读不一致')
        return {'success': True, 'echo': payload,
                'sent': {f'layer_delta_{axis}': value for axis, value in values.items()}}

    def send_offsets(self, product_code, side, x, y, z):
        """已废弃，请改用 send_rack_offsets()。保留以兼容旧代码。"""
        raise NotImplementedError

    def send_workstation_lock(self, reason):
        self.write_point('workstation_locked', True)
        return {'success': True, 'locked': True, 'reason': reason}

    def send_workstation_unlock(self):
        self.write_point('workstation_locked', False)
        return {'success': True, 'locked': False}
