"""Page-scoped PLC/camera handshake with a cross-process ownership lease."""
import errno
import json
import math
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from django.conf import settings

from .plc_db100 import (
    POSITION_FAILURE_OFFSET,
    PLC_SCAN_INTERVAL,
    normalize_rack_slot,
    position_z_values,
    rack_z_point_names,
)
from .log_context import traced

_init_lock = threading.Lock()
_LOCK_CONTENTION_ERRNOS = tuple(
    code for code in (
        getattr(errno, 'EACCES', None),
        getattr(errno, 'EAGAIN', None),
        getattr(errno, 'EDEADLK', None),
        getattr(errno, 'EWOULDBLOCK', None),
    ) if code is not None
)


class DebugBusy(RuntimeError):
    pass


def active(state):
    return (state.get('foam_manual', False) or state.get('expires', 0) > time.time()
            or any(active(session) for session in state.get('sessions', {}).values()))


@contextmanager
def ownership(mode=None, *, scan=False, stopping=False, wait_timeout=0):
    # One byte remains locked even when the JSON payload is rewritten.
    path = Path(getattr(settings, 'DATA_DIR', settings.BASE_DIR)) / 'logs' / 'plc_debug_ownership.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    with _init_lock:
        if not path.exists() or path.stat().st_size == 0:
            try:
                fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    os.write(fd, b' {}')
                finally:
                    os.close(fd)
            except FileExistsError:
                with path.open('a+b') as initial:
                    if initial.tell() == 0:
                        initial.write(b' {}')
    with path.open('r+b', buffering=0) as handle:
        deadline = time.monotonic() + max(0.0, float(wait_timeout or 0.0))
        while True:
            try:
                handle.seek(0)
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in _LOCK_CONTENTION_ERRNOS:
                    raise
                if time.monotonic() >= deadline:
                    raise DebugBusy('PLC 操作正在执行，请稍后重试') from exc
                time.sleep(0.01)
        try:
            handle.seek(1)
            state = json.loads(handle.read() or b'{}')

            def save():
                handle.seek(1)
                handle.write(json.dumps(state, ensure_ascii=False).encode('utf-8'))
                handle.truncate()
                handle.flush()
                os.fsync(handle.fileno())

            # Background sampling already enforces the read interval.
            scanning = mode is not None
            if scanning:
                previous = state.get('_scan_finished_at', 0)
                elapsed = time.monotonic() - previous
                if previous and 0 <= elapsed < PLC_SCAN_INTERVAL:
                    time.sleep(PLC_SCAN_INTERVAL - elapsed)

            if mode is None:
                try:
                    yield state, save
                finally:
                    if scanning:
                        state['_scan_finished_at'] = time.monotonic()
                        save()
            else:
                if state.get('foam_manual') and not stopping:
                    raise ValueError('2D 手动连续调试中，请先退出调试并恢复自动')
                # Preserve leases created before the two-channel format was introduced.
                if 'sessions' not in state:
                    previous = dict(state)
                    state.clear()
                    if '_scan_finished_at' in previous:
                        state['_scan_finished_at'] = previous.pop('_scan_finished_at')
                    state['sessions'] = ({previous.get('mode', 'position'): previous}
                                         if previous.get('token') else {})
                sessions = state['sessions']
                if not stopping and any(name != mode and active(other)
                       for name, other in sessions.items()):
                    raise ValueError('已有其他工序正在轮询，请先停止该工序，再启动当前工序')
                session = sessions.setdefault(mode, {})
                waiting = [other for name, other in sessions.items()
                           if name != mode and active(other)]
                last_saved = time.monotonic()

                def save_session():
                    nonlocal last_saved
                    now = time.monotonic()
                    # The other channel cannot renew while this PLC lock is held.
                    for other in waiting:
                        if 'expires' in other:
                            other['expires'] += now - last_saved
                    last_saved = now
                    save()

                try:
                    yield session, save_session
                finally:
                    state['_scan_finished_at'] = time.monotonic()
                    save_session()
        finally:
            handle.seek(0)
            if os.name == 'nt':
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def _extract_local_xyz(result):
    local = {}
    for axis in ('x', 'y', 'z', 'x2', 'y2', 'z2', 'x3', 'y3', 'z3', 'x4', 'y4', 'z4'):
        key = f'compensation_{axis}'
        if key in result and result[key] is not None:
            local[axis] = float(result[key])
    for axis in ('x', 'y', 'z', 'x2', 'y2', 'z2'):
        local.setdefault(axis, 0.0)
    return local


