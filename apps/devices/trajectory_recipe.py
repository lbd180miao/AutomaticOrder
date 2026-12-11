"""料架高度配方：沿用桌面 rack_gui 的相邻层差值算法。"""
import json
import math
import struct
import logging
from dataclasses import replace
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_http_methods
from .models import RobotTrajectory

def calculation_algorithm(data):
    value = data.get('calculation_algorithm', 'formula')
    if value not in ('formula', 'adjacent'):
        raise ValueError('请选择算法1公式计算或算法2叠加计算。')
    return value

def calculate_heights(x, y, *, adjusted_top=False):
    """数组均按从底部到顶部排列。n 层需要 n+1 个高度，返回 n 个偏差。"""
    if len(x) != len(y) or len(x) < 3:
        raise ValueError('两组高度必须等长；至少 2 层、3 根横杆。')
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in x+y):
        raise ValueError('高度必须是有限数字。')
    if any(b <= a for values in (x, y[:-1] if adjusted_top else y) for a, b in zip(values, values[1:])):
        raise ValueError('两列高度均须按表格从上到下严格递减；请检查横杆对应关系。')
    difference = [a-b for a,b in zip(x,y)]
    offsets = [b-a for a,b in zip(difference,difference[1:])]
    if any(not math.isfinite(v) for v in difference+offsets):
        raise ValueError('计算数值超出范围。')
    return {'layer_count': len(x)-1, 'calculated_heights': x, 'theoretical_heights': y,
            'rod_difference': difference, 'robot_deviation': offsets,
            'order': '从下到上', 'formula': '(X[i]-Y[i])-(X[i-1]-Y[i-1])'}


def normalize(data):
    rows = data.get('rows_bottom_up')
    if not isinstance(rows, list) or not 3 <= len(rows) <= 101:
        raise ValueError('层数须为 2～100 的整数。')
    if any(not isinstance(row, list) or len(row) != 3 for row in rows):
        raise ValueError('每根横杆须包含三列输入。')
    if any(not isinstance(v, (str, int, float)) or isinstance(v, bool) or len(str(v)) > 100 for row in rows for v in row):
        raise ValueError('输入格式无效。')
    shifts = data.get('photo_shifts')
    if shifts is None:
        shifts = {str(slot): data.get('photo_shift', '') for slot in (1, 2)}
    if not isinstance(shifts, dict):
        raise ValueError('料架换算差值格式无效。')
    normalized_shifts = {}
    for slot in ('1', '2'):
        value = shifts.get(slot, '')
        if isinstance(value, bool) or not isinstance(value, (str, int, float)) or len(str(value)) > 100:
            raise ValueError(f'料架{slot}换算差值格式无效。')
        normalized_shifts[slot] = str(value).strip()
    rows = [[str(v).strip() for v in row] for row in rows]
    for row in (rows[0], rows[-1]):
        row[2] = ''
    result = {'rows_bottom_up': rows, 'photo_shifts': normalized_shifts,
              'calculation_algorithm': calculation_algorithm(data)}
    if 'plc_db' in data or 'rack_slot' in data:
        db, slot = plc_target(data)
        result.update(plc_db=db, rack_slot=slot)
    return result


