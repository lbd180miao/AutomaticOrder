"""Siemens S7 DB communication contract and value codecs.

Production auto mode uses the standard DB2 contract
(outputs DB2.DBB70..101 & DB2.DBD102..138, inputs DB2.DBB142..211).
"""
from __future__ import annotations

import json
import math
import os
import re
import struct
import tempfile
import threading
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
    db_size: int


DB_NUMBER = 2
DEFAULT_DB_NUMBER = 2
MAX_DB_NUMBER = 65535
MAX_BYTE_OFFSET = 4095
PLC_SCAN_INTERVAL = 0.02  # Minimum gap after a scan completes, shared by all listeners.
POSITION_FAILURE_OFFSET = 999.0  # NG 时覆盖当前料架全部 Z[0..4] 为 999
RACK_Z_SLOT_COUNT = 5
MAPPING_FILENAME = 'plc_db_mapping.json'
PRIMARY_SLOT = 'primary'
COPY_SLOT = 'copy'
SLOT_LABELS: dict[str, str] = {
    PRIMARY_SLOT: 'DB2点位',
    COPY_SLOT: 'DB2点位副本',
}
VALID_SLOTS: tuple[str, ...] = (PRIMARY_SLOT, COPY_SLOT)


def _point(name, offset, data_type, direction, description, size, bit=0):
    return DB100Point(name, offset, data_type, direction, description, size, bit)


DEFAULT_DB100_POINTS: tuple[DB100Point, ...] = (
    _point('product_barcode', 142, 'STRING[20]', 'IN', '当前产品条码', 22, 0),
    _point('scan_complete', 164, 'BOOL', 'IN', '扫码完成', 1, 0),
    _point('rack_barcode', 166, 'STRING[20]', 'IN', '料框码 1', 22),
    _point('rack_barcode_2', 188, 'STRING[20]', 'IN', '料框码 2', 22),
    _point('position_trigger', 210, 'BOOL', 'IN', '3D 定位触发 1', 1, 3),
    _point('foam_trigger', 210, 'BOOL', 'IN', '2D 泡棉视觉检测触发', 1, 4),
    _point('boxing_trigger', 210, 'BOOL', 'IN', 'MES 封箱上传触发 1', 1, 5),
    _point('boxing_trigger_2', 210, 'BOOL', 'IN', 'MES 封箱上传触发 2', 1, 6),
    _point('rack_working', 210, 'BOOL', 'IN', '料箱 1 工作中', 1, 7),
    _point('rack_working_2', 211, 'BOOL', 'IN', '料箱 2 工作中', 1, 0),
    _point('position_trigger_2', 211, 'BOOL', 'IN', '3D 定位触发 2', 1, 1),
    _point('heartbeat', 70, 'BOOL', 'OUT', 'AGV 在线心跳（每 0.5 秒翻转）', 1, 0),
    _point('product_mes_upload_done', 70, 'BOOL', 'OUT', '单件 MES 上传完成确认', 1, 3),
    _point('product_mes_upload_success', 70, 'BOOL', 'OUT', '单件 MES 上传结果', 1, 4),
    _point('rack_done', 70, 'BOOL', 'OUT', '料框处理完成确认', 1, 5),
    _point('rack_result', 70, 'BOOL', 'OUT', '料框处理结果', 1, 6),
    _point('position_done', 71, 'BOOL', 'OUT', '3D 定位完成确认', 1, 1),
    _point('position_success', 71, 'BOOL', 'OUT', '3D 定位结果', 1, 2),
    _point('foam_done', 96, 'BOOL', 'OUT', '泡棉检测完成确认', 1, 0),
    _point('foam_ok', 96, 'BOOL', 'OUT', '泡棉检测结果', 1, 1),
    _point('mes_upload_done', 96, 'BOOL', 'OUT', 'MES 封箱上传完成', 1, 2),
    _point('mes_upload_success', 96, 'BOOL', 'OUT', 'MES 封箱上传结果', 1, 3),
    _point('rack_type_code', 98, 'INT', 'OUT', '料架种类 1', 2),
    _point('rack_type_code_2', 100, 'INT', 'OUT', '料架种类 2', 2),
    _point('layer_delta_z1_0', 102, 'REAL', 'OUT', '料架层高视觉补偿 Z_1[0]', 4, 0),
    _point('layer_delta_z1_1', 106, 'REAL', 'OUT', '料架层高视觉补偿 Z_1[1]', 4, 0),
    _point('layer_delta_z1_2', 110, 'REAL', 'OUT', '料架层高视觉补偿 Z_1[2]', 4, 0),
    _point('layer_delta_z1_3', 114, 'REAL', 'OUT', '料架层高视觉补偿 Z_1[3]', 4, 0),
    _point('layer_delta_z1_4', 118, 'REAL', 'OUT', '料架层高视觉补偿 Z_1[4]', 4, 0),
    _point('layer_delta_z2_0', 122, 'REAL', 'OUT', '料架层高视觉补偿 Z_2[0]', 4, 0),
    _point('layer_delta_z2_1', 126, 'REAL', 'OUT', '料架层高视觉补偿 Z_2[1]', 4, 0),
    _point('layer_delta_z2_2', 130, 'REAL', 'OUT', '料架层高视觉补偿 Z_2[2]', 4, 0),
    _point('layer_delta_z2_3', 134, 'REAL', 'OUT', '料架层高视觉补偿 Z_2[3]', 4, 0),
    _point('layer_delta_z2_4', 138, 'REAL', 'OUT', '料架层高视觉补偿 Z_2[4]', 4, 0),
)