def step(state, plc, capture, save=lambda: None):
    """Compute once per input high and overwrite only the target rack's Z[0..4] REAL results."""
    rack_slot = normalize_rack_slot(state.get('rack_slot') or 1)
    trigger_point = 'position_trigger_2' if rack_slot == 2 else 'position_trigger'
    z_names = rack_z_point_names(rack_slot)
    trigger = plc.read_point(trigger_point)
    state['rack_slot'] = rack_slot
    state['trigger'] = trigger
    phase = state['phase']
    if phase == 'ARMING':
        if not trigger:
            state.update(phase='WAIT_TRIGGER', message=f'等待 PLC 料架{rack_slot} 3D 触发')
        return
    if phase in ('WAIT_ACK', 'WAIT_RESET'):
        if not trigger:
            state.pop('trace_id', None)
            state.update(phase='WAIT_TRIGGER', message='等待下一次触发')
            save()
        return
    if phase not in ('CAPTURING', 'WRITE_PENDING') and not trigger:
        return
    from .log_context import trace_scope, ensure_trace
    with trace_scope(ensure_trace(state)):
        if phase == 'CAPTURING':
            # A previous request died after consuming the trigger. Never capture it twice.
            state['pending_result'] = {
                'ok': False, 'error': '上次采集被中断，回写失败结果',
                'z_values': dict.fromkeys(z_names, POSITION_FAILURE_OFFSET),
                'local_values': None,
            }
        elif phase != 'WRITE_PENDING':
            state.update(phase='CAPTURING', message=f'正在采集点云并计算料架{rack_slot}层高视觉补偿',
                         error='', values=None, z_values=None, result_id=None, done=False, ok=False, capture_done=False)
            save()
            try:

                def captured():
                    state['capture_done'] = True
                    save()

                result = capture(state['recipe_id'], state['layer_no'], on_captured=captured, rack_slot=rack_slot)
                state['result_id'] = result.get('result_id')
                if result.get('detection_only'):
                    state.update(phase='WAIT_ACK', ok=bool(result.get('is_success')), done=True,
                                 error=result.get('error_message', ''), values=None, z_values=None,
                                 count=state.get('count', 0) + 1,
                                 message='本机检测完成：' + ('OK' if result.get('is_success') else 'NG') + '；未写入 PLC')
                    save()
                    return
                if not result.get('is_success'):
                    raise ValueError(result.get('error_message') or '3D 定位失败')
                from .trajectory import compose
                z_values = compose(result, rack_slot=rack_slot)
                pending = {
                    'ok': True,
                    'error': '',
                    'z_values': z_values,
                    'local_values': _extract_local_xyz(result),
                }
            except Exception as exc:
                pending = {
                    'ok': False,
                    'error': str(exc),
                    'z_values': dict.fromkeys(z_names, POSITION_FAILURE_OFFSET),
                    'local_values': None,
                }
            state['pending_result'] = pending
        state['phase'] = 'WRITE_PENDING'
        save()
        pending = state['pending_result']
        from .listener_logs import event
        audit = dict(
            result_id=state.get('result_id'),
            recipe_id=state.get('recipe_id'),
            rack_slot=rack_slot,
            z_values=pending['z_values'],
            values=pending.get('local_values'),
        )
        if not state.get('write_audit_started'):
            event('plc', '调试定位计算完成' if pending['ok'] else pending['error'],
                  f'写入料架{rack_slot}层高补偿 Z_{rack_slot}[0..4]' if pending['ok'] else f'写入料架{rack_slot}失败值 0',
                  '开始写入并回读校验', level='INFO' if pending['ok'] else 'ERROR',
                  reason=pending['error'], event_code='plc.write_started', **audit)
            state['write_audit_started'] = True

        def verified(name, value):
            plc.write_point(name, value)
            actual = plc.read_point(name)
            if actual != value:
                raise ValueError(f'{name} 写后回读不一致：期望值={value}，实际值={actual}')

        try:
            for name, value in pending['z_values'].items():
                verified(name, value)
        except Exception as exc:
            if state.get('write_audit_error') != str(exc):
                event('plc', str(exc), '处理定位调试回写', '未完整回写；保留结果，下一轮只重试回写，不重复拍照', level='ERROR', event_code='plc.write_retry', **audit)
                state['write_audit_error'] = str(exc)
            state.update(done=False, ok=False, error=f"{pending['error']}；PLC回写失败：{exc}".lstrip('；'),
                         message='结果尚未完整回写，将重试回写，不重复拍照')
            save()
            return
        event('plc', f'料架{rack_slot} Z_{rack_slot}[0..4] 写后回读一致', '完成定位调试回写',
              f'料架{rack_slot} Z 补偿已写入，等待触发复位' if pending['ok'] else f'定位失败，料架{rack_slot} Z_{rack_slot}[0..4] 已清零并回读确认',
              level='INFO' if pending['ok'] else 'ERROR', reason=pending['error'],
              event_code='plc.write_verified', **audit)
        state.pop('write_audit_started', None)
        state.pop('write_audit_error', None)
        state.update(phase='WAIT_ACK', values=pending.get('local_values'), z_values=pending['z_values'],
                     ok=pending['ok'], done=True,
                     error=pending['error'], count=state.get('count', 0) + 1,
                     completed_at=time.strftime('%Y-%m-%d %H:%M:%S'),
                     message=(f'料架{rack_slot} Z 补偿已覆盖写入，等待触发复位' if pending['ok'] else
                              f'定位失败，料架{rack_slot} Z_{rack_slot}[0..4] 已覆盖写入 0'))
        state.pop('pending_result', None)
        save()