def compute(data, force_photo=False):
    algorithm = calculation_algorithm(data)
    def number(value, label):
        try:
            if not value.strip():
                raise ValueError
            result = float(value)
            if not math.isfinite(result):
                raise ValueError
            return result
        except (ValueError, OverflowError):
            raise ValueError(f'请填写有限数字：{label}。') from None
    rows = data['rows_bottom_up']
    y = [number(row[1], f'{i} 号杆标准位置') for i, row in enumerate(rows)]
    photo = force_photo or any(row[2] for row in rows[1:-1])
    if photo:
        slot = plc_target(data)[1]
        shifts = data.get('photo_shifts')
        shift = number(shifts.get(str(slot), '') if shifts is not None else data.get('photo_shift', ''),
                       f'料架{slot}换算差值')
        x = [number(rows[0][0], '底部实际高度')] + [number(row[2], f'{i} 号杆拍照实际坐标') + shift for i, row in enumerate(rows[1:-1], 1)] + [number(rows[-1][0], '顶部实际高度')]
    else:
        x = [number(row[0], f'{i} 号杆直尺高度') for i, row in enumerate(rows)]
    # The final standard rod is adjustable; only lower standard gaps define pitch.
    result = calculate_heights(x, y, adjusted_top=True)
    layers = result['layer_count']
    pitch = y[1] - y[0]
    if any(not math.isclose(b-a, pitch, rel_tol=0, abs_tol=1e-6)
           for a, b in zip(y[:-2], y[1:-1])):
        raise ValueError('除顶部外，标准位置必须等间距；请检查底部及中间杆标准位置。')
    reference_top = y[0] + layers * pitch
    correction = y[-1] - reference_top
    if not math.isfinite(reference_top) or not math.isfinite(correction):
        raise ValueError('顶部修正数值超出范围。')
    result['base_robot_deviation'] = list(result['robot_deviation'])
    result['recipe_correction'] = [0.0] * layers
    # P1 is the highest measured intermediate rod (bottom-up index layers - 1).
    if algorithm == 'formula':
        result['robot_deviation'][-1] = y[-2] - x[-2]
    result['calculation_algorithm'] = algorithm
    result['top_rule'] = 'p1_standard_minus_ruler' if algorithm == 'formula' else 'adjacent_rod_difference'
    result['top_source_rod'] = layers - 1
    if not math.isfinite(result['robot_deviation'][-1]):
        raise ValueError('顶部偏差超出范围。')
    result['standard_pitch'] = pitch
    result['reference_top'] = reference_top
    result['correction_formula'] = ('铆钉1所在杆标准位置 - 该杆直尺高度' if algorithm == 'formula'
                                    else '（顶部实际高度 - 顶部标准高度）-（P1实际高度 - P1标准高度）')
    return result


def rivet_photo_values(snapshot, layers, slot):
    """Return P1..Pn in project numbering (table middle rods top to bottom)."""
    config = snapshot.get('recipe_config') or {}
    robot = snapshot.get('robot_result') or {}
    if config.get('rack_layers') != layers or config.get('rack_slot') != slot:
        raise ValueError('识别记录的层数或料架编号与当前配置不一致。')
    if (robot.get('coordinateSystem') != 'robot_base' or robot.get('unit') != 'mm'
            or not robot.get('success')):
        raise ValueError('识别记录没有有效的机器人基坐标（mm）。')
    points = robot.get('points') or []
    values = []
    for i in range(1, layers):
        matches = [p for p in points if p.get('name') == f'P{i}']
        if len(matches) != 1 or not matches[0].get('success'):
            raise ValueError(f'铆钉{i}（P{i}）识别无效或缺失，不能填入。')
        xyz = matches[0].get('xyz')
        if (not isinstance(xyz, list) or len(xyz) != 3 or
                any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in xyz)):
            raise ValueError(f'铆钉{i}（P{i}）机器人坐标无效。')
        values.append(xyz[2])
    return values


def plc_target(data):
    from .plc_db100 import get_active_profile, normalize_rack_slot
    raw = data.get('plc_db', get_active_profile().db_number)
    if isinstance(raw, bool) or not str(raw).isdigit() or not 1 <= int(raw) <= 65535:
        raise ValueError('DB 块编号须为 1～65535 的整数。')
    return int(raw), normalize_rack_slot(data.get('rack_slot', 1))


def layer_recipes(values):
    """Keep legacy settings under their original layer count only."""
    recipes = dict(values.get('recipes_by_layers') or {})
    if values.get('rows_bottom_up'):
        recipes.setdefault(str(len(values['rows_bottom_up']) - 1), normalize(values))
    return recipes


def automatic_rack_values(snapshot, slot=1):
    record = RobotTrajectory.objects.filter(rack_type='rack_height_calculator').first()
    if record is None:
        raise ValueError('请先在机器人轨迹配方页面保存标准高度与换算差值。')
    layers = (snapshot.get('recipe_config') or {}).get('rack_layers')
    recipe = layer_recipes(record.values).get(str(layers))
    if recipe is None:
        raise ValueError(f'请先保存 {layers} 层料架的标准高度与换算差值。')
    data = normalize(recipe)
    data['rack_slot'] = slot
    db, _ = plc_target(data)
    layers = len(data['rows_bottom_up']) - 1
    if layers > 5:
        raise ValueError('自动回写最多支持5层。')
    photo = rivet_photo_values(snapshot, layers, slot)
    for i, value in enumerate(photo, 1):
        data['rows_bottom_up'][layers-i][2] = str(value)
    result = compute(data, force_photo=True)
    return {**snapshot, 'is_success': True, 'detection_only': False,
            'trajectory_height_recipe': True, 'trajectory_db': db, 'trajectory_rack_slot': slot,
            # Every layer has a deviation, including the top P1-based result.
            'z_compensations': result['robot_deviation'] + [0.0]*(5-layers),
            'trajectory_calculation': result}


