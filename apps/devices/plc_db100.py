"""Siemens S7 DB communication contract, value codecs, and page-scoped DB mapping.

Outer production auto mode always uses the fixed standard DB2 contract
(inputs DB2.DBB0..69, outputs DB2.DBB70..101).

The PLC simulation / debug page maintains its own independent DB mapping profile
(persisted in DATA_DIR/plc_sim_db_mapping.json, defaulting to DB2 inputs 102..171
and outputs 70..101) so engineers can manually simulate or auto-read a real PLC
debug DB block without ever clashing with or altering outer auto-mode DB2 inputs.
"""
from __future__ import annotations

import json
import math
import re
import struct
import threading
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class DB100Point:
    name: str
    offset: int
    data_type: str
    direction: str
    description: str
    size: int
    bit: int = 0


@dataclass(frozen=True)
class DBMappingProfile:
    db_number: int
    points: tuple[DB100Point, ...]
    points_by_name: dict[str, DB100Point]
    reserved_by_name: dict[str, DB100Point]
    db_size: int


DB_NUMBER = 2
DEFAULT_DB_NUMBER = 2
OUTER_INPUT_END_BYTE = 70  # Outer auto mode owns DB2.DBB0..69 exclusively.
DEFAULT_SIM_INPUT_SHIFT = 102  # Default page debug inputs start at DB2.DBB102..171.
PLC_SCAN_INTERVAL = 0.02  # Minimum gap after a scan completes, shared by all listeners.
POSITION_FAILURE_OFFSET = 0.0  # 无法计算时覆盖两组 XYZ 为零
MAX_DB_NUMBER = 65535
MAX_BYTE_OFFSET = 4095


def _point(name, offset, data_type, direction, description, size, bit=0):
    return DB100Point(name, offset, data_type, direction, description, size, bit)


DEFAULT_DB100_POINTS: tuple[DB100Point, ...] = (
    _point('product_barcode', 0, 'STRING[20]', 'IN', '当前产品条码', 22, 0),
    _point('scan_complete', 22, 'BOOL', 'IN', '扫码完成', 1, 0),
    _point('rack_barcode', 24, 'STRING[20]', 'IN', '料框码 1', 22),
    _point('rack_barcode_2', 46, 'STRING[20]', 'IN', '料框码 2', 22),
    _point('position_trigger', 68, 'BOOL', 'IN', '3D 定位触发', 1, 3),
    _point('foam_trigger', 68, 'BOOL', 'IN', '2D 泡棉视觉检测触发（按配方时间录制）', 1, 4),
    _point('boxing_trigger', 68, 'BOOL', 'IN', 'MES 封箱上传触发 1', 1, 5),
    _point('boxing_trigger_2', 68, 'BOOL', 'IN', 'MES 封箱上传触发 2', 1, 6),
    _point('rack_working', 68, 'BOOL', 'IN', '料箱 1 工作中', 1, 7),
    _point('rack_working_2', 69, 'BOOL', 'IN', '料箱 2 工作中', 1, 0),
    _point('heartbeat', 70, 'BOOL', 'OUT', 'AGV 在线心跳（每 0.5 秒翻转）', 1, 0),
    _point('product_mes_upload_done', 70, 'BOOL', 'OUT', '单件 MES 上传完成确认（产品条码与料框绑定）', 1, 3),
    _point('product_mes_upload_success', 70, 'BOOL', 'OUT', '单件 MES 上传结果（产品条码与料框绑定）', 1, 4),
    _point('position_done', 71, 'BOOL', 'OUT', '3D 定位完成确认', 1, 1),
    _point('position_success', 71, 'BOOL', 'OUT', '3D 定位结果', 1, 2),
    _point('layer_delta_x', 72, 'REAL', 'OUT', '当前层视觉补偿 ΔX1', 4, 0),
    _point('layer_delta_y', 76, 'REAL', 'OUT', '当前层视觉补偿 ΔY1', 4, 0),
    _point('layer_delta_z', 80, 'REAL', 'OUT', '当前层视觉补偿 ΔZ1', 4, 0),
    _point('layer_delta_x2', 84, 'REAL', 'OUT', '当前层视觉补偿 ΔX2', 4, 0),
    _point('layer_delta_y2', 88, 'REAL', 'OUT', '当前层视觉补偿 ΔY2', 4, 0),
    _point('layer_delta_z2', 92, 'REAL', 'OUT', '当前层视觉补偿 ΔZ2', 4, 0),
    _point('foam_done', 96, 'BOOL', 'OUT', '泡棉检测完成确认', 1, 0),
    _point('foam_ok', 96, 'BOOL', 'OUT', '泡棉检测结果（合格=1，不合格=0）', 1, 1),
    _point('rack_type_code_2', 100, 'INT', 'OUT', '料架种类 2', 2),
    _point('rack_type_code', 98, 'INT', 'OUT', '料架种类 1', 2),
)