@traced
def capture_position(recipe_id, layer_no, *, on_captured=None, captured_payload=None, is_production=False, task=None, recipe_error=None, rack_slot=None):
    from apps.vision.models import VisionTask
    from django.utils import timezone
    task = task or VisionTask.objects.create(task_type='RACK_LOCATING', status='RUNNING',
                                     started_at=timezone.now(), is_production=is_production)
    try:
        result = _capture_position(recipe_id, layer_no, on_captured=on_captured, task=task,
                                   captured_payload=captured_payload, recipe_error=recipe_error, rack_slot=rack_slot)
        if not result.get('is_success'):
            task.status = 'FAILED'
            task.error_message = result.get('error_message') or '3D 定位失败'
        elif task.status == 'RUNNING':
            task.status = 'SUCCESS'
        return result
    except Exception as exc:
        task.status = 'FAILED'
        task.error_message = str(exc)
        raise
    finally:
        if not task.job_id:
            task.finished_at = timezone.now()
            task.save(update_fields=['status', 'error_message', 'finished_at', 'updated_at'])


def _capture_position(recipe_id, layer_no, *, on_captured=None, task=None, captured_payload=None, recipe_error=None, rack_slot=None):
    from apps.vision.models import RackLocationRecipe
    from .listener_logs import record
    record('3d', f'自动采集：检查配方 ID={recipe_id}，层号={layer_no}')
    recipe = None
    error = recipe_error
    if recipe_id:
        try:
            recipe = RackLocationRecipe.objects.get(pk=recipe_id, enabled=True)
        except RackLocationRecipe.DoesNotExist:
            if not error:
                error = f'3D 定位配方不存在或已禁用（ID={recipe_id}）'
        except (ValueError, TypeError) as exc:
            if not error:
                error = f'3D 定位配方参数无效：{exc}'
    elif not error:
        error = '未选择有效的 3D 定位配方'
    if not error and recipe is not None:
        try:
            valid_layer = isinstance(layer_no, int) and not isinstance(layer_no, bool) and 1 <= layer_no <= recipe.layer_count
        except (TypeError, ValueError):
            valid_layer = False
        if not valid_layer:
            error = '当前层号超出配方范围'
    from apps.vision.rack_location import Rack3DLocator, RackLocationService
    capture_recipe_id = recipe_id if (recipe is not None and not error) else None
    capture_layer = layer_no if (isinstance(layer_no, int) and not isinstance(layer_no, bool) and layer_no >= 1) else 1
    if error:
        record('3d', f'自动采集：配方异常（{error}），仍{"复用已采集帧" if captured_payload is not None else "调用 RVC 相机拍照"}并判定 NG')
    else:
        record('3d', f'自动采集：{"复用已采集帧" if captured_payload is not None else "开始调用 RVC 相机"}，配方 ID={recipe_id}')
    try:
        captured = captured_payload if captured_payload is not None else Rack3DLocator().capture(recipe_id=capture_recipe_id, layer_no=capture_layer)
    except Exception as exc:
        record('3d', f'[报警] 自动相机采集失败：{exc}')
        raise
    record('3d', f'自动采集完成：点云={captured.get("pointcloud_token", "")}')
    # Save the acquired previews before PLC feedback or calculation can fail.
    token = captured.get('pointcloud_token', '')
    service = RackLocationService()

    def archive_failure(message):
        from apps.vision.rack_cloud_service import archive_history
        if task is not None and task.job_id:
            from apps.vision.archive_queue import enqueue
            enqueue(task, {'task_id': task.pk, 'is_success': False, 'error_message': message})
            return
        if task is None or not token or not (Path(settings.MEDIA_ROOT) / token).is_file():
            return
        cloud = service._load_workbench_pointcloud(token)
        original = task.images.filter(image_type='ORIGINAL').first()
        archive_history(task, recipe, capture_layer, cloud, service._frame_metadata(token, cloud),
                        {'task_id': task.pk, 'is_success': False, 'error_message': message},
                        original.file.path if original else None)

    if error:
        if task is not None:
            try:
                _attach_capture_images(task, captured, recipe=recipe, mark_ng=True)
            except Exception as img_exc:
                record('3d', f'[报警] 附加 NG 采集画面失败：{img_exc}')
        if on_captured is not None:
            on_captured()
        message = f'3D 相机已完成拍照，判定 NG：{error}'
        try:
            archive_failure(message)
        except Exception as archive_exc:
            record('3d', f'[报警] NG 历史归档失败：{archive_exc}')
        return {'is_success': False, 'error_message': message}

    try:
        has_ref = isinstance(recipe.roi_config, dict) and bool(recipe.roi_config.get('cloud_center_reference'))
        if task is not None:
            _attach_capture_images(task, captured, recipe=None if has_ref else recipe, mark_ng=not has_ref)
        if on_captured is not None:
            on_captured()
        if has_ref:
            record('3d', '自动采集：开始定位计算')
            result = service.calculate_workbench(
                token=token, recipe_id=recipe_id, layer_no=layer_no, save_record=True, task=task,
                acquired=captured.get("_acquired"), rack_slot=rack_slot,
            )
            converted = dual_group_position(result, recipe)
            if result.get('detection_only'):
                converted.update(detection_only=True, plc_publish_allowed=False)
            else:
                converted['plc_publish_allowed'] = bool(converted.get('is_success'))
            return converted
    except Exception as exc:
        from apps.vision.models import RackLocationResult
        if task and not RackLocationResult.objects.filter(vision_task=task).exists():
            archive_failure(str(exc))
        raise
    message = '相机已采集，但配方未保存点云标准模板，无法定位计算'
    archive_failure(message)
    return {'is_success': False, 'error_message': message}