# Compatibility for existing callers and tests.
def automatic_rack1_values(snapshot):
    return automatic_rack_values(snapshot, 1)


def production_rack_values(snapshot, slot):
    config = snapshot.get('recipe_config') or {}
    if config.get('rack_slot') != slot:
        raise ValueError('计算结果与触发料架不一致')
    if snapshot.get('fallback_used'):
        raise ValueError('备用计算结果不可用于PLC回写')
    if snapshot.get('is_success'):
        try:
            return automatic_rack_values(snapshot, slot)
        except (ValueError, TypeError, OverflowError) as exc:
            snapshot = {**snapshot, 'is_success': False, 'error_code': 'RIVET_INVALID',
                        'error_message': f'识别值计算失败：{exc}'}
    raise ValueError(snapshot.get('error_message') or '3D 计算失败')


def plc_integer_values(values):
    """Drop fractional parts toward zero, retaining the PLC REAL wire format."""
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in values):
        raise ValueError('PLC 偏差必须是有限数字。')
    return [math.trunc(v) for v in values]


def plc_recipe_values(result):
    values = result['robot_deviation']
    return plc_integer_values(values)


def write_recipe(data, result, *, adapter=None, acknowledge=False, trace_id=None):
    from .services import get_plc_adapter
    from .plc_io import plc_io
    db, slot = plc_target(data)
    values = plc_recipe_values(result)
    if len(values) > 5:
        raise ValueError('PLC 每组仅有 5 项，最多允许写入 5 层，不能截断结果。')
    values = values + [0.0] * (5 - len(values))
    try:
        packed = struct.pack('>5f', *values)
    except (OverflowError, struct.error):
        raise ValueError('偏差超出 PLC REAL 范围。') from None
    if not all(math.isfinite(v) for v in struct.unpack('>5f', packed)):
        raise ValueError('偏差超出 PLC REAL 范围。')
    offset = 102 if slot == 1 else 122
    owns_adapter = adapter is None
    adapter = adapter or get_plc_adapter()
    try:
        # Retain the adapter's protection against configured input/heartbeat overlap.
        if db == adapter.db_number:
            for i in range(5):
                point = adapter.points_by_name[f'layer_delta_z{slot}_{i}']
                adapter._check_output_overlap(replace(point, offset=offset + 4*i))
        with plc_io(adapter.transport):
            adapter._ensure_connected()
            adapter.transport.write(db, offset, packed)
            actual = adapter.transport.read(db, offset, 20)
            if actual != packed:
                observed = list(struct.unpack('>5f', actual)) if len(actual) == 20 else f'回读长度{len(actual)}字节'
                raise RuntimeError(f'PLC 写入后回读不一致：计划值{list(struct.unpack(">5f", packed))}；实际值{observed}。请检查 PLC 程序是否覆盖了该区域。')
            if acknowledge:
                from .listener_logs import event
                from .plc_db100 import format_db_address
                for name in ('position_success', 'position_done'):
                    point = adapter.points_by_name[name]
                    address = format_db_address(point.data_type, point.offset, point.bit, db_number=adapter.db_number)
                    try:
                        adapter.write_point(name, True)
                        if not adapter.read_point(name):
                            raise RuntimeError(f'{address} 信号回读不一致')
                    except Exception as exc:
                        event('plc', 'NG手动重写完成信号反馈失败', f'写入{name}=True', str(exc),
                              level='ERROR', event_code='plc.write_failed', trace_id=trace_id,
                              point=name, value=True, address=address, rack_slot=slot)
                        raise
                    event('plc', 'NG手动重写Z值回读通过', f'写入{name}=True', '信号回读一致',
                          event_code='plc.output_written', trace_id=trace_id,
                          point=name, value=True, address=address, rack_slot=slot)
        return {'db': db, 'rack_slot': slot, 'offsets': [offset+4*i for i in range(5)],
                'values': list(struct.unpack('>5f', actual)), 'verified': True,
                'acknowledged': acknowledge}
    finally:
        try:
            if owns_adapter:
                adapter.disconnect()
        except Exception:
            logging.getLogger(__name__).exception('轨迹配方写入后关闭 PLC 连接失败')


