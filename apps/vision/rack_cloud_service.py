"""Shared point-cloud registration for workbench, offline and production entry points."""
from decimal import Decimal
from time import perf_counter

from django.db import transaction
from django.utils import timezone

from apps.core.constants import ResultStatus, VisionTaskType
from .models import RackLocationResult, VisionTask
from .rack_cloud_roi import required_targets, algorithm_keys
from .rack_robot_points import evaluate_robot_points
from apps.devices.log_context import traced


@traced
def evaluate_cloud(recipe, cloud, metadata, *, layer_no=1, token='', save_record=False,
                   product=None, rack=None, algorithm='rivet', camera_image=None, task=None):
    config_key, reference_key = algorithm_keys(algorithm)
    reference = (recipe.roi_config or {}).get(reference_key)
    config = (recipe.roi_config or {}).get(config_key) or {}
    if reference and required_targets(config) != required_targets(reference['config']):
        raise ValueError('料架层数与标准模板不同，请重新保存点云标准模板')
    if reference and config != reference['config']:
        raise ValueError('ROI 已变化，请重新保存当前算法的点云标准模板')
    if config.get('algorithm') != 'rivet':
        raise ValueError('料架定位已改为铆钉算法，请重新框选并保存铆钉标准模板')
    from .rack_rivet import match_template as match_rivets, VERSION as rivet_version
    if camera_image is None and token:
        from pathlib import Path
        from django.conf import settings
        from .rack_dual_point_views import _read_image
        root = Path(settings.MEDIA_ROOT).resolve()
        raw = (root / token).resolve()
        if not raw.is_relative_to(root):
            raise ValueError('采集路径不在数据目录内')
        camera_image = _read_image(raw.with_name(raw.stem + '_image2d.png'))
    started = perf_counter()
    from apps.devices.listener_logs import event
    audit = dict(task_id=getattr(task, 'pk', None), recipe_id=getattr(recipe, 'pk', None), layer=layer_no)
    event('3d', '当前帧已载入且配方匹配', '识别铆钉中心并计算相对补偿', '开始计算', event_code='vision.compute_started', **audit)
    result = match_rivets(cloud, metadata, reference, camera_image)
    matched = perf_counter()
    robot = evaluate_robot_points(result, reference, recipe) if result['success'] else None
    offsets = robot['offsets'] if robot and robot.get('success') else [[0, 0, 0], [0, 0, 0]]
    quality = result.get('registration') or {}
    payload = {
        'algorithm': 'rivet', 'algorithm_version': rivet_version, 'source': 'cloud_match', 'result': result,
        'reference': reference, 'robot_result': robot,
        'recipe_config': config,
        'locate_ok': result['success'], 'is_success': result['success'],
        'error_code': result.get('errorCode', ''), 'error_message': result.get('errorMessage', ''),
        'confidence': float(quality.get('fitness', 0)), 'layer_no': int(layer_no),
        'pointcloud_token': token, 'raw_data_path': token,
        'plc_publish_allowed': False, 'compensation_valid': False,
        'robot_groups': {},
        'plc_payload': {'compensation_valid': False, 'plc_publish_allowed': False},
    }
    from apps.devices.log_context import current_trace
    payload['trace_id'] = current_trace()
    if result['points'] and result['points'][0].get('xyz') is not None:
        point = result['points'][0]['xyz']
        payload.update({f'actual_{axis}': float(point[i]) for i, axis in enumerate('xyz')})
    payload.update({f'offset_{axis}': float((offsets[0] or [0, 0, 0])[i]) for i, axis in enumerate('xyz')})
    payload['offset_rz'] = 0.
    # Assemble calibrated robot-base reference-point differences for result output.
    if robot and robot.get('success'):
        for i, name in enumerate(('A', 'B', 'C')[:len(offsets)]):
            if offsets[i] is None:
                continue
            payload['robot_groups'][name] = {
                'coordinate_system': 'robot_base',
                'translation_mm': dict(zip('xyz', offsets[i])),
                'rotation_deg': {'rz': 0.}, 'plc_publish_allowed': False,
            }
    # Use the same concrete validation for history and automatic PLC output.
    # Keep legacy flags as derived metadata only, never as an input gate.
    from apps.devices.plc_position_debug import dual_group_position
    is_four_layer = config.get('rack_layers') == 4
    converted = dual_group_position(payload, recipe)
    local = dual_group_position(payload, recipe, detection_only=True) if is_four_layer else converted
    valid = local['is_success']
    allowed = converted['is_success']
    payload['detection_only'] = False
    payload['plc_partial_groups'] = is_four_layer
    payload['plc_written_groups'] = ['A', 'B']
    payload['local_only_groups'] = ['C'] if is_four_layer else []
    payload['plc_block_reason'] = '' if allowed else converted['error_message']
    payload['plc_note'] = (
        '四层料架：前两组（A/B）写入 PLC，第三组（C）仅本机保留' if is_four_layer else ''
    )
    payload['locate_ok'] = payload['is_success'] = valid
    if not valid:
        payload['error_message'] = local['error_message']
        if not payload['error_code']:
            payload['error_code'] = ('ROBOT_CALIBRATION' if not robot or not robot.get('success')
                                     else 'COMPENSATION_INVALID')
    payload['plc_publish_allowed'] = payload['compensation_valid'] = allowed
    event('3d', '铆钉识别和补偿校验完成', '检查是否允许写入 PLC',
          ('四层料架至少两个铆钉有效且有效补偿在限值内，允许前两组（A/B）写入 PLC，第三组（C）缺失时跳过；此步骤尚未写 PLC'
           if allowed and is_four_layer else
           '识别成功且补偿在限值内，允许后续回写；此步骤尚未写 PLC' if allowed else
           '禁止有效补偿回写：' + payload['plc_block_reason']), level='INFO' if valid else 'ERROR',
          event_code='vision.compensation_valid' if allowed else 'vision.compensation_rejected', offsets=offsets, **audit)
    payload['plc_payload'].update(plc_publish_allowed=allowed, compensation_valid=allowed)
    if allowed:
        plc_comp_keys = ('compensation_x', 'compensation_y', 'compensation_z',
                         'compensation_x2', 'compensation_y2', 'compensation_z2')
        payload['plc_payload'].update({key: converted[key] for key in plc_comp_keys if key in converted})
        if is_four_layer:
            payload['plc_payload']['plc_written_groups'] = ['A', 'B']
            payload['plc_payload']['omitted_groups'] = ['C']
    for group_name, group in payload['robot_groups'].items():
        group['plc_publish_allowed'] = allowed if group_name in ('A', 'B') else False
    standard_points = {p['name']: p for p in reference['measurement']['points']}
    calculation = {
        'is_success': valid,
        'valid_roi_count': sum(bool(p.get('success')) for p in result['points']),
        'total_roi_count': len(result['points']),
        'skipped_points': [p['name'] for p in result['points'] if not p.get('success')
                           or not standard_points.get(p['name'], {}).get('success')],
        'error_message': payload['error_message'],
        'points': [],
    }
    for point in result['points']:
        group_name = {'P1': 'A', 'P2': 'B', 'P3': 'C'}[point['name']]
        group = payload['robot_groups'].get(group_name)
        calculation['points'].append({
            'name': point['name'], 'group': group_name, 'success': bool(point.get('success')),
            'status': point.get('status'), 'pixel': point.get('pixel'),
            'standard_valid': bool(standard_points[point['name']].get('success')),
            'skip_reason': ('标准模板无有效坐标' if not standard_points[point['name']].get('success')
                            else point.get('status') if not point.get('success') else ''),
            'standard_camera_xyz_mm': standard_points[point['name']]['xyz'],
            'current_camera_xyz_mm': point.get('xyz'),
            'robot_offset_mm': group['translation_mm'] if group else None,
        })
    payload['local_calculation'] = calculation
    timings = {'registration_ms': round((matched - started) * 1000, 1),
               'projection_validation_ms': round((perf_counter() - matched) * 1000, 1)}
    payload['timings_ms'] = timings
    if save_record:
        saving = perf_counter()
        record = save_result(recipe, payload, layer_no=layer_no, token=token, product=product, rack=rack, task=task)
        save_history_images(record, cloud, token, camera_image=camera_image)
        payload['result_id'], payload['task_id'] = record.pk, record.vision_task_id
        timings['result_images_ms'] = round((perf_counter() - saving) * 1000, 1)
        archiving = perf_counter()
        original = record.vision_task.images.filter(image_type='ORIGINAL').last()
        archive_history(record.vision_task, recipe, layer_no, cloud, metadata, payload,
                        original.file.path if original else None)
        timings['archive_dispatch_ms'] = round((perf_counter() - archiving) * 1000, 1)
        timings['total_ms'] = round((perf_counter() - started) * 1000, 1)
        RackLocationResult.objects.filter(pk=record.pk).update(result_data=payload)
        from apps.devices.listener_logs import record as log_event
        log_event('3d', f'任务 #{record.vision_task_id} 耗时：配准 {timings["registration_ms"]} ms，投影及校验 {timings["projection_validation_ms"]} ms，结果及图像保存 {timings["result_images_ms"]} ms，归档提交 {timings["archive_dispatch_ms"]} ms')
    skipped = '、'.join(calculation['skipped_points']) or '无'
    event('3d', f"有效 ROI {calculation['valid_roi_count']}/{calculation['total_roi_count']}，跳过铆钉：{skipped}",
          '本机坐标与补偿计算',
          ('OK' if valid else 'NG：' + payload['error_message']) +
          ('；检测记录已保存' if save_record else '；未请求保存检测记录') + '；本步骤未写 PLC',
          level='INFO' if valid else 'ERROR', event_code='vision.local_calculation_completed',
          **{**audit, 'task_id': payload.get('task_id', audit['task_id'])},
          result_id=payload.get('result_id'), local_calculation=calculation,
          plc_publish_allowed=allowed, plc_block_reason=payload['plc_block_reason'])
    return payload