DEFAULT_POINTS_BY_NAME: dict[str, DB100Point] = {
    point.name: point for point in DEFAULT_DB100_POINTS
}

# Fixed DB2 auto-mode contract constants.
DB100_POINTS: tuple[DB100Point, ...] = DEFAULT_DB100_POINTS
DB_SIZE = max(point.offset + point.size for point in DEFAULT_DB100_POINTS)
ACTIVE_OUTPUT_NAMES = frozenset(point.name for point in DEFAULT_DB100_POINTS if point.direction == 'OUT')
POINTS_BY_NAME: dict[str, DB100Point] = dict(DEFAULT_POINTS_BY_NAME)

DEFAULT_OUTER_PROFILE = DBMappingProfile(
    db_number=DEFAULT_DB_NUMBER,
    points=DEFAULT_DB100_POINTS,
    points_by_name=dict(DEFAULT_POINTS_BY_NAME),
    db_size=DB_SIZE,
)


_mapping_lock = threading.RLock()
_cached_store_key: tuple[str, int | None, int | None] | None = None
_cached_active_slot: str = PRIMARY_SLOT
_cached_profiles: dict[str, DBMappingProfile] = {
    PRIMARY_SLOT: DEFAULT_OUTER_PROFILE,
    COPY_SLOT: DEFAULT_OUTER_PROFILE,
}
_OFFSET_PATTERN = re.compile(r'^\s*(\d+)(?:\.(\d+))?\s*$')


def normalize_mapping_slot(slot: Any) -> str:
    text = str(slot or '').strip().lower()
    if text not in VALID_SLOTS:
        raise ValueError(f'未知的 PLC 点位方案：{slot!r}（仅支持 DB2点位 / DB2点位副本）')
    return text


def _profile_is_default(profile: DBMappingProfile) -> bool:
    return profile.db_number == DEFAULT_OUTER_PROFILE.db_number and profile.points == DEFAULT_OUTER_PROFILE.points


def _profile_to_dict(profile: DBMappingProfile) -> dict[str, Any]:
    return {
        'db_number': profile.db_number,
        'points': {
            pt.name: {'offset': pt.offset, 'bit': pt.bit}
            for pt in profile.points
        },
    }


def _default_store() -> tuple[str, dict[str, DBMappingProfile]]:
    return PRIMARY_SLOT, {
        PRIMARY_SLOT: DEFAULT_OUTER_PROFILE,
        COPY_SLOT: DEFAULT_OUTER_PROFILE,
    }


