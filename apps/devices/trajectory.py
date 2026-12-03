import math
from .models import RobotTrajectory

RACK_TYPES = ('2LayerRack', '3LayerRack', '5LayerRack', '4LayerRack')

def rows():
    saved = {r.rack_type: r.values for r in RobotTrajectory.objects.all()}
    return [{'code': code, 'slots': [{'slot': slot, 'cells': [
        {'name': f'{code}_{slot}_{i}', 'index': i,
         'value': saved.get(code, {}).get(str(slot), [0]*5)[i]}
        for i in range(5)]} for slot in (1, 2)]} for code in RACK_TYPES]

def save_values(post):
    from django.db import transaction
    parsed = {}
    for code in RACK_TYPES:
        parsed[code] = {}
        for slot in (1, 2):
            values = [float(post[f'{code}_{slot}_{i}']) for i in range(5)]
            if any(not math.isfinite(v) or abs(v) > 3.402823466e38 for v in values):
                raise ValueError('基准值必须是有效的 PLC REAL 数值')
            if any(not v.is_integer() for v in values):
                raise ValueError('机器人轨迹基准值必须是整数，不能包含小数')
            parsed[code][str(slot)] = [int(v) for v in values]
    with transaction.atomic():
        for code, values in parsed.items():
            RobotTrajectory.objects.update_or_create(rack_type=code, defaults={'values': values})

def compose(payload, rack_slot=1):
    from .plc_db100 import position_z_values, get_points_by_name, encode_value, decode_value
    code = payload.get('trajectory_rack_type')
    if code not in RACK_TYPES:
        raise ValueError('3D 结果缺少有效料架类型，无法选择机器人轨迹配置')
    row = RobotTrajectory.objects.filter(rack_type=code).first()
    bases = row.values[str(rack_slot)] if row else [0]*5
    if any(not math.isfinite(float(v)) or float(v) != int(v) for v in bases):
        raise ValueError('机器人轨迹基准值包含小数或无效值，请重新保存整数配置')
    # Truncate original robot deviations before Siemens REAL conversion.
    raw = dict(payload)
    if raw.get('z_compensations') is not None:
        raw['z_compensations'] = [int(v) if v is not None else 0 for v in raw['z_compensations']]
    else:
        for key in ('z', 'z2', 'z3', 'z4', 'compensation_z', 'compensation_z2', 'compensation_z3', 'compensation_z4', 'offset_z', 'offset_z2', 'offset_z3', 'offset_z4'):
            if raw.get(key) is not None:
                raw[key] = int(raw[key])
    deviations = position_z_values(raw, rack_slot=rack_slot)
    points = get_points_by_name()
    result = {}
    for i, (name, value) in enumerate(deviations.items()):
        total = int(bases[i]) + int(value)
        encoded = decode_value(points[name], encode_value(points[name], total))
        if encoded != total:
            raise ValueError(f'{name} 整数和超出 PLC REAL 可精确表示范围')
        result[name] = encoded
    return result


def with_recipe_type(payload, rack_slot):
    if payload.get('trajectory_rack_type'):
        return payload
    from apps.vision.plc_defaults import get_default_recipe
    recipe = get_default_recipe('rack', rack_slot=rack_slot)
    config = (recipe.roi_config or {}).get('cloud_center_config') or {}
    layers = config.get('rack_layers', recipe.layer_count)
    return dict(payload, trajectory_rack_type=f'{layers}LayerRack')
