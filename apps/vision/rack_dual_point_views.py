"""Point-cloud template registration and ROI editing; no PLC I/O."""
import copy
import json
from pathlib import Path
from urllib.parse import unquote, urlsplit

import cv2
import numpy as np
from django.conf import settings
from django.core import signing
from django.db import transaction
from django.http import FileResponse, JsonResponse, HttpResponse
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from .rack_cloud_roi import required_targets, image_roi, algorithm_keys
from .models import RackLocationRecipe
from apps.devices.log_context import traced

SALT = 'rack-dual-point-image-v1'


def draft_config(width, height):
    """Only pixel regions are needed to build a point-cloud template."""
    return {'algorithm': 'rivet', 'rois': [], 'imageSize': [width, height]}


def error_response(exc):
    return JsonResponse({'success': False, 'errorCode': getattr(exc, 'code', 'INVALID_INPUT'),
                         'stage': getattr(exc, 'stage', 'input'), 'errorMessage': str(exc)}, status=400)


def _media_file(relative):
    root = Path(settings.MEDIA_ROOT).resolve()
    path = (root/relative).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError('图像/点云路径必须位于采集数据目录中')
    return path


def _original_image(data):
    source = str(data.get('source') or '')
    if source.startswith(('offline_package:', 'raw_package:')):
        from .offline_data_service import OfflineDataPackageService
        svc = OfflineDataPackageService.for_library(
            data.get('package_library'),
            recipe_id=data.get('package_recipe_id') or data.get('recipe_id'),
        )
        path = svc.get_2d_image(source.split(':', 1)[1])
        if path is None:
            raise ValueError('当前数据包缺少 2D 原图，无法显示 ROI 框选底图')
        return path.resolve()
    token = data.get('pointcloud_token')
    if not token:
        raise ValueError('请先采集或加载一帧数据')
    cloud_path = _media_file(token)
    sibling = cloud_path.with_name(cloud_path.stem+'_image2d.png')
    if sibling.is_file():
        return _media_file(str(sibling.relative_to(Path(settings.MEDIA_ROOT).resolve())))
    url = urlsplit(data.get('raw_rgb_image_url') or '')
    path = unquote(url.path)
    if url.scheme or url.netloc or not path.startswith(settings.MEDIA_URL):
        raise ValueError('当前帧没有可用的 2D 原图，请重新采集或加载含 image2d.png 的数据包')
    # The registration endpoint separately checks the image/cloud frame tokens.
    return _media_file(path[len(settings.MEDIA_URL):])


def _read_image(path):
    image = cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError('无法读取相机 2D 原图')
    return image


def _signed_image(token):
    payload = signing.loads(token, salt=SALT, max_age=3600)
    path = Path(payload['path'])
    stat = path.stat()
    if stat.st_mtime_ns != payload['mtime'] or stat.st_size != payload['size']:
        raise ValueError('图像内容已变化，请重新加载当前帧')
    return path


def _cloud_path(data):
    source = str(data.get('source') or '')
    if source.startswith(('offline_package:', 'raw_package:')):
        from .offline_data_service import OfflineDataPackageService
        path = OfflineDataPackageService.for_library(
            data.get('package_library'),
            recipe_id=data.get('package_recipe_id') or data.get('recipe_id'),
        )._package_dir(source.split(':', 1)[1])/'pointcloud.npy'
        if not path.is_file():
            raise ValueError('数据包缺少对应的 pointcloud.npy')
        return path
    return _media_file(data['pointcloud_token'])