def _attach_capture_images(task, captured, *, recipe=None, mark_ng=False):
    """Link already persisted camera frames even when later processing fails."""
    from urllib.parse import urlsplit, unquote
    from apps.vision.models import VisionImage
    from django.utils import timezone
    root = Path(settings.MEDIA_ROOT).resolve()
    prefix = urlsplit(settings.MEDIA_URL).path
    for kind, key in (('DEPTH', 'pointcloud_preview_url'), ('ORIGINAL', 'raw_rgb_image_url')):
        url = captured.get(key)
        if not url:
            continue
        parsed = urlsplit(url)
        if parsed.netloc or not parsed.path.startswith(prefix):
            continue
        relative = unquote(parsed.path[len(prefix):])
        path = (root / relative).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            continue
        VisionImage.objects.create(vision_task=task, image_type=kind, file=relative,
                                   width=captured.get('image_width', 0),
                                   height=captured.get('image_height', 0), captured_at=timezone.now())
        if kind == 'ORIGINAL' and (recipe is not None or mark_ng):
            import cv2
            import numpy as np
            from django.core.files.base import ContentFile
            from apps.vision.rack_cloud_service import annotate_camera_rois
            image = cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)
            if image is None:
                raise ValueError('已采集的 2D 原图无法读取')
            annotated = image.copy()
            if recipe is not None:
                roi_cfg = getattr(recipe, 'roi_config', None)
                config = (roi_cfg.get('cloud_center_config') if isinstance(roi_cfg, dict) else None) or {}
                if isinstance(config, dict) and config:
                    try:
                        annotated = annotate_camera_rois(image, config)
                    except (ValueError, TypeError, KeyError, ZeroDivisionError, OverflowError):
                        annotated = image.copy()
            if mark_ng:
                cv2.putText(annotated, 'NG', (12, 28), cv2.FONT_HERSHEY_SIMPLEX, .8, (0, 0, 255), 2)
            ok, encoded = cv2.imencode('.png', annotated)
            if not ok:
                raise ValueError('2D ROI 标注图保存失败')
            item = VisionImage(vision_task=task, image_type='RESULT', width=image.shape[1],
                               height=image.shape[0], captured_at=timezone.now())
            item.file.save(f'task_{task.pk}_capture_roi.png', ContentFile(encoded.tobytes()), save=True)



