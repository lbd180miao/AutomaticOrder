"""Independent rack recipes: crossbar displacement from taught coordinates."""
import copy
import cv2
import numpy as np

from .algorithms.rivet_vendor.localize_rivets import measure_with_fallback
from .rack_rivet_detection import detect_image, candidate_error
from .rack_cloud_match import pointmap, sensor_id
from .rack_cloud_roi import image_roi, required_targets

VERSION = 'rivet_absolute_v2'
TARGETS = ('P1_rivet', 'P2_rivet', 'P3_rivet')


def valid_point(point):
    try:
        xyz = np.asarray(point.get('xyz'), dtype=float)
        return bool(point.get('success') and xyz.shape == (3,) and np.isfinite(xyz).all())
    except (ValueError, TypeError):
        return False


def resolve_point_xyz(point, measurement=None):
    """Return valid 3D coordinates for a point, recovering legacy candidate_xyz_mm if present."""
    if not isinstance(point, dict):
        return None
    if valid_point(point):
        return [float(v) for v in point['xyz']]
    detections = (measurement or {}).get('detections') or []
    name = point.get('name')
    det = next((d for d in detections if d.get('name') == name), None)
    m = (det or {}).get('measurement') or {}
    raw = m.get('candidate_xyz_mm')
    if raw is not None:
        try:
            xyz = np.asarray(raw, dtype=float)
            if xyz.shape == (3,) and np.isfinite(xyz).all():
                return xyz.tolist()
        except (ValueError, TypeError):
            pass
    return None


def measurement_error(measurement):
    coords = np.asarray(measurement.get('xyz_mm'), dtype=float)
    if coords.shape == (3,) and np.isfinite(coords).all():
        return ''
    details = list(measurement.get('quality_reasons') or [])
    spread = measurement.get('depth_spread_mm')
    if spread is not None:
        details.append(f'深度跨度 {spread:.2f} mm')
    if measurement.get('valid_count') is not None:
        details.append(f"有效点 {measurement['valid_count']}/{measurement.get('sample_count', '—')}")
    return '三维取点未通过：' + measurement.get('status', 'INVALID_DEPTH') + (
        '；' + '，'.join(details) if details else '')


def template_compatible(reference, config):
    """Return '' when a saved rivet template can compare with measurements from config.

    A rivet template stores taught 2D/3D rivet coordinates at the standard pose.
    Adjusting ROI search boxes does not invalidate those taught coordinates; only
    missing/legacy templates, layer/target changes, or image-size changes do.
    """
    if not reference:
        return '当前配方尚未保存铆钉标准模板'
    if reference.get('algorithm') != 'rivet' or reference.get('version') != VERSION:
        return '当前配方保存的是旧算法标准，不能用于当前铆钉坐标比较'
    if not isinstance(config, dict) or config.get('algorithm') != 'rivet':
        return '当前识别模式与标准模板不一致'
    ref_config = reference.get('config') or {}
    try:
        if required_targets(config) != required_targets(ref_config):
            return '当前料架层数或识别模式与标准模板不一致'
    except ValueError:
        return '当前料架层数或识别模式与标准模板不一致'
    ref_size = ref_config.get('imageSize')
    cur_size = config.get('imageSize')
    if ref_size and cur_size and list(ref_size) != list(cur_size):
        return '当前图像尺寸与标准模板不一致'
    return ''


def teaching_reason(reference, config):
    return template_compatible(reference, config)