def _load_store() -> tuple[str, dict[str, DBMappingProfile]]:
    """Load and cache both named profiles and active_slot from DATA_DIR/plc_db_mapping.json."""
    global _cached_store_key, _cached_active_slot, _cached_profiles
    path = _mapping_path()
    with _mapping_lock:
        if path is None:
            if _cached_store_key != ('', None, None):
                _cached_store_key = ('', None, None)
                _cached_active_slot, _cached_profiles = _default_store()
                _sync_module_globals(_cached_profiles[_cached_active_slot])
            return _cached_active_slot, dict(_cached_profiles)
        try:
            stat = path.stat()
            cache_key = (str(path), stat.st_mtime_ns, stat.st_size)
        except FileNotFoundError:
            cache_key = (str(path), None, None)
            if _cached_store_key != cache_key:
                _cached_store_key = cache_key
                _cached_active_slot, _cached_profiles = _default_store()
                _sync_module_globals(_cached_profiles[_cached_active_slot])
            return _cached_active_slot, dict(_cached_profiles)

        if _cached_store_key == cache_key:
            return _cached_active_slot, dict(_cached_profiles)

        active_slot, profiles = _default_store()
        try:
            raw = json.loads(path.read_text(encoding='utf-8'))
            if isinstance(raw, dict):
                if isinstance(raw.get('profiles'), dict):
                    raw_slot = str(raw.get('active_slot') or PRIMARY_SLOT).strip().lower()
                    if raw_slot in VALID_SLOTS:
                        active_slot = raw_slot
                    for key in VALID_SLOTS:
                        entry = raw['profiles'].get(key)
                        if isinstance(entry, dict):
                            profiles[key] = validate_db_mapping(
                                entry.get('db_number', DEFAULT_DB_NUMBER),
                                entry.get('points') or {},
                            )
                else:
                    # Legacy single-profile JSON compatibility.
                    profiles[PRIMARY_SLOT] = validate_db_mapping(
                        raw.get('db_number', DEFAULT_DB_NUMBER),
                        raw.get('points') or {},
                    )
        except Exception:
            active_slot, profiles = _default_store()

        _cached_store_key = cache_key
        _cached_active_slot = active_slot
        _cached_profiles = profiles
        _sync_module_globals(profiles[active_slot])
        return active_slot, dict(profiles)


def _write_store(active_slot: str, profiles: dict[str, DBMappingProfile]) -> None:
    global _cached_store_key, _cached_active_slot, _cached_profiles
    path = _mapping_path()
    if path is None:
        raise RuntimeError('未配置数据目录 DATA_DIR，无法保存 PLC 点位配置')
    payload = {
        'active_slot': active_slot,
        'profiles': {
            key: _profile_to_dict(profiles[key])
            for key in VALID_SLOTS
        },
    }
    with _mapping_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_name = None
        try:
            with tempfile.NamedTemporaryFile(
                mode='w', encoding='utf-8', dir=path.parent,
                prefix='plc_db_mapping-', suffix='.tmp', delete=False,
            ) as stream:
                temp_name = stream.name
                json.dump(payload, stream, ensure_ascii=False, indent=2)
            os.replace(temp_name, path)
        finally:
            if temp_name and Path(temp_name).exists():
                Path(temp_name).unlink()
        stat = path.stat()
        _cached_store_key = (str(path), stat.st_mtime_ns, stat.st_size)
        _cached_active_slot = active_slot
        _cached_profiles = dict(profiles)
        _sync_module_globals(profiles[active_slot])


def _mapping_path() -> Path | None:
    try:
        from django.conf import settings
        if not settings.configured:
            return None
        data_dir = getattr(settings, 'DATA_DIR', None)
        if not data_dir:
            return None
        return Path(data_dir) / MAPPING_FILENAME
    except Exception:
        return None


def _sync_module_globals(profile: DBMappingProfile) -> None:
    global DB_NUMBER, DB100_POINTS, DB_SIZE
    DB_NUMBER = profile.db_number
    DB100_POINTS = profile.points
    DB_SIZE = profile.db_size
    POINTS_BY_NAME.clear()
    POINTS_BY_NAME.update(profile.points_by_name)