def dual_group_position(result, recipe, *, detection_only=False):
    """Map robot-base translations to local XYZ groups and PLC Z[0..4] (mm)."""
    try:
        if not result.get('locate_ok'):
            raise ValueError(result.get('error_message') or '3D 定位失败')
        # Legacy publication flags describe experimental measurements, not PLC
        # readiness. Validate the actual calibration and compensation instead.
        robot = result.get('robot_result')
        if robot is not None and not robot.get('success'):
            raise ValueError(robot.get('errorMessage') or '机器人坐标转换失败，请检查手眼标定')
        if result.get('source') == 'cloud_match' and not robot:
            raise ValueError('缺少机器人坐标转换结果，请检查手眼标定')
        groups = result.get('robot_groups') or {}
        config = (getattr(recipe, 'roi_config', {}) or {}).get('cloud_center_config') or {}
        if result.get('algorithm') == 'rivet':
            from apps.vision.rack_cloud_roi import required_targets
            from apps.vision.rack_rivet import recipe_summary
            summary = recipe_summary(recipe)
            if not summary['ready']:
                raise ValueError('；'.join(summary['issues']))
            reference = (recipe.roi_config or {}).get('cloud_center_reference')
            if result.get('recipe_config') != config or result.get('reference') != reference:
                raise ValueError('配方 ROI 或铆钉模板已变化，请重新检测后发送差值')
            measured = result.get('result') or {}
            names = [target.split('_')[0] for target in required_targets(config)]
            if not measured.get('success') or [p.get('name') for p in measured.get('points', [])] != names:
                raise ValueError('铆钉测量点与所选料架不一致')
        layers = config.get('rack_layers', getattr(recipe, 'layer_count', 3 if 'B' in groups else 2))
        if layers not in (2, 3, 4, 5):
            layers = 3 if 'B' in groups else 2
        group_specs = (('A', '', 1), ('B', '2', 2), ('C', '3', 3), ('D', '4', 4))
        active_specs = group_specs[:max(1, layers - 1)]
        values = {}
        z_compensations = [0.0, 0.0, 0.0, 0.0, 0.0]
        written_groups = []
        if layers in (4, 5) and len([n for n, _, _ in active_specs if groups.get(n)]) < 2:
            raise ValueError(f'{"四" if layers == 4 else "五"}层料架至少需要两组有效机器人补偿')
        for name, suffix, z_index in active_specs:
            group = (result.get('robot_groups') or {}).get(name)
            if layers in (4, 5) and not group:
                if name in ('A', 'B'):
                    values.update({f'compensation_{axis}{suffix}': 0.0 for axis in 'xyz'})
                continue
            if not group:
                raise ValueError(f'缺少{name}组机器人补偿，请保存双组标准及手眼标定')
            if group.get('coordinate_system') != 'robot_base':
                raise ValueError(f'{name}组补偿不是机器人基坐标，禁止回写')
            for axis in 'xyz':
                value = float(group['translation_mm'][axis])
                limit = float(getattr(recipe, f'max_offset_{axis}'))
                if not math.isfinite(value) or not math.isfinite(limit) or abs(value) > limit:
                    raise ValueError(f'{name}组 Δ{axis.upper()} 超出配方限值或数值无效（实际 {value:.3f} mm，限值 ±{limit:.3f} mm）')
                values[f'compensation_{axis}{suffix}'] = value
            rz = float(group['rotation_deg']['rz'])
            if not math.isfinite(rz):
                raise ValueError(f'{name}组 Rz 数值无效')
            z_compensations[z_index] = values[f'compensation_z{suffix}']
            written_groups.append(name)
        if layers == 2:
            values.update({f'compensation_{axis}2': 0.0 for axis in 'xyz'})
        group_label = '+'.join(name for name, _, _ in active_specs)
        plc_label = '+'.join(written_groups) if written_groups else 'NONE'
        return {'result_id': result.get('result_id'), 'is_success': True,
                'error_message': '', 'compensation_group': group_label,
                'plc_groups': plc_label, 'plc_written_groups': written_groups,
                'trajectory_rack_type': f'{layers}LayerRack',
                'plc_omitted_groups': [], 'z_compensations': z_compensations, **values}
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        return {'result_id': result.get('result_id'), 'is_success': False,
                'error_message': str(exc), 'compensation_group': 'A+B'}


# Compatibility for callers using the previous helper name.
first_group_position = dual_group_position