def inspect_roi(cloud, image, config, metadata, target):
    data = pointmap(cloud, metadata)
    if image.shape[:2] != data.shape[:2] or config.get('imageSize') != [image.shape[1], image.shape[0]]:
        raise ValueError('原图、点云和框选尺寸不一致')
    gray = image if image.ndim == 2 else cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    boxes = [r for r in config['rois'] if r.get('target') == target]
    if len(boxes) != 1:
        raise ValueError('请框选一个区域')
    x, y, right, bottom = image_roi(boxes[0], gray.shape)
    hits, counts = detect_image(gray, (x, y, right-x, bottom-y), config.get('min_radius', 4), config.get('max_radius', 20))
    hits = sorted(hits, key=lambda h: h['ranking_score'], reverse=True)
    error = candidate_error(hits)
    rows = [{'pixel': [hit['u'], hit['v']], 'score': hit.get('score'),
             'radius_px': hit.get('radius_px'), 'measurement': measure_with_fallback(data, hit)}
            for hit in (hits[:1] if not error else [])]
    if rows:
        error = measurement_error(rows[0]['measurement'])
    return {'success': bool(rows) and not error, 'pixels': [row['pixel'] for row in rows], 'rivets': rows,
            'candidates': hits, 'counts': counts, 'errorMessage': error}


def measure(cloud, image, config, metadata, *, preview_target=None):
    data = pointmap(cloud, metadata)
    if image is None or image.shape[:2] != data.shape[:2]:
        raise ValueError('铆钉定位需要同帧、逐像素对齐的二维原图和有序点云')
    if config.get('algorithm') != 'rivet' or config.get('imageSize') != [data.shape[1], data.shape[0]]:
        raise ValueError('请按料架层数重新框选铆钉并保存模板')
    rois = config.get('rois', [])
    targets = required_targets(config)
    if preview_target in targets:
        targets = (preview_target,)
        rois = [r for r in rois if r.get("target") == preview_target]
    if len(rois) != len(targets) or {r['target'] for r in rois} != set(targets):
        raise ValueError('请分别框选所选料架的横杆铆钉')
    gray = image if image.ndim == 2 else cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    points, pixels, errors, detections = [], [], [], []
    for target in targets:
        index = TARGETS.index(target) + 1
        roi = next(r for r in rois if r['target'] == target)
        x0, y0, x1, y1 = image_roi(roi, gray.shape)
        hits, counts = detect_image(gray, (x0, y0, x1-x0, y1-y0),
                                    config.get('min_radius', 4), config.get('max_radius', 20))
        hits = sorted(hits, key=lambda h: h['ranking_score'], reverse=True)
        measurement = None
        error = candidate_error(hits)
        if not error:
            measurement = measure_with_fallback(data, hits[0])
            error = measurement_error(measurement)
        pixel = [hits[0]['u'], hits[0]['v']] if hits else None
        if pixel and any(p and np.linalg.norm(np.asarray(pixel)-p) < 4 for p in pixels):
            error = '与其他编号识别到同一铆钉，请检查 ROI'
        pixels.append(pixel)
        if error:
            errors.append(f'{index} 号铆钉：{error}')
        points.append({'name': f'P{index}', 'success': not error,
                       'xyz': measurement.get('xyz_mm') if measurement and not error else None,
                       'pixel': pixel, 'score': hits[0].get('score') if hits else None,
                       'valid_count': (measurement or {}).get('valid_count'),
                       'sample_count': (measurement or {}).get('sample_count'),
                       'status': error or (measurement or {}).get('status', 'NO_DETECTION')})
        detections.append({'name': f'P{index}', 'candidates': hits, 'counts': counts,
                           'measurement': measurement, 'error': error})
    success = not errors or (config.get('rack_layers') == 4 and len(targets) == 3
                             and sum(p['success'] for p in points) >= 2)
    result = {'success': success, 'coordinateSystem': 'camera', 'unit': 'mm',
              'algorithm_version': VERSION, 'points': points, 'pixels': pixels,
              'detections': detections, 'errorCode': '' if success else 'RIVET_INVALID',
              'errorMessage': '' if success else '；'.join(errors),
              'warnings': errors if success else [],
              'registration': {'quality_passed': success, 'failure_reasons': [] if success else errors}}
    return result