def parse_offset_spec(data_type: str, raw_value: Any, *, raw_bit: Any = None, label: str = '') -> tuple[int, int]:
    """Parse offset/bit from dict, int, or TIA-style string like '210.3' / '142.0'."""
    name_prefix = f'{label}：' if label else ''
    if isinstance(raw_value, dict):
        if 'offset_text' in raw_value and raw_value['offset_text'] not in (None, ''):
            return parse_offset_spec(data_type, raw_value['offset_text'], label=label)
        return parse_offset_spec(data_type, raw_value.get('offset'), raw_bit=raw_value.get('bit', 0), label=label)

    if isinstance(raw_value, bool) or raw_value is None or raw_value == '':
        raise ValueError(f'{name_prefix}请输入有效的字节偏移地址')

    offset: int
    bit: int
    if isinstance(raw_value, int):
        offset = raw_value
        if raw_bit is None or raw_bit == '':
            bit = 0
        elif isinstance(raw_bit, bool):
            raise ValueError(f'{name_prefix}位偏移无效')
        else:
            try:
                bit = int(raw_bit)
            except (TypeError, ValueError) as exc:
                raise ValueError(f'{name_prefix}位偏移必须为整数') from exc
    else:
        text = str(raw_value).strip()
        match = _OFFSET_PATTERN.match(text)
        if not match:
            hint = '例如 210.3' if data_type == 'BOOL' else '例如 142 或 142.0'
            raise ValueError(f'{name_prefix}偏移格式无效（{text}），请填写如 {hint}')
        offset = int(match.group(1))
        if match.group(2) is not None:
            bit = int(match.group(2))
        elif raw_bit is not None and raw_bit != '':
            if isinstance(raw_bit, bool):
                raise ValueError(f'{name_prefix}位偏移无效')
            try:
                bit = int(raw_bit)
            except (TypeError, ValueError) as exc:
                raise ValueError(f'{name_prefix}位偏移必须为整数') from exc
        else:
            bit = 0

    if not 0 <= offset <= MAX_BYTE_OFFSET:
        raise ValueError(f'{name_prefix}字节偏移必须在 0 到 {MAX_BYTE_OFFSET} 之间（当前 {offset}）')
    if data_type == 'BOOL':
        if not 0 <= bit <= 7:
            raise ValueError(f'{name_prefix}BOOL 位偏移必须在 0 到 7 之间（当前 {offset}.{bit}）')
    else:
        if bit != 0:
            raise ValueError(f'{name_prefix}{data_type} 类型的位偏移必须为 0（当前 {offset}.{bit}）')
    return offset, bit


