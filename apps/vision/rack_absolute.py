"""Current-frame rivet coordinates in robot base, without reference templates or PLC I/O."""
import numpy as np

OUTPUT_MODE = 'robot_absolute_xyz'


def transform_points(measurement, context, config):
    from .views_hand_eye import _validate_homogeneous_matrix
    from .rack_cloud_roi import required_targets
    from .rack_rivet import valid_point
    names = [target.split('_')[0] for target in required_targets(config)]
    points = measurement.get('points') or []
    if measurement.get('coordinateSystem') != 'camera' or measurement.get('unit') != 'mm':
        raise ValueError('需要毫米单位的本次相机坐标')
    if [p.get('name') for p in points] != names:
        raise ValueError('本次铆钉编号与配方不一致')
    matrices = []
    for key in ('T_base_flange', 'T_flange_camera'):
        matrix = np.asarray(context[key], float)
        _validate_homogeneous_matrix(matrix, key)
        matrices.append(matrix)
    transform = matrices[0] @ matrices[1]
    converted = []
    for point in points:
        xyz = None
        if valid_point(point):
            # Same full rigid transformation as the existing current-point conversion.
            value = np.asarray(point['xyz'], float) @ transform[:3, :3].T + transform[:3, 3]
            if not np.isfinite(value).all():
                raise ValueError('机器人坐标转换结果不是有限数值')
            xyz = value.tolist()
        converted.append({'name': point['name'], 'success': xyz is not None,
                          'xyz': xyz, 'status': point.get('status', '')})
    count = sum(p['success'] for p in converted)
    minimum = 2 if config.get('rack_layers') == 4 else len(names)
    success = bool(measurement.get('success') and count >= minimum)
    return {'success': success, 'coordinateSystem': 'robot_base', 'unit': 'mm',
            'output_mode': OUTPUT_MODE, 'points': converted,
            'current': [p['xyz'] for p in converted], 'context': context,
            'errorMessage': '' if success else measurement.get('errorMessage') or '有效铆钉坐标不足',
            'plc_publish_allowed': False}


def evaluate_points(measurement, recipe, config):
    from .rack_robot_points import workspace_context
    try:
        context = workspace_context(recipe, rack_slot=config['rack_slot'])
        if context['capture_pose_slot'] != config['rack_slot']:
            raise ValueError('拍照姿态与当前料架触发编号不一致')
        result = transform_points(measurement, context, config)
        measurement['robot_transform_context'] = context
        return result
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        return {'success': False, 'output_mode': OUTPUT_MODE, 'errorMessage': str(exc),
                'points': [], 'plc_publish_allowed': False}