def archive_history(task, recipe, layer_no, cloud, metadata, result, image_path):
    if task.job_id:
        from .archive_queue import enqueue
        enqueue(task, result)
        return
    from .offline_data_service import OfflineDataPackageService
    from .offline_data_views import _hand_eye_matrix, _robot_pose_matrix
    from .recipe_paths import default_history_3d_dir, resolve_history_3d_dir

    try:
        history_dir = resolve_history_3d_dir(recipe, create=True)
    except ValueError:
        history_dir = default_history_3d_dir()
        history_dir.mkdir(parents=True, exist_ok=True)
    service = OfflineDataPackageService(
        base_dir=history_dir,
        history=True,
        recipe_id=getattr(recipe, 'pk', None),
    )
    raw_roi = getattr(recipe, 'roi_config', None)
    roi_config = raw_roi if isinstance(raw_roi, dict) else {}
    safe_layer = int(layer_no) if isinstance(layer_no, int) and not isinstance(layer_no, bool) and layer_no >= 1 else 1
    meta = metadata if isinstance(metadata, dict) else {}
    return service.create_package(
        cloud, _hand_eye_matrix(recipe), _robot_pose_matrix(recipe), roi_config,
        recipe, safe_layer, {**(meta.get('camera') or {}), 'source': meta.get('source', 'unknown')},
        result=result, image_2d_path=image_path, history_task=task,
    )


