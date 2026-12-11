"""Two camera point displacements in robot base coordinates. No PLC I/O."""
import numpy as np

from .coordinate_transform import CoordinateTransformService
from .models_hand_eye import HandEyeCalibration


def validate_capture_pose_slot(value):
    if isinstance(value, bool) or str(value) not in ('1', '2'):
        raise ValueError('机器人拍照位姿只能选择料框1或料框2')
    return int(value)


def workspace_context(recipe=None, *, rack_slot=None):
    from .views_hand_eye import _validate_homogeneous_matrix
    calibration = HandEyeCalibration.objects.filter(is_active=True).first()
    if calibration is None:
        raise ValueError('请在手眼标定页面激活标定配置')
    if rack_slot is None:
        from .rack_rivet_rows import recipe_config
        rack_slot = recipe_config(recipe)['rack_slot'] if recipe is not None else 1
    slot = validate_capture_pose_slot(rack_slot)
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
    if names not in (('P1',), ('P1', 'P2'), ('P1', 'P2', 'P3'), ('P1', 'P2', 'P3', 'P4')):
        raise ValueError('标准模板横杆点必须为 P1、P1/P2、P1/P2/P3 或 P1/P2/P3/P4')

    rack_layers = (reference or {}).get('config', {}).get('rack_layers')
    partial = rack_layers in (4, 5)
    from .rack_rivet import resolve_point_xyz
    ref_measurement = reference['measurement']
    standard_valid = {p['name'] for p in ref_measurement['points']
                      if resolve_point_xyz(p, ref_measurement) is not None}
    active = [p['name'] for p in (current or {}).get('points', [])
              if resolve_point_xyz(p, current) is not None and p['name'] in standard_valid]
    if partial and len(active) < 2:
        layer_label = '五层' if rack_layers == 5 else '四层'
        raise ValueError(f'{layer_label}料架至少需要两个模板与当前帧均有效的同编号铆钉')
    selected = tuple(n for n in names if n in active) if partial else names

    def points(measurement):
        if not measurement or not measurement.get('success') or measurement.get('coordinateSystem') != 'camera' or measurement.get('unit') != 'mm':
            raise ValueError('需要有效的相机坐标模板和当前测量结果')
        by_name = {p['name']: p for p in measurement['points']}
        if len(measurement['points']) != len(names) or set(by_name) != set(names):
            raise ValueError('参考点坐标无效或与模板不一致')
        resolved = [resolve_point_xyz(by_name[name], measurement) for name in selected]
        if any(item is None for item in resolved):
            raise ValueError('参考点坐标无效或与模板不一致')
        result = np.asarray(resolved, float)
        if result.shape != (len(selected), 3) or not np.isfinite(result).all():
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


def _partial_robot_point_difference(current, reference, context, error_message=''):
    """Compute per-point robot-base offsets on partial/NG frames for diagnostics.

    Always sets success=False and plc_publish_allowed=False so partial or
    fallback measurements can never be written to PLC as valid compensation.
    """
    from .views_hand_eye import _validate_homogeneous_matrix
    from .rack_rivet import resolve_point_xyz

    def _transform(ctx):
        t_bf = np.asarray(ctx['T_base_flange'], float)
        t_fc = np.asarray(ctx['T_flange_camera'], float)
        _validate_homogeneous_matrix(t_bf, 'T_base_flange')
        _validate_homogeneous_matrix(t_fc, 'T_flange_camera')
        return t_bf @ t_fc

    standard = (reference or {}).get('measurement') or {}
    std_points = standard.get('points') or []
    names = tuple(p['name'] for p in std_points)
    if not names:
        return {'success': False, 'errorMessage': error_message, 'plc_publish_allowed': False}
    previous = standard.get('robot_transform_context')
    reference_context = previous or context
    tc, ts = _transform(context), _transform(reference_context)
    std_by_name = {p['name']: resolve_point_xyz(p, standard) for p in std_points}
    cur_by_name = {p['name']: p for p in (current or {}).get('points') or []}

    offsets = []
    diagnostic_offsets = []
    cur_robot = []
    std_robot = []
    for name in names:
        std_xyz = std_by_name.get(name)
        cur_pt = cur_by_name.get(name)
        if std_xyz is None:
            offsets.append(None)
            diagnostic_offsets.append(None)
            cur_robot.append(None)
            std_robot.append(None)
            continue
        std_r = (np.asarray(std_xyz, float) @ ts[:3, :3].T + ts[:3, 3])
        std_robot.append(std_r.tolist())
        cur_xyz = resolve_point_xyz(cur_pt, current) if cur_pt else None
        if cur_xyz is not None:
            cur_r = (np.asarray(cur_xyz, float) @ tc[:3, :3].T + tc[:3, 3])
            cur_robot.append(cur_r.tolist())
            offsets.append((cur_r - std_r).tolist())
            diagnostic_offsets.append(None)
            continue
        cur_robot.append(None)
        offsets.append(None)
        diag_xyz = (cur_pt or {}).get('diagnostic_xyz_mm')
        if diag_xyz is not None:
            arr = np.asarray(diag_xyz, float)
            if arr.shape == (3,) and np.isfinite(arr).all():
                diag_r = (arr @ tc[:3, :3].T + tc[:3, 3])
                diagnostic_offsets.append((diag_r - std_r).tolist())
                continue
        diagnostic_offsets.append(None)

    return {
        'success': False,
        'partial_diagnostic': True,
        'errorMessage': error_message,
        'coordinateSystem': 'robot_base',
        'unit': 'mm',
        'standard': std_robot,
        'current': cur_robot,
        'offsets': offsets,
        'diagnostic_offsets': diagnostic_offsets,
        'context': context,
        'reference_context': reference_context,
        'same_pose_assumed': previous is None,
        'plc_publish_allowed': False,
    }


def evaluate_robot_points(current, reference, recipe=None, *, allow_partial=False):
    try:
        context = workspace_context(recipe)
        if current.get('success'):
            current['robot_transform_context'] = context
        try:
            return robot_point_difference(current, reference, context)
        except (ValueError, KeyError, TypeError) as exc:
            if not allow_partial:
                raise
            return _partial_robot_point_difference(current, reference, context, error_message=str(exc))
    except (ValueError, KeyError, TypeError) as exc:
        return {'success': False, 'errorMessage': str(exc), 'plc_publish_allowed': False}