DEFAULT_POINTS_BY_NAME: dict[str, DB100Point] = {
    point.name: point for point in DEFAULT_DB100_POINTS
}

DEFAULT_RESERVED_INPUT_POINTS: dict[str, DB100Point] = {
    'rack_arrive_trigger_1': _point('rack_arrive_trigger_1', 68, 'BOOL', 'IN', '料框到位触发 1', 1, 0),
    'rack_arrive_trigger_2': _point('rack_arrive_trigger_2', 68, 'BOOL', 'IN', '料框到位触发 2', 1, 1),
    'recipe_verify_trigger': _point('recipe_verify_trigger', 68, 'BOOL', 'IN', '配方校验触发', 1, 2),
}

# Fixed outer auto-mode constants (never mutated by simulation/debug page overrides).
DB100_POINTS: tuple[DB100Point, ...] = DEFAULT_DB100_POINTS
DB_SIZE = max(point.offset + point.size for point in DEFAULT_DB100_POINTS)
ACTIVE_OUTPUT_NAMES = frozenset(point.name for point in DEFAULT_DB100_POINTS if point.direction == 'OUT')
POINTS_BY_NAME: dict[str, DB100Point] = dict(DEFAULT_POINTS_BY_NAME)

DEFAULT_OUTER_PROFILE = DBMappingProfile(
    db_number=DEFAULT_DB_NUMBER,
    points=DEFAULT_DB100_POINTS,
    points_by_name=dict(DEFAULT_POINTS_BY_NAME),
    reserved_by_name=dict(DEFAULT_RESERVED_INPUT_POINTS),
    db_size=DB_SIZE,
)


def _make_default_sim_profile() -> DBMappingProfile:
    """Default simulation/debug DB mapping: DB2 inputs 102..171, outputs 70..101."""
    sim_points = tuple(
        replace(pt, offset=pt.offset + DEFAULT_SIM_INPUT_SHIFT) if pt.direction == 'IN' else pt
        for pt in DEFAULT_DB100_POINTS
    )
    sim_reserved = {
        key: replace(pt, offset=pt.offset + DEFAULT_SIM_INPUT_SHIFT)
        for key, pt in DEFAULT_RESERVED_INPUT_POINTS.items()
    }
    size = max(
        max(p.offset + p.size for p in sim_points),
        max(p.offset + p.size for p in sim_reserved.values()),
    )
    return DBMappingProfile(
        db_number=DEFAULT_DB_NUMBER,
        points=sim_points,
        points_by_name={p.name: p for p in sim_points},
        reserved_by_name=sim_reserved,
        db_size=size,
    )


DEFAULT_SIM_PROFILE = _make_default_sim_profile()

_sim_lock = threading.RLock()
_sim_profile: DBMappingProfile = DEFAULT_SIM_PROFILE
_sim_loaded_signature: tuple[str, bool, int, int] | None = None


def get_db_number() -> int:
    return DEFAULT_DB_NUMBER


def get_db_size() -> int:
    return DB_SIZE


def get_points() -> tuple[DB100Point, ...]:
    return DEFAULT_DB100_POINTS


def get_points_by_name() -> dict[str, DB100Point]:
    return dict(DEFAULT_POINTS_BY_NAME)


def get_point(name: str) -> DB100Point:
    return DEFAULT_POINTS_BY_NAME[name]


def sim_mapping_file_path() -> Path | None:
    try:
        from django.conf import settings
        if not settings.configured:
            return None
        data_dir = getattr(settings, 'DATA_DIR', None)
        if not data_dir:
            return None
        return Path(data_dir) / 'plc_sim_db_mapping.json'
    except Exception:
        return None


def address_prefix(data_type: str, db_number: int | None = None) -> str:
    db = DEFAULT_DB_NUMBER if db_number is None else int(db_number)
    if data_type == 'BOOL':
        return f'DB{db}.DBX'
    if data_type == 'REAL':
        return f'DB{db}.DBD'
    if data_type == 'INT':
        return f'DB{db}.DBW'
    return f'DB{db}.DBB'