@require_http_methods(['GET', 'POST'])
def page(request):
    key = 'rack_height_calculator'
    if request.method == 'GET':
        record = RobotTrajectory.objects.filter(rack_type=key).first()
        initial = normalize(record.values) if record else {'photo_shifts': {'1': '', '2': ''}, 'rows_bottom_up': [['', '', ''] for _ in range(5)]}
        return render(request, 'devices/trajectory_recipe.html', {'initial': initial, 'recipes_by_layers': layer_recipes(record.values) if record else {}, 'plc_db': plc_target(initial)[0]})
    from .listener_logs import event
    from uuid import uuid4
    trace_id = uuid4().hex
    audit = {}
    manual = False
    try:
        payload = json.loads(request.body)
        if not isinstance(payload, dict):
            raise ValueError('输入格式无效。')
        action = payload.get('action')
        manual = action in ('write', 'rewrite_ng')
        if manual:
            audit = {'rack_slot': payload.get('rack_slot'),
                     'rows_bottom_up': payload.get('rows_bottom_up'),
                     'operator_id': getattr(getattr(request, 'user', None), 'pk', None)}
            event('plc', '操作员提交NG手动重写', '校验直尺高度并计算偏差', '请求已接收',
                  event_code='plc.ng_rewrite.requested', trace_id=trace_id, **audit)
        data = normalize(payload)
        if action == 'import_rivets':
            from apps.vision.models import RackLocationResult
            try:
                record = RackLocationResult.objects.get(pk=int(payload.get('result_id', '')))
            except (RackLocationResult.DoesNotExist, ValueError, TypeError):
                raise ValueError('请输入有效的料架识别记录 ID。') from None
            values = rivet_photo_values(record.result_data, len(data['rows_bottom_up'])-1, plc_target(data)[1])
            return JsonResponse({'photo_values': values, 'result_id': record.pk})
        if action == 'save':
            with transaction.atomic():
                record, _ = RobotTrajectory.objects.select_for_update().get_or_create(
                    rack_type=key, defaults={'values': {}})
                recipes = layer_recipes(record.values)
                recipes[str(len(data['rows_bottom_up']) - 1)] = data
                record.values = {**data, 'recipes_by_layers': recipes}
                record.save(update_fields=['values'])
            return JsonResponse({'saved': True})
        if action == 'rewrite_ng':
            if len(data['rows_bottom_up']) > 6:
                raise ValueError('手动重写最多支持5层。')
            for row in data['rows_bottom_up']:
                row[2] = ''
        if action not in ('calculate', 'photo', 'write', 'rewrite_ng'):
            raise ValueError('未知操作。')
        result = compute(data, action == 'photo')
        if action in ('write', 'rewrite_ng'):
            db, slot = plc_target(data)
            offset = 102 if slot == 1 else 122
            sequence = plc_recipe_values(result)
            sequence += [0] * (5-len(sequence))
            audit.update(rack_slot=slot, db=db, address_range=f'DB{db}.DBD{offset}～{offset+16}',
                         calculation=result, z_values={f'layer_delta_z{slot}_{i}': v for i,v in enumerate(sequence)})
            event('plc', 'NG手动重写输入校验通过', f'计算料架{slot}偏差并准备写入PLC',
                  f'直尺高度：{result["calculated_heights"]}；计算偏差：{result["robot_deviation"]}',
                  event_code='plc.ng_rewrite.calculated', trace_id=trace_id, **audit)
            try:
                written = write_recipe(data, result, acknowledge=action == 'rewrite_ng', trace_id=trace_id)
            except Exception as exc:
                event('plc', 'NG手动重写PLC失败', f'重写料架{slot}', str(exc), level='ERROR',
                      event_code='plc.batch_write_failed', trace_id=trace_id, **audit)
                return JsonResponse({'error': f'PLC 写入未确认成功：{exc}。请检查连接与回读值后再操作。'}, status=502)
            audit['z_values'] = {f'layer_delta_z{slot}_{i}': v for i, v in enumerate(written['values'])}
            event('plc', '操作员执行NG手动重写', f'重写料架{slot}',
                  f'NG手动重写料架{slot}成功，5个Z值写入并回读一致' + ('，定位成功/完成信号已写入并回读确认' if written.get('acknowledged') else ''),
                  event_code='plc.write_verified', trace_id=trace_id, readback=written, **audit)
            return JsonResponse({'result': result, 'written': written})
        return JsonResponse({'result': result})
    except (ValueError, TypeError, OverflowError) as exc:
        if manual:
            event('plc', 'NG手动重写校验失败', '拒绝本次手动重写', str(exc), level='ERROR',
                  event_code='plc.ng_rewrite.rejected', trace_id=trace_id, **audit)
        return JsonResponse({'error': str(exc)}, status=400)
