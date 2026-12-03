"""Two camera point displacements in robot base coordinates. No PLC I/O."""
import numpy as np

from .coordinate_transform import CoordinateTransformService
from .models_hand_eye import HandEyeCalibration


def validate_capture_pose_slot(value):
    if isinstance(value, bool) or str(value) not in ('1', '2'):
        raise ValueError('机器人拍照位姿只能选择料框1或料框2')
    return int(value)


def workspace_context(recipe=None):
    from .views_hand_eye import _validate_homogeneous_matrix
    calibration = HandEyeCalibration.objects.filter(is_active=True).first()
    if calibration is None:
        raise ValueError('请在手眼标定页面激活标定配置')
    slot = validate_capture_pose_slot(getattr(recipe, 'capture_pose_slot', 1))
    params = calibration.calibration_params or {}
    pose = params.get(f'T_base_flange_{slot}')
    if slot == 1 and not pose:
        pose = params.get('T_base_flange')
    if not pose:
        raise ValueError(f'请在手眼标定页面保存料框{slot}拍照机器人姿态')
    matrices = {}
    for key, value in [('T_flange_camera', calibration.T_flange_camera), ('T_base_flange', pose)]:
        matrix = CoordinateTransformService.parse_matrix_from_json(value)
        _validate_homogeneous_matrix(matrix, key)
        matrices[key] = matrix.tolist()
    return {**matrices, 'calibration_id': calibration.pk, 'calibration_name': calibration.name,
            'capture_pose_slot': slot, 'pose_source': 'hand_eye_workspace_saved_pose'}


def robot_point_difference(current, reference, context):
    from .views_hand_eye import _validate_homogeneous_matrix
    # Saved coordinates remain usable for comparison after ROI/edge edits,
    # including legacy templates carrying an invalidated_reason marker.
    def transform(ctx):
        matrices = []
        for key in ('T_base_flange', 'T_flange_camera'):
            matrix = np.asarray(ctx[key], float)
            _validate_homogeneous_matrix(matrix, key)
            matrices.append(matrix)
        return matrices[0] @ matrices[1]

    if (reference or {}).get('version') == 'rivet_relative_v1':
        raise ValueError('旧参考点模板不能用于横杆坐标补偿，请重新示教')
    names = tuple(p['name'] for p in ((reference or {}).get('measurement') or {}).get('points', []))
    if names not in (('P1',), ('P1', 'P2'), ('P1', 'P2', 'P3')):
        raise ValueError('标准模板横杆点必须为 P1、P1/P2 或 P1/P2/P3')

    partial = (reference or {}).get('config', {}).get('rack_layers') == 4
    from .rack_rivet import valid_point
    standard_valid = {p['name'] for p in reference['measurement']['points'] if valid_point(p)}
    active = [p['name'] for p in (current or {}).get('points', [])
              if valid_point(p) and p['name'] in standard_valid]
    if partial and len(active) < 2:
        raise ValueError('四层料架至少需要两个模板与当前帧均有效的同编号铆钉')
    selected = tuple(n for n in names if n in active) if partial else names

    def points(measurement):
        if not measurement or not measurement.get('success') or measurement.get('coordinateSystem') != 'camera' or measurement.get('unit') != 'mm':
            raise ValueError('需要有效的相机坐标模板和当前测量结果')
        by_name = {p['name']: p for p in measurement['points']}
        result = np.asarray([by_name[name]['xyz'] for name in selected], float)
        if len(measurement['points']) != len(names) or set(by_name) != set(names) or result.shape != (len(selected), 3) or not np.isfinite(result).all() or not all(by_name[n].get('success') for n in selected):
            raise ValueError('参考点坐标无效或与模板不一致')
        return result

    standard = (reference or {}).get('measurement')
    previous = (standard or {}).get('robot_transform_context')
    # Existing camera templates have no robot pose: show the explicit same-pose assumption.
    if previous and 'capture_pose_slot' in previous and previous['capture_pose_slot'] != context.get('capture_pose_slot', 1):
        raise ValueError('标准模板的拍照料框与当前配方不一致，请在对应料框重新示教标准模板')
    reference_context = previous or context
    if previous and not np.allclose(previous['T_flange_camera'], context['T_flange_camera'], atol=1e-8):
        raise ValueError('手眼矩阵与模板保存时不同，请重新示教标准模板')
    tc, ts = transform(context), transform(reference_context)
    cur = points(current) @ tc[:3, :3].T + tc[:3, 3]
    std = points(standard) @ ts[:3, :3].T + ts[:3, 3]
    def aligned(values):
        by_name = dict(zip(selected, values.tolist()))
        return [by_name.get(name) for name in names]
    return {'success': True, 'coordinateSystem': 'robot_base', 'unit': 'mm',
            'standard': aligned(std), 'current': aligned(cur), 'offsets': aligned(cur-std),
            'context': context, 'reference_context': reference_context,
            'same_pose_assumed': previous is None, 'plc_publish_allowed': False}


def evaluate_robot_points(current, reference, recipe=None):
    try:
        context = workspace_context(recipe)
        if current.get('success'):
            current['robot_transform_context'] = context
        return robot_point_difference(current, reference, context)
    except (ValueError, KeyError, TypeError) as exc:
        return {'success': False, 'errorMessage': str(exc), 'plc_publish_allowed': False}
