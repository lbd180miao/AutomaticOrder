"""Shared point-cloud registration for workbench, offline and production entry points."""
from decimal import Decimal
from time import perf_counter

from django.db import transaction
from django.utils import timezone

from apps.core.constants import ResultStatus, VisionTaskType
from .models import RackLocationResult, VisionTask
from .rack_cloud_roi import required_targets, algorithm_keys
from apps.devices.log_context import traced


@traced
def evaluate_cloud(recipe, cloud, metadata, *, layer_no=1, token='', save_record=False,
                   product=None, rack=None, algorithm='rivet', camera_image=None, task=None, rack_slot=None):
    from .rack_rivet import measure, VERSION
    from .rack_rivet_rows import recipe_config
    from .rack_absolute import evaluate_points, OUTPUT_MODE
    if not recipe.enabled:
        raise ValueError('当前3D配方已禁用')
    config = recipe_config(recipe, (recipe.roi_config or {}).get('cloud_center_config') or {},
                           rack_slot=rack_slot, image_size=[cloud.shape[1], cloud.shape[0]])
    if config['rack_layers'] != recipe.layer_count:
        raise ValueError('识别配置层数与配方层数不一致，请保存配方')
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
    result = measure(cloud, camera_image, config, metadata)
    result['output_mode'] = OUTPUT_MODE
    robot = evaluate_points(result, recipe, config)
    valid = bool(result['success'] and robot['success'])
    # A failed transform/pose must never be classified as a detection failure:
    # Preserve the failure classification for production diagnostics.
    calibration_failed = robot.get('coordinateSystem') != 'robot_base'
    error = (robot.get('errorMessage') if calibration_failed else
             result.get('errorMessage') or robot.get('errorMessage')) or ''
    from apps.devices.log_context import current_trace
    payload = {
        'algorithm': 'rivet', 'algorithm_version': VERSION, 'source': 'cloud_match',
        'output_mode': OUTPUT_MODE, 'coordinate_system': 'robot_base', 'unit': 'mm',
        'result': result, 'reference': None, 'robot_result': robot,
        'robot_points': robot['points'], 'recipe_config': config,
        'locate_ok': valid, 'is_success': valid, 'verdict': 'OK' if valid else 'NG',
        'error_code': '' if valid else 'ROBOT_CALIBRATION' if calibration_failed else result.get('errorCode') or 'RIVET_INVALID',
        'error_message': error, 'confidence': 0.0, 'layer_no': int(layer_no),
        'pointcloud_token': token, 'raw_data_path': token, 'trace_id': current_trace(),
        'detection_only': True, 'plc_publish_allowed': False, 'compensation_valid': False,
        'plc_payload': {'plc_publish_allowed': False, 'compensation_valid': False},
        'plc_block_reason': '当前输出机器人绝对坐标，暂不写入 PLC',
        'plc_note': '仅保存和显示本次铆钉机器人 XYZ，不计算偏差，不写入 PLC',
        'timings_ms': {'measurement_ms': round((perf_counter() - started) * 1000, 1)},
    }
    converted = {p['name']: p for p in robot['points']}
    payload['local_calculation'] = {
        'is_success': valid, 'verdict': payload['verdict'], 'error_message': error,
        'valid_roi_count': sum(p.get('success', False) for p in result['points']),
        'total_roi_count': len(result['points']),
        'points': [{'name': p['name'], 'success': converted.get(p['name'], {}).get('success', False),
                    'current_camera_xyz_mm': p.get('xyz'),
                    'robot_xyz_mm': converted.get(p['name'], {}).get('xyz'),
                    'status': p.get('status')} for p in result['points']],
    }
    if save_record:
        from apps.devices.listener_logs import event
        event('3d', payload.get('error_message') or '铆钉识别完成',
              '计算铆钉机器人坐标',
              'OK' if payload['is_success'] else 'NG，未获得有效结果',
              level='INFO' if payload['is_success'] else 'ERROR',
              event_code='vision.result', task_id=getattr(task, 'pk', None), recipe_id=recipe.pk,
              rack_slot=config['rack_slot'], rack_layers=config['rack_layers'],
              error_code=payload.get('error_code'),
              z_compensations=payload.get('z_compensations'),
              robot_points=payload.get('robot_points'))
        record = save_result(recipe, payload, layer_no=layer_no, token=token, product=product, rack=rack, task=task)
        save_history_images(record, cloud, token, camera_image=camera_image)
        payload['result_id'], payload['task_id'] = record.pk, record.vision_task_id
        original = record.vision_task.images.filter(image_type='ORIGINAL').last()
        archived = archive_history(record.vision_task, recipe, layer_no, cloud, metadata, payload,
                                   original.file.path if original else None)
        if isinstance(archived, dict) and archived.get('package_path'):
            payload['archive_package_path'] = archived['package_path']
        RackLocationResult.objects.filter(pk=record.pk).update(result_data=_sanitize_json(payload))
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


def _sanitize_json(value):
    import math
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _sanitize_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json(v) for v in value]
    return value


def save_result(recipe, payload, *, layer_no, token='', product=None, rack=None, task=None):
    import math

    def decimal(value, *, places='0.001', limit=9999999.999):
        try:
            num = float(value)
        except (TypeError, ValueError):
            num = 0.0
        if not math.isfinite(num):
            num = 0.0
        num = max(-limit, min(limit, num))
        return Decimal(f'{num:.6f}').quantize(Decimal(places))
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
            **{f'offset_{axis}': decimal(payload.get(f'offset_{axis}', 0)) for axis in 'xyz'},
            confidence=decimal(payload['confidence'], places='0.0001', limit=9.9999), is_success=payload['locate_ok'],
            is_recipe_matched=payload['locate_ok'], error_code=payload.get('error_code', ''),
            error_message=payload.get('error_message', ''), raw_data_path=token,
            roi_data=_sanitize_json((recipe.roi_config or {}).get('cloud_center_config') or {}),
            result_data=_sanitize_json(payload), plc_write_status='SKIPPED',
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
        from .rack_rivet_rows import annotate
        annotated = annotate(camera, (record.result_data.get('result') or {}).get('two_d_detection'))
        cv2.putText(annotated, 'OK' if record.is_success else 'NG', (12, 28),
                    cv2.FONT_HERSHEY_SIMPLEX, .8, (0, 180, 0) if record.is_success else (0, 0, 255), 2)
        images.append(('RESULT', annotated))
    for kind, image in images:
        ok, encoded = cv2.imencode('.png', image, [cv2.IMWRITE_PNG_COMPRESSION, 1])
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
    """Capture preview before detection: show the original without obsolete ROI boxes."""
    return image.copy()