@require_POST
def prepare(request):
    try:
        data = json.loads(request.body or '{}')
        path = _original_image(data)
        image = _read_image(path)
        h, w = image.shape[:2]
        stat = path.stat()
        token = signing.dumps({'path': str(path), 'mtime': stat.st_mtime_ns, 'size': stat.st_size}, salt=SALT)
        cloud_path = _cloud_path(data)
        cloud_stat = cloud_path.stat()
        cloud_token = signing.dumps({'path': str(cloud_path), 'mtime': cloud_stat.st_mtime_ns,
                                    'size': cloud_stat.st_size}, salt=SALT+'-depth')
        recipe = RackLocationRecipe.objects.get(pk=data['recipe_id']) if data.get('recipe_id') else None
        algorithm = data.get('algorithm', 'rivet')
        config_key, reference_key = algorithm_keys(algorithm)
        config = (recipe.roi_config or {}).get(config_key) if recipe else None
        reference = (recipe.roi_config or {}).get(reference_key) if recipe else None
        if not config or config.get('algorithm') != 'rivet':
            reference = None
            config = {**draft_config(w, h), 'algorithm': algorithm,
                      'rack_layers': recipe.layer_count if recipe else 3}
        raw_reference = reference
        if reference:
            from .rack_rivet import resolve_point_xyz
            ref_measurement = reference['measurement']
            coordinates = [xyz for p in ref_measurement['points']
                           if (xyz := resolve_point_xyz(p, ref_measurement)) is not None]
            reference = {'measurement': {**ref_measurement,
                         'center_xyz': np.asarray(coordinates, dtype=float).mean(axis=0).tolist()
                         if coordinates else None}}
        from .rack_rivet import teaching_reason
        ready_status = ('原图、ROI 与标准模板已准备；点击「开始计算」即可按当前 ROI 计算差值'
                        if not teaching_reason(raw_reference, config)
                        else '原图与 ROI 已准备；请先点击「开始计算」并在标准位置保存标准模板')
        return JsonResponse({'success': True, 'image_token': token, 'width': w, 'height': h,
                             'image_url': reverse('vision:rack_dual_point_image')+'?token='+token,
                             'depth_preview_url': reverse('vision:rack_dual_point_depth')+'?token='+cloud_token,
                             'cloud_token': cloud_token,
                             'pointcloud_name': cloud_path.parent.name+'/'+cloud_path.name,
                             'config': config or draft_config(w, h), 'recipe_id': recipe.pk if recipe else None,
                             'reference': reference,
                             'three_d_status': ready_status})
    except (OSError, ValueError, TypeError, KeyError, RackLocationRecipe.DoesNotExist) as exc:
        return error_response(exc)


@require_GET
def depth_preview(request):
    try:
        payload = signing.loads(request.GET.get('token', ''), salt=SALT+'-depth', max_age=3600)
        path = Path(payload['path'])
        stat = path.stat()
        if stat.st_mtime_ns != payload['mtime'] or stat.st_size != payload['size']:
            raise ValueError('点云内容已变化，请重新加载当前帧')
        cloud = np.load(path, allow_pickle=False)
        if cloud.ndim != 3 or cloud.shape[2] != 3:
            raise ValueError('伪彩图需要组织化点云 H×W×3')
        from .algorithms.image_io import pointcloud_to_preview
        preview = np.asarray(pointcloud_to_preview(cloud), dtype=np.uint8)
        ok, encoded = cv2.imencode('.png', preview)
        if not ok:
            raise ValueError('点云伪彩图生成失败')
        return HttpResponse(encoded.tobytes(), content_type='image/png')
    except (OSError, ValueError, KeyError, TypeError, cv2.error, signing.BadSignature) as exc:
        return error_response(exc)


@require_GET
def original_image(request):
    try:
        return FileResponse(_signed_image(request.GET.get('token', '')).open('rb'), content_type='image/png')
    except (OSError, ValueError, KeyError, signing.BadSignature) as exc:
        return error_response(exc)


def validate_config(config, shape):
    if config.get('imageSize') != [shape[1], shape[0]]:
        raise ValueError('ROI 配置分辨率与当前原图不同，请重新框选或加载对应原图')
    rois = config['rois']
    targets = required_targets(config)
    if len(rois) != len(targets) or {r['target'] for r in rois} != set(targets):
        raise ValueError(f'请完成 {len(targets)} 个 ROI，覆盖所选算法要求的参考区域')
    for roi in rois:
        image_roi(roi, shape)
    # Verify finite JSON before persisting any draft.
    json.dumps(config, allow_nan=False)


@require_POST
def save_config(request):
    try:
        data = json.loads(request.body or '{}')
        image = _read_image(_signed_image(data['image_token']))
        config = data['config']
        validate_config(config, image.shape)
        config_key, reference_key = algorithm_keys(config.get('algorithm', 'cloud_center'))
        with transaction.atomic():
            recipe = RackLocationRecipe.objects.select_for_update().get(pk=data['recipe_id'])
            recipe.roi_config = {**(recipe.roi_config or {}), config_key: config}
            recipe.layer_count = config.get('rack_layers', recipe.layer_count)
            from .rack_rivet import sync_recipe_layers
            sync_recipe_layers(recipe)
            recipe.save(update_fields=['roi_config', 'layer_count', 'updated_at'])
        return JsonResponse({'success': True, 'recipe_id': recipe.pk, 'config': config,
                             'message': 'ROI 配置已保存；调整 ROI 可直接按新区域计算差值，仅修改料架层数或标准位置时需重新保存标准模板'})
    except (OSError, ValueError, KeyError, TypeError, signing.BadSignature, RackLocationRecipe.DoesNotExist) as exc:
        return error_response(exc)