def build_template(cloud, config, metadata, image):
    from django.utils import timezone
    result = measure(cloud, image, config, metadata)
    if not any(valid_point(p) for p in result['points']):
        raise ValueError('没有有效铆钉坐标，无法保存标准模板')
    result['warnings'] = list(dict.fromkeys(result.get('warnings', []) +
        [p['status'] for p in result['points'] if not valid_point(p)]))
    result.update(success=True, errorCode='', errorMessage='')
    return {'version': VERSION, 'algorithm': 'rivet', 'config': copy.deepcopy(config),
            'taught_at': timezone.now().isoformat(),
            'coordinate_system': 'camera', 'unit': 'mm',
            'shape': list(cloud.shape), 'sensor_id': sensor_id(metadata),
            'measurement': result}


def _recipe_summary(recipe):
    """One representation for the library, readiness checks and PLC snapshots."""
    from .rack_cloud_roi import config_status
    saved = recipe.roi_config or {}
    config = saved.get('cloud_center_config') or {}
    reference = saved.get('cloud_center_reference') or {}
    measurement = reference.get('measurement') or {}
    issues = []
    targets = required_targets(config) if config.get('algorithm') == 'rivet' else ()
    roi_ready = bool(targets) and config_status(config)['is_complete']
    if not roi_ready:
        issues.append('请在 3D 工作台完成铆钉 ROI')
    expected = [target.split('_')[0] for target in targets]
    points = measurement.get('points') or []
    valid_points = (measurement.get('success') is True and measurement.get('coordinateSystem') == 'camera'
                    and measurement.get('unit') == 'mm' and [p.get('name') for p in points] == expected
                    and sum(resolve_point_xyz(p, measurement) is not None for p in points) >= (2 if config.get('rack_layers') == 4 else len(expected)))
    compat_error = template_compatible(reference, config)
    template_ready = bool(targets) and not compat_error and valid_points
    if not template_ready:
        issues.append(compat_error or '铆钉标准模板坐标无效，请重新示教')
    if config.get('rack_layers', getattr(recipe, 'layer_count', config.get('rack_layers', 3))) != getattr(recipe, 'layer_count', config.get('rack_layers', 3)):
        issues.append('配方层数与铆钉模板层数不一致')
    return {'algorithm': 'rivet', 'version': reference.get('version'), 'roi_complete': roi_ready,
            'template_ready': bool(template_ready), 'ready': not issues, 'issues': issues,
            'rack_layers': config.get('rack_layers', getattr(recipe, 'layer_count', config.get('rack_layers', 3))),
            'rack_layout': config.get('rack_layout', 'standard'),
            'image_size': config.get('imageSize'), 'rois': config.get('rois') or [],
            'points': points,
            'taught_at': reference.get('taught_at'), 'sensor_id': reference.get('sensor_id'),
            'robot_transform_context': measurement.get('robot_transform_context')}


def _fallback_diagnostic_measurement(data, point, det, std_point, roi):
    """Best-effort 3D measurement when 2D rivet detection failed or was ambiguous.

    Used strictly for diagnostic deviation reporting on NG frames; never marks
    a point as valid or eligible for PLC compensation.
    """
    candidates = (det or {}).get('candidates') or []
    hit = None
    source = ''
    if candidates:
        hit = candidates[0]
        source = 'top_candidate_ambiguous'
    elif isinstance(std_point, dict) and std_point.get('pixel') and len(std_point['pixel']) == 2:
        u, v = float(std_point['pixel'][0]), float(std_point['pixel'][1])
        h, w = data.shape[:2]
        if 0 <= u < w and 0 <= v < h:
            hit = {'u': u, 'v': v, 'radius_px': 8.0}
            source = 'template_pixel_fallback'
    elif isinstance(roi, dict):
        try:
            x0, y0, x1, y1 = image_roi(roi, data.shape[:2])
            hit = {'u': 0.5 * (x0 + x1), 'v': 0.5 * (y0 + y1), 'radius_px': 8.0}
            source = 'roi_center_fallback'
        except (ValueError, TypeError, KeyError):
            hit = None
    if hit is None:
        return None
    try:
        measurement = measure_with_fallback(data, hit)
    except (ValueError, TypeError):
        return None
    xyz = (measurement or {}).get('xyz_mm')
    if xyz is None:
        return None
    arr = np.asarray(xyz, dtype=float)
    if arr.shape != (3,) or not np.isfinite(arr).all():
        return None
    return {
        'xyz_mm': arr.tolist(),
        'status': (measurement or {}).get('status', 'ESTIMATED'),
        'source': source,
        'pixel': [float(hit['u']), float(hit['v'])],
    }