def save_result(recipe, payload, *, layer_no, token='', product=None, rack=None, task=None):
    def decimal(value):
        return Decimal(str(float(value))).quantize(Decimal('0.001'))
    with transaction.atomic():
        task_values = dict(
            task_type=VisionTaskType.RACK_LOCATING, product=product, rack=rack,
            status=ResultStatus.SUCCESS if payload['locate_ok'] else ResultStatus.FAILED,
            started_at=timezone.now(), finished_at=timezone.now(),
            error_message=payload.get('error_message', ''),
        )
        if task is None:
            task = VisionTask.objects.create(**task_values)
        elif task.job_id:
            from .task_lifecycle import active, TaskExpired
            if not active(task).update(updated_at=timezone.now()):
                raise TaskExpired('任务已结束，拒绝保存迟到结果')
        else:
            for name in ('status', 'finished_at', 'error_message'):
                setattr(task, name, task_values[name])
            task.save(update_fields=['status', 'finished_at', 'error_message', 'updated_at'])
        return RackLocationResult.objects.create(
            vision_task=task, recipe=recipe, rack=rack, side=recipe.rack_side,
            position_no=recipe.position_no, layer_no=layer_no,
            **{f'actual_{axis}': decimal(payload[f'actual_{axis}']) for axis in 'xyz' if f'actual_{axis}' in payload},
            **{f'offset_{axis}': decimal(payload[f'offset_{axis}']) for axis in 'xyz'},
            confidence=decimal(payload['confidence']), is_success=payload['locate_ok'],
            is_recipe_matched=payload['locate_ok'], error_code=payload.get('error_code', ''),
            error_message=payload.get('error_message', ''), raw_data_path=token,
            roi_data=(recipe.roi_config or {}).get('cloud_center_config') or {},
            result_data=payload, plc_write_status='SKIPPED',
        )