def _frame_package(data):
    """Read original units/contracts, never infer calibration from legacy defaults."""
    from .rack_cloud_package import load_package
    source = str(data.get('source') or '')
    if source.startswith(('offline_package:', 'raw_package:')):
        from .offline_data_service import OfflineDataPackageService
        directory = OfflineDataPackageService.for_library(
            data.get('package_library'),
            recipe_id=data.get('package_recipe_id') or data.get('recipe_id'),
        )._package_dir(source.split(':', 1)[1])
        if (directory/'pointcloud.npy').is_file():
            return load_package(directory)
    path = _media_file(data['pointcloud_token'])
    marker = path.with_suffix('.units.json')
    units = json.loads(marker.read_text(encoding='utf-8-sig')) if marker.is_file() else {}
    return {'cloud': np.load(path, allow_pickle=False), 'image': None, 'config': {},
            'metadata': {**units.get('capture_metadata', {}), 'source': units.get('capture_metadata', {}).get('source', source),
                         'frame_id': path.stem, 'camera': {**units.get('capture_metadata', {}).get('camera', {}),
                                                          'pointcloud_unit': units.get('unit')}},
            'hand_eye': None, 'robot_pose': None, 'pixel_index_map': None}


@require_POST
def recompute_robot_deviation(request):
    """Re-compute robot-base deviation for a saved dual_point_evaluate RackLocationResult.

    Uses the camera-coordinate P1/P2 points already stored in result_data plus the
    currently active hand-eye calibration (T_flange_camera + T_base_flange).
    No image or point cloud is needed.
    """
    try:
        from .models import RackLocationResult
        from .rack_robot_points import workspace_context, robot_point_difference

        data = json.loads(request.body or '{}')
        result_id = int(data['result_id'])
        record = RackLocationResult.objects.get(pk=result_id)

        if record.result_data.get('source') not in ('dual_point_evaluate', 'cloud_match'):
            raise ValueError('该记录不是双交点定位结果，无法重新计算')

        stored_result = record.result_data.get('result') or {}
        if not stored_result.get('success'):
            raise ValueError('原始计算未成功，没有有效的相机坐标可以转换')

        reference_key = ('cloud_center_reference' if record.result_data.get('algorithm') in ('cloud_center', 'rivet')
                         else 'cloud_match_reference' if record.result_data.get('source') == 'cloud_match'
                         else 'dual_point_camera_reference')
        recipe = record.recipe
        reference = (recipe.roi_config or {}).get(reference_key) if recipe else None
        if not reference:
            raise ValueError('配方尚未保存标准模板，请先在工作台执行「保存为标准模板」')

        context = workspace_context(recipe)
        robot_result = robot_point_difference(stored_result, reference, context)

        fmt3 = lambda v: round(float(v), 3) if isinstance(v, (int, float)) else None
        rows = []
        if robot_result.get('success'):
            offsets = robot_result.get('offsets') or []
            standard = robot_result.get('standard') or []
            current_pts = robot_result.get('current') or []
            for i, name in enumerate(('P1', 'P2')[:len(offsets)]):
                rows.append({
                    'name': name,
                    'standard': [fmt3(v) for v in standard[i]] if i < len(standard) else None,
                    'current':  [fmt3(v) for v in current_pts[i]] if i < len(current_pts) else None,
                    'offset':   [fmt3(v) for v in offsets[i]] if i < len(offsets) else None,
                })

        return JsonResponse({
            'success': True,
            'robot_result': robot_result,
            'rows': rows,
            'calibration_name': context.get('calibration_name', ''),
        })
    except (ValueError, KeyError, TypeError) as exc:
        return error_response(exc)
    except Exception as exc:
        from .models import RackLocationResult
        if isinstance(exc, RackLocationResult.DoesNotExist):
            return error_response(ValueError('记录不存在'))
        return error_response(exc)