def format_offset_text(data_type: str, offset: int, bit: int = 0) -> str:
    if data_type == 'BOOL':
        return f'{int(offset)}.{int(bit)}'
    return str(int(offset))


def format_db_address(data_type: str, offset: int, bit: int = 0, *, db_number: int | None = None) -> str:
    return f'{address_prefix(data_type, db_number)}{format_offset_text(data_type, offset, bit)}'


_FULL_ADDR_RE = re.compile(
    r'^(?:DB(\d+)\.)?(?:(DBX|DBB|DBW|DBD))?(\d+)(?:\.(\d+))?$',
    re.IGNORECASE,
)


def parse_point_address(
    raw_value: Any,
    data_type: str,
    *,
    expected_db: int | None = None,
    label: str = '',
) -> tuple[int, int]:
    """Parse user-entered DB offset/address such as '124.0', 'DBX124.0', 'DB2.DBB102', '72'."""
    name_prefix = f'{label}：' if label else ''
    if isinstance(raw_value, dict):
        if 'offset' not in raw_value:
            raise ValueError(f'{name_prefix}缺少字节偏移 offset')
        raw_off = raw_value.get('offset')
        raw_bit = raw_value.get('bit', 0)
        if isinstance(raw_off, bool) or isinstance(raw_bit, bool):
            raise ValueError(f'{name_prefix}地址偏移必须是整数')
        try:
            offset = int(raw_off)
            bit = int(raw_bit)
        except (TypeError, ValueError) as exc:
            raise ValueError(f'{name_prefix}地址偏移必须是整数') from exc
        if not (0 <= offset <= MAX_BYTE_OFFSET):
            raise ValueError(f'{name_prefix}字节偏移必须在 0～{MAX_BYTE_OFFSET} 之间')
        if data_type == 'BOOL':
            if not (0 <= bit <= 7):
                raise ValueError(f'{name_prefix}Bool 位偏移必须在 0～7 之间')
            return offset, bit
        if bit != 0:
            raise ValueError(f'{name_prefix}非 Bool 点位必须按整字节对齐（位偏移为 0）')
        return offset, 0

    text = str(raw_value if raw_value is not None else '').strip().replace(' ', '')
    if not text:
        raise ValueError(f'{name_prefix}地址不能为空')

    match = _FULL_ADDR_RE.match(text)
    if not match:
        example = '124.0 或 DBX124.0' if data_type == 'BOOL' else '102 或 DBB102'
        raise ValueError(f'{name_prefix}地址格式无效（{text}），请输入如 {example}')

    db_str, area_str, off_str, bit_str = match.groups()
    if db_str is not None and expected_db is not None and int(db_str) != int(expected_db):
        raise ValueError(
            f'{name_prefix}地址块号 DB{int(db_str)} 与顶部 DB{int(expected_db)} 不一致，'
            '请先统一顶部 DB 块号或仅填写偏移地址'
        )
    if area_str:
        area = area_str.upper()
        expected_area = {'BOOL': 'DBX', 'REAL': 'DBD', 'INT': 'DBW'}.get(data_type, 'DBB')
        if area != expected_area:
            raise ValueError(f'{name_prefix}{data_type} 点位应使用 {expected_area}，不能使用 {area}')

    offset = int(off_str)
    if not (0 <= offset <= MAX_BYTE_OFFSET):
        raise ValueError(f'{name_prefix}字节偏移必须在 0～{MAX_BYTE_OFFSET} 之间')

    if data_type == 'BOOL':
        if bit_str is None:
            raise ValueError(f'{name_prefix}Bool 地址请使用 字节.位 格式（例如 124.0）')
        bit = int(bit_str)
        if not (0 <= bit <= 7):
            raise ValueError(f'{name_prefix}Bool 位偏移必须在 0～7 之间')
        return offset, bit

    if bit_str is not None and int(bit_str) != 0:
        raise ValueError(f'{name_prefix}非 Bool 点位必须按整字节对齐（位偏移只能为 0）')
    return offset, 0