def save_history_images(record, cloud, token, camera_image=None):
    """Store independent depth, camera and annotated result snapshots per record."""
    from pathlib import Path
    import cv2
    import numpy as np
    from django.conf import settings
    from django.core.files.base import ContentFile
    from .algorithms.image_io import pointcloud_to_preview
    from .models import VisionImage

    # Capture already persisted these immutable images. Reuse them instead of
    # regenerating the depth preview and re-encoding the original PNG.
    existing = {item.image_type: item for item in record.vision_task.images.all()
                if item.file and item.file.storage.exists(item.file.name)}
    images = []
    if 'DEPTH' not in existing:
        images.append(('DEPTH', np.asarray(pointcloud_to_preview(cloud), dtype=np.uint8)))
    media = Path(settings.MEDIA_ROOT).resolve()
    raw = (media / token).resolve() if token else None
    camera = camera_image
    if camera is None and raw and raw.is_relative_to(media):
        sibling = raw.with_name(raw.stem + '_image2d.png')
        if sibling.is_file():
            camera = cv2.imdecode(np.fromfile(sibling, np.uint8), cv2.IMREAD_COLOR)
    if camera is not None and 'ORIGINAL' not in existing:
        images.append(('ORIGINAL', camera))
    if camera is not None:
        annotated = annotate_camera_rois(camera, record.roi_data or {})
        cv2.putText(annotated, 'OK' if record.is_success else 'NG', (12, 28),
                    cv2.FONT_HERSHEY_SIMPLEX, .8, (0, 180, 0) if record.is_success else (0, 0, 255), 2)
        images.append(('RESULT', annotated))
    for kind, image in images:
        ok, encoded = cv2.imencode('.png', image)
        if not ok:
            raise OSError('3D 历史图像保存失败')
        item = VisionImage(vision_task_id=record.vision_task_id, image_type=kind,
                           width=image.shape[1], height=image.shape[0], captured_at=timezone.now())
        name = f'vision/history/{record.vision_task_id}/{kind.lower()}.png'
        item.file.name = item.file.storage.save(name, ContentFile(encoded.tobytes()))
        item.save()
        if kind == 'RESULT':
            record.result_image_path = item.file.name
            record.save(update_fields=['result_image_path'])


def annotate_camera_rois(image, config):
    """Draw the capture-time recipe's pixel ROIs on its 2D camera frame."""
    import cv2
    import math
    annotated = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR) if image.ndim == 2 else image.copy()
    height, width = annotated.shape[:2]
    size = config.get('imageSize') or [width, height]
    sx, sy = width / float(size[0]), height / float(size[1])
    for index, roi in enumerate(config.get('rois') or []):
        x, y = float(roi['x']), float(roi['y'])
        w, h = float(roi.get('width', roi.get('w'))), float(roi.get('height', roi.get('h')))
        if not all(math.isfinite(v) for v in (x, y, w, h)) or w <= 0 or h <= 0:
            continue
        p0 = (round(x * sx), round(y * sy))
        p1 = (round((x + w) * sx), round((y + h) * sy))
        cv2.rectangle(annotated, p0, p1, (255, 200, 0), 2)
        cv2.putText(annotated, str(roi.get('target') or f'ROI {index+1}'),
                    (p0[0], max(14, p0[1]-5)), cv2.FONT_HERSHEY_SIMPLEX, .5, (255, 200, 0), 1)
    return annotated