def match_template(cloud, metadata, reference, image, config=None):
    if not reference or reference.get('version') != VERSION:
        raise ValueError('请重新保存当前料架的铆钉标准模板；旧参考点模板不能用于新补偿')
    if list(cloud.shape) != reference['shape']:
        raise ValueError('当前点云尺寸与铆钉模板不一致')
    if reference.get('sensor_id') and sensor_id(metadata) != reference['sensor_id']:
        raise ValueError('当前相机与铆钉模板不一致')
    active_config = config if config is not None else reference['config']
    compat_error = template_compatible(reference, active_config)
    if compat_error:
        raise ValueError(compat_error)
    result = measure(cloud, image, active_config, metadata)
    ref_measurement = reference.get('measurement') or {}
    ref_points = {p['name']: p for p in ref_measurement.get('points') or []}
    standard = {name: resolve_point_xyz(pt, ref_measurement) for name, pt in ref_points.items()}
    det_by_name = {d.get('name'): d for d in result.get('detections') or []}
    roi_by_name = {
        str(r.get('target', '')).split('_')[0]: r
        for r in (active_config or {}).get('rois') or []
    }
    data = None
    delta_camera = []
    diagnostic_delta_camera = []
    for p in result['points']:
        name = p['name']
        std_xyz = standard.get(name)
        cur_xyz = resolve_point_xyz(p, result)
        if cur_xyz is not None and std_xyz is not None:
            delta_camera.append((np.asarray(cur_xyz) - np.asarray(std_xyz)).tolist())
            diagnostic_delta_camera.append(None)
            continue
        delta_camera.append(None)
        diag_delta = None
        if cur_xyz is None and std_xyz is not None and (det_by_name.get(name) or {}).get('measurement') is None:
            if data is None:
                data = pointmap(cloud, metadata)
            diag = _fallback_diagnostic_measurement(
                data, p, det_by_name.get(name), ref_points.get(name), roi_by_name.get(name),
            )
            if diag is not None:
                p['diagnostic_xyz_mm'] = diag['xyz_mm']
                p['diagnostic_status'] = diag['status']
                p['diagnostic_source'] = diag['source']
                p['diagnostic_pixel'] = diag['pixel']
                diag_delta = (np.asarray(diag['xyz_mm']) - np.asarray(std_xyz)).tolist()
                p['diagnostic_delta_camera_mm'] = diag_delta
        diagnostic_delta_camera.append(diag_delta)
    result['delta_camera_mm'] = delta_camera
    if any(item is not None for item in diagnostic_delta_camera):
        result['diagnostic_delta_camera_mm'] = diagnostic_delta_camera
    return result


def recipe_summary(recipe):
    try:
        return _recipe_summary(recipe)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return {'algorithm': 'rivet', 'roi_complete': False, 'template_ready': False,
                'ready': False, 'issues': ['铆钉配方数据格式无效，请重新框选并保存标准模板'],
                'points': [], 'rois': []}


def sync_recipe_layers(recipe):
    """Changing rack metadata must not leave a template silently usable."""
    if recipe.layer_count not in (2, 3, 4):
        raise ValueError('料架层数必须为 2、3 或 4')
    if not 1 <= recipe.layer_no <= recipe.layer_count:
        raise ValueError('检测层号必须在料架层数范围内')
    saved = copy.deepcopy(recipe.roi_config or {})
    config = saved.get('cloud_center_config') or {}
    if config.get('algorithm') == 'rivet' and config.get('rack_layers', 3) != recipe.layer_count:
        config['rack_layers'] = recipe.layer_count
        if recipe.layer_count != 2:
            config.pop('rack_layout', None)
        saved['cloud_center_config'] = config
        recipe.roi_config = saved