def _teaching_token(reference, recipe, data):
    return signing.dumps({'reference': reference, 'recipe_id': recipe.pk,
                          'recipe_version': recipe.updated_at.isoformat(),
                          'image_token': data['image_token'], 'cloud_token': data['cloud_token']},
                         salt=SALT+'-teaching', compress=True)


@require_POST
@traced
def cloud_match(request):
    """Explicit experimental registration/template actions, isolated from edge templates."""
    from .models import VisionTask
    from django.utils import timezone
    task = None
    from apps.devices.listener_logs import event
    data = {}
    try:
        from .rack_rivet import build_template
        from .rack_robot_points import evaluate_robot_points, workspace_context
        data = json.loads(request.body or '{}')
        action = data.get('action', 'evaluate')
        if action not in ('evaluate', 'save_template', 'preview_rivet'):
            raise ValueError('未知点云匹配操作')
        if action == 'evaluate':
            task = VisionTask.objects.create(task_type='RACK_LOCATING', status='RUNNING', started_at=timezone.now())
        if action != 'preview_rivet':
            event('3d', '工作台人工请求', '计算定位' if action == 'evaluate' else '保存标准模板',
                  '开始校验输入帧和配方', task_id=getattr(task, 'pk', None), recipe_id=data.get('recipe_id'))
        image_path = _signed_image(data['image_token'])
        if image_path.resolve() != _original_image(data).resolve():
            raise ValueError('原图与点云来源不一致，请重新载入')
        record = signing.loads(data['cloud_token'], salt=SALT+'-depth', max_age=3600)
        cloud_path = _cloud_path(data)
        stat = cloud_path.stat()
        if (cloud_path.resolve() != Path(record['path']).resolve() or
                stat.st_mtime_ns != record['mtime'] or stat.st_size != record['size']):
            raise ValueError('点云采集帧已变化，请重新载入')
        package = _frame_package(data)
        image = _read_image(image_path)
        if package['cloud'].shape[:2] != image.shape[:2]:
            raise ValueError('原图与点云尺寸不一致')
        recipe = RackLocationRecipe.objects.get(pk=data['recipe_id'])
        algorithm = (data.get('config') or {}).get('algorithm', 'cloud_center')
        config_key, reference_key = algorithm_keys(algorithm)
        if data.get('use_saved_config'):
            saved_config = (recipe.roi_config or {}).get(config_key)
            if not saved_config or not saved_config.get('rois'):
                raise ValueError('请先保存 ROI 配方，再开始计算')
            data['config'] = saved_config
        if action == 'preview_rivet':
            from .rack_rivet import measure
            config = data['config']
            target = data['target']
            if target not in required_targets(config):
                raise ValueError('无效铆钉编号')
            if data.get('single_roi') is True:
                from .rack_rivet import inspect_roi
                result = inspect_roi(package['cloud'], image, config, package['metadata'], target)
                return JsonResponse({'success': True, 'result': result})
            result = measure(package['cloud'], image, config, package['metadata'], preview_target=target)
            return JsonResponse({'success': True, 'result': result})
        if action == 'save_template':
            config = data['config']
            validate_config(config, image.shape)
            if data.get('use_saved_config'):
                taught = signing.loads(data.get('teach_token', ''), salt=SALT+'-teaching', max_age=3600)
                if (taught['recipe_id'] != recipe.pk or
                        taught['recipe_version'] != recipe.updated_at.isoformat() or
                        taught['image_token'] != data['image_token'] or taught['cloud_token'] != data['cloud_token'] or
                        taught['reference']['config'] != config):
                    raise ValueError('配方或采集帧已变化，请重新开始计算后保存示教点')
                reference = taught['reference']
            else:
                reference = build_template(package['cloud'], config, package['metadata'], image)
            try:
                reference['measurement']['robot_transform_context'] = workspace_context(recipe)
            except ValueError:
                pass
            with transaction.atomic():
                recipe = RackLocationRecipe.objects.select_for_update().get(pk=recipe.pk)
                if data.get('use_saved_config') and taught['recipe_version'] != recipe.updated_at.isoformat():
                    raise ValueError('配方已变化，请重新开始计算')
                recipe.roi_config = {**(recipe.roi_config or {}), reference_key: reference,
                                     config_key: config}
                recipe.layer_count = config.get('rack_layers', recipe.layer_count)
                from .rack_rivet import sync_recipe_layers
                sync_recipe_layers(recipe)
                recipe.save(update_fields=['roi_config', 'layer_count', 'updated_at'])
            result = reference['measurement']
            valid_names = [p['name'] for p in result['points'] if p.get('success')]
            event('3d', f"标准帧有效铆钉 {len(valid_names)}/{len(result['points'])}",
                  '保存铆钉标准模板', '模板已保存，未写 PLC', recipe_id=recipe.pk,
                  valid_points=valid_names, points=result['points'])
        else:
            reference = (recipe.roi_config or {}).get(reference_key)
            config = data.get('config') or (recipe.roi_config or {}).get(config_key) or {}
            from .rack_rivet import teaching_reason
            reason = teaching_reason(reference, config)
            if data.get('use_saved_config') and reason:
                validate_config(config, image.shape)
                reference = build_template(package['cloud'], config, package['metadata'], image)
                if task:
                    VisionTask.objects.filter(pk=task.pk).update(status='SUCCESS', finished_at=timezone.now())
                return JsonResponse({'success': True, 'teaching_only': True, 'result': reference['measurement'],
                    'teaching_reason': reason,
                    'reference': (recipe.roi_config or {}).get(reference_key), 'config': config,
                    'teach_token': _teaching_token(reference, recipe, data), 'plc_publish_allowed': False})
            if reference and required_targets(config) != required_targets(reference.get('config') or {}):
                raise ValueError('料架层数与标准模板不同，请重新保存点云标准模板')
            if reason:
                raise ValueError(reason)
            from .rack_cloud_service import evaluate_cloud
            from .rack_cloud_match import sensor_id as frame_sensor_id
            from django.conf import settings
            media_root = Path(settings.MEDIA_ROOT).resolve()
            history_token = str(cloud_path.resolve().relative_to(media_root)) if cloud_path.resolve().is_relative_to(media_root) else ''
            payload = evaluate_cloud(recipe, package['cloud'], package['metadata'],
                layer_no=int(data.get('layer_no') or 1), token=history_token,
                task=task, save_record=True, algorithm=algorithm, camera_image=image)
            teach_token = None
            if data.get('use_saved_config') and payload['result'].get('success'):
                clean_measurement = {
                    k: v for k, v in payload['result'].items()
                    if k not in ('delta_camera_mm', 'diagnostic_delta_camera_mm')
                }
                taught_reference = {
                    **reference,
                    'config': copy.deepcopy(config),
                    'shape': list(package['cloud'].shape),
                    'sensor_id': frame_sensor_id(package['metadata']),
                    'measurement': clean_measurement,
                    'taught_at': timezone.now().isoformat(),
                }
                teach_token = _teaching_token(taught_reference, recipe, data)
            return JsonResponse({'success': True, 'result': payload['result'], 'teach_token': teach_token,
                'reference': payload['reference'], 'robot_result': payload['robot_result'],
                'config': payload.get('recipe_config') or config, 'plc_publish_allowed': payload['plc_publish_allowed'],
                'plc_payload': payload['plc_payload'],
                'detection_only': payload.get('detection_only', False),
                'plc_partial_groups': payload.get('plc_partial_groups', False),
                'plc_note': payload.get('plc_note', ''),
                'local_only_groups': payload.get('local_only_groups', []),
                'plc_block_reason': payload.get('plc_block_reason', ''),
                'is_success': payload['is_success'], 'failure_reason': payload['error_message'],
                'error_message': payload['error_message'], 'error_code': payload['error_code'],
                'result_id': payload['result_id'], 'task_id': payload['task_id']})
        robot = evaluate_robot_points(result, reference, recipe) if result['success'] else None
        # Experimental results stay separate from legacy edge-result history.
        return JsonResponse({'success': True, 'result': result,
            'reference': {'measurement': reference['measurement']}, 'robot_result': robot,
            'config': reference['config'], 'plc_publish_allowed': False})
    except Exception as exc:
        event('3d', str(exc) or type(exc).__name__, '处理工作台铆钉请求', '请求失败，未写 PLC',
              level='ERROR', task_id=getattr(task, 'pk', None), recipe_id=data.get('recipe_id') if isinstance(data, dict) else None)
        if task:
            message = f'点云计算失败：{str(exc) or type(exc).__name__}'
            VisionTask.objects.filter(pk=task.pk).update(status='FAILED', error_message=message, finished_at=timezone.now())
        return error_response(exc)