def validate_db_mapping(db_number: Any, point_overrides: dict[str, Any] | None = None) -> DBMappingProfile:
    """Build and strictly validate a DBMappingProfile before saving or applying."""
    if isinstance(db_number, bool) or db_number is None or str(db_number).strip() == '':
        raise ValueError('请输入有效的 DB 块编号（1～65535）')
    try:
        parsed_db = int(str(db_number).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError('DB 块编号必须为整数（1～65535）') from exc
    if not 1 <= parsed_db <= MAX_DB_NUMBER:
        raise ValueError(f'DB 块编号必须在 1 到 {MAX_DB_NUMBER} 之间')

    overrides = point_overrides or {}
    if not isinstance(overrides, dict):
        raise ValueError('点位配置格式无效')
    unknown = [name for name in overrides if name not in DEFAULT_POINTS_BY_NAME]
    if unknown:
        raise ValueError(f'包含未知 PLC 点位：{", ".join(unknown)}')

    points: list[DB100Point] = []
    for default_pt in DEFAULT_DB100_POINTS:
        if default_pt.name in overrides:
            offset, bit = parse_offset_spec(
                default_pt.data_type,
                overrides[default_pt.name],
                label=f'{default_pt.description}（{default_pt.name}）',
            )
            points.append(replace(default_pt, offset=offset, bit=bit))
        else:
            points.append(default_pt)

    # Reject any overlapping byte/bit ranges across all points.
    for idx, left in enumerate(points):
        for right in points[idx + 1:]:
            if left.data_type == right.data_type == 'BOOL' and left.bit != right.bit:
                continue
            if left.offset < right.offset + right.size and right.offset < left.offset + left.size:
                left_addr = format_db_address(left.data_type, left.offset, left.bit, db_number=parsed_db)
                right_addr = format_db_address(right.data_type, right.offset, right.bit, db_number=parsed_db)
                raise ValueError(
                    f'PLC 地址冲突：{left.description}（{left_addr}，占 {left.size} 字节）'
                    f'与 {right.description}（{right_addr}，占 {right.size} 字节）重叠，请调整偏移地址'
                )

    points_tuple = tuple(points)
    points_map = {pt.name: pt for pt in points_tuple}
    db_size = max(pt.offset + pt.size for pt in points_tuple)
    return DBMappingProfile(
        db_number=parsed_db,
        points=points_tuple,
        points_by_name=points_map,
        db_size=db_size,
    )


def get_active_slot() -> str:
    active_slot, _ = _load_store()
    return active_slot


def get_active_profile() -> DBMappingProfile:
    """Return the active DB mapping profile, hot-reloading DATA_DIR/plc_db_mapping.json."""
    active_slot, profiles = _load_store()
    return profiles[active_slot]


def get_slot_profile(slot: str) -> DBMappingProfile:
    normalized = normalize_mapping_slot(slot)
    _, profiles = _load_store()
    return profiles[normalized]


def save_db_mapping(
    db_number: Any,
    point_overrides: dict[str, Any] | None = None,
    *,
    slot: str | None = None,
    activate: bool = False,
) -> DBMappingProfile:
    """Validate, atomically persist to DATA_DIR/plc_db_mapping.json, and apply immediately."""
    profile = validate_db_mapping(db_number, point_overrides)
    with _mapping_lock:
        active_slot, profiles = _load_store()
        target_slot = normalize_mapping_slot(slot) if slot is not None else active_slot
        profiles[target_slot] = profile
        next_active = target_slot if activate else active_slot
        _write_store(next_active, profiles)
    return profile


def activate_db_slot(slot: str) -> DBMappingProfile:
    """Switch the project's active/startup PLC listening profile ('primary' or 'copy')."""
    target_slot = normalize_mapping_slot(slot)
    with _mapping_lock:
        _, profiles = _load_store()
        _write_store(target_slot, profiles)
        return profiles[target_slot]


def copy_primary_to_copy() -> DBMappingProfile:
    """Copy DB2点位 (primary) into DB2点位副本 (copy) and persist."""
    with _mapping_lock:
        active_slot, profiles = _load_store()
        profiles[COPY_SLOT] = profiles[PRIMARY_SLOT]
        _write_store(active_slot, profiles)
        return profiles[COPY_SLOT]


def reset_db_mapping(*, slot: str | None = None) -> DBMappingProfile:
    """Reset one slot or the entire persisted PLC DB override back to factory defaults."""
    global _cached_store_key, _cached_active_slot, _cached_profiles
    path = _mapping_path()
    with _mapping_lock:
        if slot is None:
            if path is not None and path.exists():
                path.unlink()
            _cached_store_key = (str(path) if path is not None else '', None, None)
            _cached_active_slot, _cached_profiles = _default_store()
            _sync_module_globals(DEFAULT_OUTER_PROFILE)
            return DEFAULT_OUTER_PROFILE
        target_slot = normalize_mapping_slot(slot)
        active_slot, profiles = _load_store()
        profiles[target_slot] = DEFAULT_OUTER_PROFILE
        if active_slot == PRIMARY_SLOT and all(_profile_is_default(profiles[k]) for k in VALID_SLOTS):
            if path is not None and path.exists():
                path.unlink()
            _cached_store_key = (str(path) if path is not None else '', None, None)
            _cached_active_slot = PRIMARY_SLOT
            _cached_profiles = dict(profiles)
            _sync_module_globals(DEFAULT_OUTER_PROFILE)
        else:
            _write_store(active_slot, profiles)
        return profiles[target_slot]


def is_custom_db_mapping() -> bool:
    active_slot, profiles = _load_store()
    return not _profile_is_default(profiles[active_slot])


def _serialize_single_profile(slot: str, profile: DBMappingProfile) -> dict[str, Any]:
    items = []
    for pt in profile.points:
        default_pt = DEFAULT_POINTS_BY_NAME[pt.name]
        items.append({
            'name': pt.name,
            'description': pt.description,
            'direction': pt.direction,
            'data_type': pt.data_type,
            'size': pt.size,
            'offset': pt.offset,
            'bit': pt.bit,
            'offset_text': format_offset_text(pt.data_type, pt.offset, pt.bit),
            'address': format_db_address(pt.data_type, pt.offset, pt.bit, db_number=profile.db_number),
            'default_offset': default_pt.offset,
            'default_bit': default_pt.bit,
            'default_offset_text': format_offset_text(default_pt.data_type, default_pt.offset, default_pt.bit),
            'default_address': format_db_address(
                default_pt.data_type, default_pt.offset, default_pt.bit, db_number=DEFAULT_DB_NUMBER
            ),
        })
    return {
        'slot': slot,
        'label': SLOT_LABELS[slot],
        'db_number': profile.db_number,
        'default_db_number': DEFAULT_DB_NUMBER,
        'db_size': profile.db_size,
        'is_custom': not _profile_is_default(profile),
        'points': items,
    }


def serialize_db_mapping(profile: DBMappingProfile | None = None) -> dict[str, Any]:
    active_slot, profiles = _load_store()
    active = profile or profiles[active_slot]
    serialized_profiles = {
        key: _serialize_single_profile(key, profiles[key])
        for key in VALID_SLOTS
    }
    active_serialized = (
        _serialize_single_profile(active_slot, active)
        if profile is not None else serialized_profiles[active_slot]
    )
    return {
        'active_slot': active_slot,
        'active_slot_label': SLOT_LABELS[active_slot],
        'slots': [
            {
                'key': key,
                'label': SLOT_LABELS[key],
                'db_number': profiles[key].db_number,
                'db_size': profiles[key].db_size,
            }
            for key in VALID_SLOTS
        ],
        'profiles': serialized_profiles,
        'db_number': active_serialized['db_number'],
        'default_db_number': DEFAULT_DB_NUMBER,
        'db_size': active_serialized['db_size'],
        'is_custom': active_serialized['is_custom'],
        'points': active_serialized['points'],
    }


def get_db_number() -> int:
    return get_active_profile().db_number


def get_db_size() -> int:
    return get_active_profile().db_size


def get_points() -> tuple[DB100Point, ...]:
    return get_active_profile().points


def get_points_by_name() -> dict[str, DB100Point]:
    return dict(get_active_profile().points_by_name)


def get_point(name: str) -> DB100Point:
    return get_active_profile().points_by_name[name]


def address_prefix(data_type: str, db_number: int | None = None) -> str:
    db = get_db_number() if db_number is None else int(db_number)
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
    # STRING header.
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


def normalize_rack_slot(rack_slot: Any = 1) -> int:
    if isinstance(rack_slot, bool) or str(rack_slot) not in ('1', '2'):
        raise ValueError(f'料架编号必须为 1 或 2，实际为 {rack_slot!r}')
    return int(rack_slot)


def rack_z_point_names(rack_slot: int = 1) -> tuple[str, ...]:
    slot = normalize_rack_slot(rack_slot)
    return tuple(f'layer_delta_z{slot}_{index}' for index in range(RACK_Z_SLOT_COUNT))


def position_z_values(payload: dict[str, Any], *, rack_slot: int = 1) -> dict[str, float]:
    """Validate and round Z_1[0..4] or Z_2[0..4] to Siemens REAL.

    Index 0 is always 0.0; indices 1..4 map to computed Z deviations for
    groups A..D and default to 0.0 whenever absent or not computed.
    """
    slot = normalize_rack_slot(rack_slot)
    names = rack_z_point_names(slot)
    raw_sequence = payload.get('z_compensations') if isinstance(payload, dict) else None
    key_candidates = {
        1: (names[1], f'z_{slot}_1', 'layer_delta_z', 'compensation_z', 'offset_z', 'z'),
        2: (names[2], f'z_{slot}_2', 'layer_delta_z2', 'compensation_z2', 'offset_z2', 'z2'),
        3: (names[3], f'z_{slot}_3', 'layer_delta_z3', 'compensation_z3', 'offset_z3', 'z3'),
        4: (names[4], f'z_{slot}_4', 'layer_delta_z4', 'compensation_z4', 'offset_z4', 'z4'),
    }
    points_map = get_active_profile().points_by_name
    values: dict[str, float] = {}
    for index, name in enumerate(names):
        point = points_map[name]
        if index == 0:
            raw_val: Any = 0.0
        elif raw_sequence is not None:
            raw_val = raw_sequence[index] if index < len(raw_sequence) and raw_sequence[index] is not None else 0.0
        else:
            raw_val = 0.0
            if isinstance(payload, dict):
                for key in key_candidates[index]:
                    if key in payload:
                        raw_val = 0.0 if payload[key] is None else payload[key]
                        break
        if isinstance(raw_val, bool):
            raise ValueError(f'{name} 不能写入布尔值')
        rounded = decode_value(point, encode_value(point, raw_val))
        values[name] = 0.0 if rounded == 0.0 else rounded
    return values


def position_values(payload: dict[str, Any], *, rack_slot: int = 1) -> dict[str, float]:
    """Validate all five rack Z offsets before writing any, rounding to Siemens REAL."""
    return position_z_values(payload, rack_slot=rack_slot)