def validate_profile_no_overlaps(all_points: list[DB100Point], db_number: int) -> None:
    for idx, first in enumerate(all_points):
        for second in all_points[idx + 1:]:
            if first.data_type == 'BOOL' and second.data_type == 'BOOL':
                if first.offset == second.offset and first.bit == second.bit:
                    addr = format_db_address('BOOL', first.offset, first.bit, db_number=db_number)
                    raise ValueError(f'地址冲突：{first.description} 与 {second.description} 共用了同一位 {addr}')
                continue
            if first.offset < second.offset + second.size and second.offset < first.offset + first.size:
                addr1 = format_db_address(first.data_type, first.offset, first.bit, db_number=db_number)
                addr2 = format_db_address(second.data_type, second.offset, second.bit, db_number=db_number)
                r1 = f'{first.offset}～{first.offset + first.size - 1}' if first.size > 1 else str(first.offset)
                r2 = f'{second.offset}～{second.offset + second.size - 1}' if second.size > 1 else str(second.offset)
                raise ValueError(
                    f'地址冲突：{first.description}（{addr1}，占字节 {r1}）'
                    f'与 {second.description}（{addr2}，占字节 {r2}）重叠'
                )


def validate_distinct_from_outer_db(profile: DBMappingProfile) -> None:
    """Enforce that page DB addresses never collide with outer auto-mode DB2.DBB0..69."""
    if profile.db_number != DEFAULT_OUTER_PROFILE.db_number:
        return
    checked = list(profile.points) + list(profile.reserved_by_name.values())
    for pt in checked:
        if pt.offset < OUTER_INPUT_END_BYTE:
            addr = format_db_address(pt.data_type, pt.offset, pt.bit, db_number=profile.db_number)
            raise ValueError(
                f'地址冲突：{pt.description}（{addr}）与外边自动模式的 DB{DEFAULT_DB_NUMBER} 输入区'
                f'（DB{DEFAULT_DB_NUMBER}.DBB0～{OUTER_INPUT_END_BYTE - 1}）不能相同或重叠；'
                f'请修改为 {DEFAULT_SIM_INPUT_SHIFT} 及以上偏移，或更换其他 DB 块号（如 DB100）'
            )


def _file_signature(path: Path | None) -> tuple[str, bool, int, int]:
    if path is None:
        return ('', False, 0, 0)
    try:
        stat = path.stat()
        return (str(path), True, stat.st_mtime_ns, stat.st_size)
    except OSError:
        return (str(path), False, 0, 0)


def _build_sim_profile_from_dict(raw: dict[str, Any]) -> DBMappingProfile:
    if not isinstance(raw, dict):
        raise ValueError('DB 地址配置文件格式无效')
    raw_db = raw.get('db_number', DEFAULT_SIM_PROFILE.db_number)
    if isinstance(raw_db, bool):
        raise ValueError('DB 块号必须是正整数')
    try:
        db_number = int(raw_db)
    except (TypeError, ValueError) as exc:
        raise ValueError('DB 块号必须是正整数') from exc
    if not (1 <= db_number <= MAX_DB_NUMBER):
        raise ValueError(f'DB 块号必须在 1～{MAX_DB_NUMBER} 之间')

    point_overrides = raw.get('points') or {}
    reserved_overrides = raw.get('reserved') or {}
    if not isinstance(point_overrides, dict) or not isinstance(reserved_overrides, dict):
        raise ValueError('点位地址映射必须是对象')

    built_points: list[DB100Point] = []
    for default_pt in DEFAULT_SIM_PROFILE.points:
        if default_pt.name in point_overrides:
            off, bit = parse_point_address(
                point_overrides[default_pt.name],
                default_pt.data_type,
                expected_db=db_number,
                label=default_pt.description,
            )
            built_points.append(replace(default_pt, offset=off, bit=bit))
        else:
            built_points.append(default_pt)

    built_reserved: dict[str, DB100Point] = {}
    for key, default_pt in DEFAULT_SIM_PROFILE.reserved_by_name.items():
        if key in reserved_overrides:
            off, bit = parse_point_address(
                reserved_overrides[key],
                default_pt.data_type,
                expected_db=db_number,
                label=default_pt.description,
            )
            built_reserved[key] = replace(default_pt, offset=off, bit=bit)
        else:
            built_reserved[key] = default_pt

    all_points = built_points + list(built_reserved.values())
    validate_profile_no_overlaps(all_points, db_number)
    size = max(p.offset + p.size for p in all_points)
    profile = DBMappingProfile(
        db_number=db_number,
        points=tuple(built_points),
        points_by_name={p.name: p for p in built_points},
        reserved_by_name=built_reserved,
        db_size=size,
    )
    validate_distinct_from_outer_db(profile)
    return profile


def load_sim_db_mapping(*, force: bool = False) -> DBMappingProfile:
    """Load the page-scoped DB mapping profile from DATA_DIR/plc_sim_db_mapping.json."""
    global _sim_profile, _sim_loaded_signature
    with _sim_lock:
        path = sim_mapping_file_path()
        sig = _file_signature(path)
        if not force and _sim_loaded_signature == sig:
            return _sim_profile
        if not sig[1] or path is None:
            _sim_profile = DEFAULT_SIM_PROFILE
            _sim_loaded_signature = sig
            return _sim_profile
        try:
            raw = json.loads(path.read_text(encoding='utf-8-sig'))
            _sim_profile = _build_sim_profile_from_dict(raw)
        except Exception:
            _sim_profile = DEFAULT_SIM_PROFILE
        _sim_loaded_signature = sig
        return _sim_profile


def get_sim_db_profile() -> DBMappingProfile:
    return load_sim_db_mapping()


def is_custom_sim_mapping() -> bool:
    profile = get_sim_db_profile()
    if profile.db_number != DEFAULT_SIM_PROFILE.db_number:
        return True
    for pt in profile.points:
        default_pt = DEFAULT_SIM_PROFILE.points_by_name[pt.name]
        if (pt.offset, pt.bit) != (default_pt.offset, default_pt.bit):
            return True
    for key, pt in profile.reserved_by_name.items():
        default_pt = DEFAULT_SIM_PROFILE.reserved_by_name[key]
        if (pt.offset, pt.bit) != (default_pt.offset, default_pt.bit):
            return True
    return False


def save_sim_db_mapping(
    db_number: int,
    point_addresses: dict[str, Any] | None = None,
    reserved_addresses: dict[str, Any] | None = None,
) -> DBMappingProfile:
    """Validate (no overlaps, distinct from outer DB2.DBB0..69), persist, and activate."""
    global _sim_profile, _sim_loaded_signature
    with _sim_lock:
        current = load_sim_db_mapping()
        merged_points = {
            pt.name: {'offset': pt.offset, 'bit': pt.bit}
            for pt in current.points
        }
        for name, val in (point_addresses or {}).items():
            if name not in DEFAULT_SIM_PROFILE.points_by_name:
                raise ValueError(f'未知的 PLC 点位：{name}')
            merged_points[name] = val

        merged_reserved = {
            key: {'offset': pt.offset, 'bit': pt.bit}
            for key, pt in current.reserved_by_name.items()
        }
        for key, val in (reserved_addresses or {}).items():
            if key not in DEFAULT_SIM_PROFILE.reserved_by_name:
                raise ValueError(f'未知的保留点位：{key}')
            merged_reserved[key] = val

        profile = _build_sim_profile_from_dict({
            'db_number': db_number,
            'points': merged_points,
            'reserved': merged_reserved,
        })

        data = {
            'version': 1,
            'db_number': profile.db_number,
            'points': {pt.name: {'offset': pt.offset, 'bit': pt.bit} for pt in profile.points},
            'reserved': {k: {'offset': pt.offset, 'bit': pt.bit} for k, pt in profile.reserved_by_name.items()},
        }
        path = sim_mapping_file_path()
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f'plc-sim-db-{uuid.uuid4().hex}.tmp')
            try:
                tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
                tmp.replace(path)
            finally:
                tmp.unlink(missing_ok=True)
        _sim_profile = profile
        _sim_loaded_signature = _file_signature(path)
        return profile


def shift_sim_db_mapping(base_offset: int, *, db_number: int | None = None) -> DBMappingProfile:
    """Shift standard input/output layout uniformly by base_offset on the page DB profile."""
    if isinstance(base_offset, bool):
        raise ValueError('起始字节偏移必须是整数')
    try:
        shift = int(base_offset)
    except (TypeError, ValueError) as exc:
        raise ValueError('起始字节偏移必须是整数') from exc
    if not (0 <= shift <= MAX_BYTE_OFFSET - 102):
        raise ValueError(f'起始字节偏移必须在 0～{MAX_BYTE_OFFSET - 102} 之间')
    target_db = get_sim_db_profile().db_number if db_number is None else int(db_number)
    if target_db == DEFAULT_DB_NUMBER and shift < OUTER_INPUT_END_BYTE:
        raise ValueError(
            f'DB{DEFAULT_DB_NUMBER} 下起始偏移不能小于 {OUTER_INPUT_END_BYTE}（外边自动模式已占用 0～{OUTER_INPUT_END_BYTE - 1}）；'
            '请改用其他 DB 块号（如 DB100）或设置偏移 ≥ 102'
        )
    points = {
        pt.name: {'offset': pt.offset + shift, 'bit': pt.bit}
        for pt in DEFAULT_DB100_POINTS
    }
    reserved = {
        key: {'offset': pt.offset + shift, 'bit': pt.bit}
        for key, pt in DEFAULT_RESERVED_INPUT_POINTS.items()
    }
    return save_sim_db_mapping(target_db, points, reserved)


def reset_sim_db_mapping(*, delete_file: bool = True) -> DBMappingProfile:
    """Restore default page DB profile (DB2 inputs 102..171, outputs 70..101)."""
    global _sim_profile, _sim_loaded_signature
    with _sim_lock:
        path = sim_mapping_file_path()
        if delete_file and path is not None:
            path.unlink(missing_ok=True)
        _sim_profile = DEFAULT_SIM_PROFILE
        _sim_loaded_signature = _file_signature(path)
        return _sim_profile


def encode_value(point: DB100Point, value: Any) -> bytes:
    if point.data_type == 'BOOL':
        return bytes([1 << point.bit if bool(value) else 0])
    if point.data_type == 'INT':
        return struct.pack('>h', int(value))
    if point.data_type == 'REAL':
        numeric = float(value)
        if not math.isfinite(numeric):
            raise ValueError(f'{point.name} 不能写入非有限浮点数')
        return struct.pack('>f', numeric)
    if point.data_type == 'BYTE':
        return bytes([int(value) & 0xFF])
    if point.data_type == 'STRING[20]':
        raw = str(value).encode('ascii')
        if len(raw) > 20:
            raise ValueError(f'{point.name} 超过 STRING[20] 长度')
        return bytes([20, len(raw)]) + raw.ljust(20, b'\x00')
    raise ValueError(f'不支持的数据类型: {point.data_type}')


def _decode_s7_string(point: DB100Point, data: bytes) -> str:
    max_chars = point.size - 2
    maximum, current = data[0], data[1]
    if maximum <= max_chars and current <= maximum:
        return data[2:2 + current].decode('ascii').strip()
    # Compatibility fallback for raw ASCII / CHAR[N] written without the 2-byte S7
    # STRING header (e.g. PLC test tools writing String/CHAR directly at DBB102).
    # Printable ASCII bytes (0x20..0x7E) never overlap valid STRING[20] max headers (0..20).
    raw_region = data[:max_chars]
    if 0x20 <= raw_region[0] <= 0x7E and all(b == 0 or 0x20 <= b <= 0x7E for b in raw_region):
        return raw_region.split(b'\x00', 1)[0].decode('ascii').strip()
    raise ValueError(f'{point.name} 的 S7 STRING 头无效: max={maximum}, len={current}')


def decode_value(point: DB100Point, data: bytes) -> Any:
    if len(data) < point.size:
        raise ValueError(f'{point.name} 数据不足: {len(data)} < {point.size}')
    if point.data_type == 'BOOL':
        return bool(data[0] & (1 << point.bit))
    if point.data_type == 'INT':
        return struct.unpack('>h', data[:2])[0]
    if point.data_type == 'REAL':
        return struct.unpack('>f', data[:4])[0]
    if point.data_type == 'BYTE':
        return data[0]
    if point.data_type == 'STRING[20]':
        return _decode_s7_string(point, data)
    raise ValueError(f'不支持的数据类型: {point.data_type}')


def position_values(payload):
    """Validate all six offsets before writing any, rounding to Siemens REAL."""
    values = {}
    for axis in ('x', 'y', 'z', 'x2', 'y2', 'z2'):
        keys = (f'layer_delta_{axis}', f'compensation_{axis}', f'offset_{axis}')
        key = next((key for key in keys if key in payload), None)
        if key is None:
            if axis.endswith('2') and not any(
                f'{prefix}_{a}' in payload
                for prefix in ('layer_delta', 'compensation', 'offset')
                for a in ('x2', 'y2', 'z2')
            ):
                values[axis] = 0.0
                continue
            raise ValueError(f'缺少补偿 {axis}，必须提供两组 XYZ')
        point = DEFAULT_POINTS_BY_NAME[f'layer_delta_{axis}']
        values[axis] = decode_value(point, encode_value(point, payload[key]))
    return values
