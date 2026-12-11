"""DB2-driven packing station orchestration.

No PLC protocol details or vision algorithms live here. The service coordinates
existing production/MES/vision/alarm services and persists every handshake phase.
"""
from __future__ import annotations

from decimal import Decimal
import logging

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.alarms.services import AlarmService
from apps.core.constants import (
    AlarmLevel, AlarmSource, DeviceType, EventSource,
    STATE_STAGE_MAP, Stage, WorkflowState,
)
from apps.devices.plc_db100 import POINTS_BY_NAME, ACTIVE_OUTPUT_NAMES, get_db_number, get_points_by_name
from apps.devices.models import Device
from apps.devices.services import DeviceService, get_plc_adapter
from apps.mes.services import MesService
from apps.production.services import ProductionService
from apps.vision.services import FoamRecipeConfigurationError, VisionService

from apps.devices.listener_logs import record, CATEGORIES, event
from apps.devices.log_context import trace_scope, ensure_trace, submit_traced, traced

from .models import StationCycle, StationPhase, WorkflowEvent, WorkflowInstance
from apps.mes.remote_client import RemoteMesClient, RemotePending


from threading import BoundedSemaphore
_position_slots = BoundedSemaphore(2)


class StationStepError(RuntimeError):
    def __init__(self, message, source=AlarmSource.WORKFLOW):
        super().__init__(message)
        self.source = source


class ExistingVisionGateway:
    """Thin integration adapter around the existing vision modules."""

    def __init__(self, service=None):
        self.service = service or VisionService()
        self.simulated = False

    @staticmethod
    def _rack_mes_error_reason(rack_slot=None, *, cycle=None, cycle_id=None):
        from apps.vision.models import PlcVisionDefaults
        from apps.vision.plc_defaults import validate_slot
        slot = rack_slot
        if slot is None:
            defaults = PlcVisionDefaults.objects.filter(pk=1).first()
            slot = defaults.active_rack_slot if defaults else 1
        try:
            slot = validate_slot(slot)
        except ValueError:
            return None
        target_cycle = cycle
        if target_cycle is None and cycle_id is not None:
            target_cycle = StationCycle.objects.filter(pk=cycle_id).first()
        if target_cycle is None:
            target_cycle = StationCycle.objects.order_by('-created_at').first()
        io_state = getattr(target_cycle, 'io_state', None)
        if not isinstance(io_state, dict):
            return None
        info = (io_state.get('rack_mes_errors') or {}).get(str(slot))
        if not isinstance(info, dict):
            return None
        rack_code = str(info.get('rack_code') or '').strip()
        prefix = f'料框{slot}（{rack_code}）' if rack_code else f'料框{slot}'
        if info.get('pending'):
            return f'{prefix}MES 查询尚未返回，暂不进行 3D 定位计算'
        err = str(info.get('error') or 'MES 未查到有效料框信息').strip()
        return f'{prefix}MES 查询失败（{err}），不进行 3D 定位计算'

    @staticmethod
    def _resolve_position_recipe(rack_slot=None, *, cycle=None, cycle_id=None):
        """Resolve and validate the automatic 3D recipe without blocking camera capture."""
        from apps.vision.plc_defaults import get_default_recipe
        from apps.vision.recipe_readiness import validate_automatic_recipe
        try:
            recipe = get_default_recipe('rack', rack_slot=rack_slot)
        except Exception as exc:
            mes_reason = ExistingVisionGateway._rack_mes_error_reason(
                rack_slot, cycle=cycle, cycle_id=cycle_id,
            )
            return None, mes_reason or str(exc)
        try:
            validate_automatic_recipe(recipe, rack_slot=rack_slot)
        except Exception as exc:
            return recipe, str(exc)
        return recipe, None

    @staticmethod
    def _extract_position_values(result):
        values = {
            axis: float(result[f'compensation_{axis}'])
            for axis in ('x', 'y', 'z', 'x2', 'y2', 'z2', 'x3', 'y3', 'z3', 'x4', 'y4', 'z4')
            if f'compensation_{axis}' in result and result[f'compensation_{axis}'] is not None
        }
        for axis in ('x', 'y', 'z', 'x2', 'y2', 'z2'):
            values.setdefault(axis, 0.0)
        if 'z_compensations' in result and result['z_compensations'] is not None:
            values['z_compensations'] = [float(v) for v in result['z_compensations']]
        values['trajectory_rack_type'] = result.get('trajectory_rack_type')
        if result.get('trajectory_height_recipe'):
            values.update(trajectory_height_recipe=True, trajectory_db=result['trajectory_db'],
                          trajectory_rack_slot=result.get('trajectory_rack_slot', 1),
                          fallback_used=result.get('fallback_used', False),
                          fallback_source=result.get('fallback_source'))
        return values

    def calculate_position_offsets(self, cycle, *, on_captured=None):
        if self.simulated:
            if on_captured is not None:
                on_captured()
            return {
                **{axis: 0.0 for axis in ('x', 'y', 'z', 'x2', 'y2', 'z2')},
                'z_compensations': [0.0, 0.0, 0.0, 0.0, 0.0],
            }

        from apps.devices.plc_position_debug import capture_position

        rack_slot = (getattr(cycle, 'io_state', {}).get('pending') or {}).get('data', {}).get('rack_slot')
        recipe, recipe_error = self._resolve_position_recipe(rack_slot, cycle=cycle)
        try:
            if recipe is not None and not recipe_error:
                result = capture_position(recipe.id, recipe.layer_no, on_captured=on_captured, is_production=True, rack_slot=rack_slot)
            else:
                result = capture_position(
                    getattr(recipe, 'id', None),
                    getattr(recipe, 'layer_no', 1) or 1,
                    on_captured=on_captured,
                    is_production=True,
                    recipe_error=recipe_error,
                    rack_slot=rack_slot,
                )
        except StationStepError:
            raise
        except Exception as exc:
            raise StationStepError(str(exc), AlarmSource.VISION) from exc
        if result.get('detection_only'):
            return result
        if not result.get('is_success'):
            raise StationStepError(
                result.get('error_message') or '3D 定位失败',
                AlarmSource.RECIPE if recipe_error else AlarmSource.VISION,
            )
        return self._extract_position_values(result)

    def _submit_capture(self, channel, capture):
        from concurrent.futures import Future, ThreadPoolExecutor
        from django.db import close_old_connections
        executors = self.__dict__.setdefault('_capture_executors', {})
        if channel not in executors:
            executors[channel] = ThreadPoolExecutor(max_workers=1, thread_name_prefix=channel + '-capture')
        result = Future()

        def completed(future):
            try:
                result.set_result(future.result())
            except Exception as exc:
                result.set_exception(exc)

        def run():
            close_old_connections()
            try:
                capture().add_done_callback(completed)
            except Exception as exc:
                result.set_exception(exc)
            finally:
                close_old_connections()
        submit_traced(executors[channel], run)
        return result

    @traced
    def submit_position(self, correlation=None):
        from concurrent.futures import Future
        from . import station_service
        from apps.vision.task_lifecycle import new_task, fail
        correlation = dict(correlation or {})
        import uuid
        task = new_task(correlation.get('job_id') or uuid.uuid4().hex)
        recipe, recipe_error = self._resolve_position_recipe(
            correlation.get('rack_slot'),
            cycle_id=correlation.get('cycle_id'),
        )
        try:
            # One capture plus one calculation may be in flight. Keep the slot
            # until the actual worker exits, including after logical timeout.
            from apps.vision.archive_queue import reserve
            reserve(task)
            gate = station_service._position_slots
            if not gate.acquire(blocking=False):
                raise StationStepError('3D 相机忙碌或前次任务尚未退出，请待恢复后重新触发', AlarmSource.VISION)
        except Exception as exc:
            fail(task, exc)
            from apps.vision.archive_queue import abandon_empty
            abandon_empty(task)
            future = Future()
            future.set_exception(exc)
            return future
        try:
            future = self._submit_capture(
                '3d',
                lambda: self._capture_position_job(correlation, task, recipe, recipe_error=recipe_error),
            )
        except Exception as exc:
            # Submission can fail before a Future exists (e.g. executor shutdown).
            # No completion callback will run, so release both reservations here.
            try:
                fail(task, exc)
            finally:
                try:
                    from apps.vision.archive_queue import abandon_empty
                    abandon_empty(task)
                finally:
                    gate.release()
            raise
        def completed(done):
            from django.db import close_old_connections
            try:
                done.result()
            except Exception as exc:
                fail(task, exc)
            finally:
                from apps.vision.archive_queue import abandon_empty
                try:
                    abandon_empty(task)
                finally:
                    close_old_connections()
                    gate.release()
        future.add_done_callback(completed)
        return future

    def _capture_position_job(self, correlation, task, recipe, *, recipe_error=None):
        from concurrent.futures import ThreadPoolExecutor
        from django.db import close_old_connections
        from apps.vision.rack_location import Rack3DLocator
        from apps.devices.plc_position_debug import capture_position
        from apps.vision.task_lifecycle import stage, check, active, fail
        audit = dict(correlation, task_id=task.pk)
        stage(task, 'CAPTURING')
        locator = Rack3DLocator()
        recipe_id = getattr(recipe, 'pk', None) if recipe is not None else None
        if recipe_error:
            event('3d', f'配方异常但仍执行拍照：{recipe_error}', '启动 3D 相机采集（完成后判定 NG）', '开始采集',
                  level='WARN', event_code='vision.capture_started', recipe_id=recipe_id, **audit)
        else:
            event('3d', '配方与标定预检通过', '启动 3D 相机采集', '开始采集',
                  event_code='vision.capture_started', recipe_id=recipe_id, **audit)
        from time import perf_counter
        started = perf_counter()
        acquire_recipe_id = recipe_id if (recipe_id is not None and not recipe_error) else None
        acquired = locator.acquire_workbench(recipe_id=acquire_recipe_id)
        event('3d', '采集及文件读取完成', '记录分阶段耗时', '已返回当前帧',
              event_code='vision.capture_timing', total_ms=round((perf_counter()-started)*1000,2),
              timings_ms=acquired.get('metadata', {}).get('capture_timings_ms', {}), **audit)
        check(task)
        event('3d', '相机采集完成', '进入计算队列' if not recipe_error else '保存画面并输出 NG', '采集成功',
              event_code='vision.capture_completed', **audit)
        stage(task, 'QUEUED')
        if not hasattr(self, '_position_executor'):
            self._position_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='3d-calculate')
        def calculate():
            close_old_connections()
            try:
                stage(task, 'CALCULATING')
                saving = perf_counter()
                payload = locator.persist_workbench(acquired)
                event('3d', '当前帧持久化完成', '记录点云与预览保存耗时', '可恢复',
                      event_code='vision.frame_save_timing', elapsed_ms=round((perf_counter()-saving)*1000,2), **audit)
                from apps.vision.archive_queue import prepare, enqueue
                prepared = False
                try:
                    prepare(task, recipe, payload, acquired.get('metadata') or {})
                    prepared = True
                except Exception as archive_exc:
                    if not recipe_error:
                        raise
                    event('3d', str(archive_exc), '准备 NG 历史归档失败', '继续完成 NG 输出，不影响拍照结果',
                          level='WARN', event_code='vision.archive_failed', **audit)
                payload['_acquired'] = acquired
                check(task)
                if recipe_error:
                    from apps.devices.plc_position_debug import _attach_capture_images
                    try:
                        _attach_capture_images(task, payload, recipe=recipe, mark_ng=True)
                    except Exception as img_exc:
                        event('3d', str(img_exc), '附加 NG 采集画面失败', '继续完成 NG 输出',
                              level='WARN', event_code='vision.image_attach_failed', **audit)
                    message = f'3D 相机已完成拍照，判定 NG：{recipe_error}'
                    if prepared:
                        try:
                            enqueue(task, {'task_id': task.pk, 'is_success': False, 'error_message': message})
                        except Exception:
                            pass
                    raise StationStepError(message, AlarmSource.RECIPE)
                result = capture_position(recipe.pk, recipe.layer_no, captured_payload=payload,
                                          is_production=True, task=task, rack_slot=correlation.get('rack_slot'))
                check(task)
                if result.get('detection_only'):
                    if not active(task).update(
                            status='SUCCESS' if result.get('is_success') else 'FAILED',
                            error_message=result.get('error_message', ''), stage='COMPLETED',
                            finished_at=timezone.now(), updated_at=timezone.now()):
                        raise StationStepError('任务已失效，拒绝迟到结果', AlarmSource.VISION)
                    return result
                if not result.get('is_success'):
                    raise StationStepError(result.get('error_message') or '3D 定位失败', AlarmSource.VISION)
                values = self._extract_position_values(result)
                if not active(task).update(status='SUCCESS', stage='COMPLETED', finished_at=timezone.now(), updated_at=timezone.now()):
                    raise StationStepError('任务已失效，拒绝迟到结果', AlarmSource.VISION)
                return values
            except Exception as exc:
                fail(task, exc)
                raise
            finally:
                event('3d', '计算线程退出', '释放任务资源', '已退出', event_code='vision.worker_exit', **audit)
                close_old_connections()
        return submit_traced(self._position_executor, calculate)

    def submit_foam(self, cycle):
        # Snapshot ownership before the cycle advances to another product/rack.
        product, rack, position = cycle.product, cycle.rack, cycle.loaded_quantity

        def capture():
            from concurrent.futures import ThreadPoolExecutor
            from django.db import close_old_connections
            from apps.core.constants import VisionTaskType
            from apps.devices.services import get_device_adapter
            from apps.vision.plc_defaults import get_default_recipe
            import shutil
            import uuid
            from pathlib import Path
            recipe_id = get_default_recipe('foam').pk
            adapter = self.service.camera_adapter or get_device_adapter(device_type=DeviceType.INSPECT_CAMERA)
            from apps.devices.adapters.camera import CameraAdapter
            record('2d', f'因 PLC 泡棉检测触发，开始 2D 相机拍照，配方 #{recipe_id}')
            raw_frame = None
            if isinstance(adapter, CameraAdapter):
                raw_frame = adapter.acquire_frame('CAM-INSPECT-FOAM-01', VisionTaskType.FOAM_INSPECTION)
                target = None
            else:
                captured = adapter.capture('CAM-INSPECT-FOAM-01', VisionTaskType.FOAM_INSPECTION)
                source = captured.get('image_path')
                if not source:
                    raise StationStepError('2D 相机未返回图像', AlarmSource.VISION)
                source = Path(source)
                target = source.with_name(source.stem + '_' + uuid.uuid4().hex + source.suffix)
                shutil.copy2(source, target)
            record('2d', '2D 相机采集完成，图像进入后台泡棉计算队列')
            if not hasattr(self, '_foam_executor'):
                self._foam_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='2d-calculate')

            def calculate():
                close_old_connections()
                try:
                    record('2d', '因 2D 图像采集完成，开始泡棉检测计算')
                    image_path = adapter.persist_frame(raw_frame) if raw_frame is not None else str(target)
                    result = self.service.inspect_foam(
                        product, rack, position_index=position, use_camera=True, use_recipe=True,
                        recipe_id=recipe_id, captured_image_path=image_path, require_ready_recipe=True,
                        is_production=not self.simulated)
                    from apps.devices.listener_logs import event
                    event('2d', '泡棉检测计算完成', '判定检测结果',
                          'OK' if result.is_passed else 'NG：' + result.failure_reason,
                          level='INFO' if result.is_passed else 'ERROR', event_code='vision.foam_result',
                          task_id=result.vision_task_id, result_id=result.pk,
                          reason='' if result.is_passed else result.failure_reason)
                    return bool(result.is_passed)
                finally:
                    close_old_connections()
            return self._foam_executor.submit(calculate)
        return self._submit_capture('2d', capture)

    def measure_recipe(self, cycle):
        rack = cycle.rack or cycle.product.rack
        recipe = rack.current_recipe
        if self.simulated:
            return float(recipe.layer_height), float(recipe.layer_spacing)
        from django.utils.module_loading import import_string

        callable_path = getattr(settings, 'AUTOMATIC_ORDER', {}).get(
            'RECIPE_MEASUREMENT_CALLABLE', '',
        )
        if not callable_path:
            raise StationStepError(
                '真实模式未配置 2D 层高层距测量适配器 '
                '(RECIPE_MEASUREMENT_CALLABLE)',
                AlarmSource.RECIPE,
            )
        try:
            measurement = import_string(callable_path)(
                product=cycle.product, rack=rack, recipe=recipe,
            )
        except StationStepError:
            raise
        except Exception as exc:
            raise StationStepError(f'2D 料架测量失败：{exc}', AlarmSource.VISION) from exc
        if isinstance(measurement, dict):
            height = measurement['measured_layer_height']
            spacing = measurement['measured_layer_spacing']
        else:
            height, spacing = measurement
        return float(height), float(spacing)

    def inspect_foam(self, cycle):
        from apps.vision.plc_defaults import get_default_recipe

        recipe_id = None
        if not self.simulated:
            try:
                recipe_id = get_default_recipe('foam').pk
            except ValueError as exc:
                raise StationStepError(str(exc), AlarmSource.RECIPE) from exc
        try:
            result = self.service.inspect_foam(
                cycle.product,
                cycle.rack,
                position_index=cycle.loaded_quantity,
                use_camera=not self.simulated,
                use_recipe=not self.simulated,
                recipe_id=recipe_id,
                require_ready_recipe=not self.simulated,
                is_production=not self.simulated,
            )
        except FoamRecipeConfigurationError as exc:
            raise StationStepError(str(exc), AlarmSource.RECIPE) from exc
        return bool(result.is_passed), result

    def close(self):
        for attr in ('_capture_executors', '_calculate_executors'):
            executors = self.__dict__.pop(attr, None) or {}
            for executor in executors.values():
                try:
                    executor.shutdown(wait=False, cancel_futures=False)
                except Exception:
                    pass
        for attr in ('_position_executor', '_foam_executor'):
            executor = self.__dict__.pop(attr, None)
            if executor is not None:
                try:
                    executor.shutdown(wait=False, cancel_futures=False)
                except Exception:
                    pass


class StationWorkflowService:
    OUTPUTS = tuple(sorted(ACTIVE_OUTPUT_NAMES))

    def __init__(self, *, plc=None, mes_service=None, vision_gateway=None,
                 alarm_service=None, production_service=None, device_service=None):
        self._position_futures = {}
        self._foam_futures = {}
        self.plc = plc or get_plc_adapter()
        self.mes = mes_service or MesService()
        if mes_service is None:
            from apps.mes.services import HttpMesClient
            from apps.mes.yfpo_soap_client import YfpoSoapMesClient
            from apps.mes.async_client import AsyncDirectMesClient
            if isinstance(self.mes.client, (HttpMesClient, YfpoSoapMesClient)):
                self.mes.client = AsyncDirectMesClient(self.mes.client)
        self.vision = vision_gateway or ExistingVisionGateway()
        self.alarms = alarm_service or AlarmService()
        self.production = production_service or ProductionService()
        self.devices = device_service or DeviceService(adapter=self.plc)
        plc_device = Device.objects.filter(
            device_type=DeviceType.PLC, enabled=True,
        ).order_by('code').first()
        self.plc_device_code = plc_device.code if plc_device else 'PLC-01'

    def close(self):
        client = getattr(getattr(self, 'mes', None), 'client', None)
        if callable(getattr(client, 'close', None)):
            try:
                client.close()
            except Exception:
                pass
        if callable(getattr(getattr(self, 'vision', None), 'close', None)):
            try:
                self.vision.close()
            except Exception:
                pass

    def active_cycle(self):
        return (
            StationCycle.objects
            .exclude(phase=StationPhase.COMPLETED)
            .select_related(
                'rack__current_recipe', 'workflow__product__rack__current_recipe',
            )
            .order_by('-created_at')
            .first()
        )

    def _ensure_cycle(self):
        cycle = self.active_cycle()
        if cycle is not None:
            return cycle
        previous = StationCycle.objects.order_by('-created_at').first()
        # Carry the observed levels across completed cycles: an unchanged rack
        # string or sustained high input must never create a second job.
        io_state = {}
        if previous is not None:
            io_state = {key: previous.io_state[key] for key in
                        ('listener_inputs', 'listener_queue', 'rack_mes_errors') if key in previous.io_state}
        return StationCycle.objects.create(
            phase=StationPhase.WAIT_RACK, started_at=timezone.now(), io_state=io_state,
        )

    def poll_once(self):
        self.last_scan_succeeded = False
        from apps.devices.plc_position_debug import ownership, active, DebugBusy
        try:
            with ownership(scan=True) as (state, save):
                if active(state):
                    return self.active_cycle(), False
                return self._poll_once_owned()
        except DebugBusy:
            return self.active_cycle(), False

    def _poll_once_owned(self):
        """Process at most one phase transition from the current DB2 snapshot."""
        sampler = getattr(self, 'input_sampler', None)
        self._input_samples = sampler.drain() if sampler else [self.plc.read_listener_snapshot()]
        snapshot = self._input_samples[-1]
        self.last_scan_succeeded = True
        cycle = self._ensure_cycle()

        try:
            if isinstance(getattr(self.mes, 'client', None), RemoteMesClient):
                self.mes.client.nonblocking = True
                self.mes.client.context_cycle = cycle.pk
            changed = self._dispatch(cycle, snapshot)
        except RemotePending:
            # Durable network work runs separately; keep polling and maintaining heartbeat.
            return cycle, False
        except StationStepError as exc:
            self._write_failure_result(cycle)
            self._channel_failure(cycle, (cycle.io_state.get('pending') or {}).get('trigger', ''),
                                  str(exc), exc.source)
            changed = True
        except Exception as exc:  # keep unexpected integration failures visible
            self._write_failure_result(cycle)
            self._channel_failure(cycle, (cycle.io_state.get('pending') or {}).get('trigger', ''),
                                  f'执行异常：{exc}', AlarmSource.WORKFLOW)
            changed = True
        return cycle, changed

    def _save_io(self, cycle):
        cycle.save(update_fields=['io_state', 'updated_at'])

    def _accept(self, cycle, snapshot, trigger, fields=()):
        pending = cycle.io_state.get('pending')
        if pending:
            if pending['trigger'] != trigger:
                return None
        else:
            if not snapshot.get(trigger):
                return None
            pending = {'trigger': trigger, 'data': {key: snapshot.get(key) for key in fields},
                       'accepted_at': timezone.now().isoformat()}
            record(CATEGORIES.get(trigger, 'mes'), f'收到 {trigger}：{pending["data"]}')
            cycle.io_state['pending'] = pending
            self._save_io(cycle)
        # A pending task resumes from its saved input, never from overwritten DB strings.
        if not pending.get('consumed'):
            # Input bits belong to PLC: do not manufacture a falling edge.
            pending['consumed'] = True
            self._save_io(cycle)
        return pending

    def _acknowledged(self, cycle, *bits):
        if any(self.plc.read_point(bit) for bit in bits if bit in ACTIVE_OUTPUT_NAMES):
            return False
        cycle.io_state.pop('pending', None)
        self._save_io(cycle)
        return True

    def _mes_response(self, cycle, pending, action, call, *, product=None):
        from apps.mes.models import MesRecord
        if (pending.get('response') or {}).get('success'):
            return pending['response']
        # Recover an already recorded MES response after a local save/worker failure.
        records = MesRecord.objects.filter(
            action=action, rack_id=pending.get('rack_id', cycle.rack_id), product=product,
            created_at__gte=pending['accepted_at'],
        )
        if pending.get('data', {}).get('product_scan_at'):
            # Two identical scans may already be queued when the first response
            # arrives. Recover only this scan's result, never the earlier upload.
            records = records.filter(response_payload__trace_id=ensure_trace(pending))
        mes_record = records.order_by('-pk').first()
        if mes_record is not None:
            response = mes_record.response_payload
        else:
            remote = isinstance(getattr(self.mes, 'client', None), RemoteMesClient)
            if pending.get('mes_started') and not remote:
                raise StationStepError('上次 MES 请求结果未确认，请先核对 MES，禁止自动重复提交', AlarmSource.MES)
            pending['mes_started'] = True
            self._save_io(cycle)
            if not pending.get('request_logged'):
                if not remote:
                    action_labels = {
                        'GET_RACK_RECIPE': '查询料框类型',
                        'UPLOAD_PRODUCT_BARCODE': '绑定产品条码',
                        'UPLOAD_BOXING_RESULT': '上传装箱结果',
                    }
                    rack_code = (
                        pending.get('data', {}).get('rack_barcode')
                        or (cycle.rack.rack_code if cycle.rack_id else '')
                    )
                    product_code = (
                        getattr(product, 'product_code', '')
                        or pending.get('data', {}).get('product_barcode', '')
                    )
                    parts = []
                    if rack_code:
                        parts.append(f'料框码：{rack_code}')
                    if product_code:
                        parts.append(f'产品码：{product_code}')
                    event(
                        'mes',
                        'PLC 触发业务流程',
                        f'向 MES 发起{action_labels.get(action, action)}请求',
                        '；'.join(parts) if parts else '等待 MES 返回',
                        event_code='mes.request_sent',
                        mes_action=action,
                        rack_code=rack_code,
                        product_code=product_code,
                    )
                pending['request_logged'] = True
                self._save_io(cycle)
            if remote:
                self.mes.client.context_request = (pending.get('data', {}).get('product_scan_id')
                                                   or pending['accepted_at'])
            response = call()
            if not isinstance(response, dict) or not response.get('gateway_request_id'):
                # MesRecord already displays the business result; keep raw payload for audit view only.
                record('mes', f'{action} 返回：{response}', event_code='mes.response_raw')
        pending['response'] = response
        self._save_io(cycle)
        return response

    def _ready_trigger(self, cycle, snapshot):
        pending = cycle.io_state.get('pending') or {}
        trigger = pending.get('trigger')
        handlers = [('position_trigger', self._position_trigger),
                    ('mark_trigger', self._product_trigger),
                    ('boxing_trigger', self._mes_box_trigger)]
        for name, handler in handlers:
            if trigger == name or (not trigger and snapshot.get(name)):
                phase = {'position_trigger': StationPhase.WAIT_POSITION, 'mark_trigger': StationPhase.WAIT_PRODUCT,
                         'foam_trigger': StationPhase.WAIT_FOAM, 'boxing_trigger': StationPhase.WAIT_BOXING}[name]
                self._set_phase(cycle, phase)
                return handler(cycle, snapshot)
        return False

    def _dispatch(self, cycle, snapshot):
        """Persist input snapshots before executing the routed actions."""
        import json
        from .plc_inputs import collect_events
        state = cycle.io_state
        before_state = json.dumps(state, sort_keys=True, default=str)
        observed = state.setdefault('listener_inputs', {})
        if 'vision_rack_slot' not in observed:
            from apps.vision.models import PlcVisionDefaults
            defaults = PlcVisionDefaults.objects.filter(pk=1).first()
            observed['vision_rack_slot'] = (defaults.active_rack_slot or 0) if defaults else 1
        prev_vision_slot = observed.get('vision_rack_slot')
        queue = state.setdefault('listener_queue', [])
        # Retire queued jobs from older versions without camera or PLC I/O.
        queue[:] = [job for job in queue if job.get('trigger') != 'foam_trigger']
        if (state.get('pending') or {}).get('trigger') == 'foam_trigger':
            state.pop('pending', None)
        observed.pop('foam_trigger', None)
        samples = getattr(self, '_input_samples', [snapshot])
        raw_inputs = getattr(self, '_raw_inputs', None)
        if raw_inputs is None:
            # Track raw PLC input changes independently from business-effective
            # `observed` (which resets rack codes on empty/NoRead/ABCD and retains product codes until scan_complete).
            raw_inputs = {}
            self._raw_inputs = raw_inputs
        active_points = get_points_by_name()
        for sample in samples:
            for name, value in sample.items():
                if name == 'foam_trigger' or name not in active_points or active_points[name].direction != 'IN':
                    continue
                had_prev = name in raw_inputs
                prev_value = raw_inputs.get(name)
                if had_prev and prev_value == value:
                    continue
                raw_inputs[name] = value
                self._record_input(name, value, active_points[name].offset)
                if had_prev and name in ('rack_working', 'rack_working_2') and bool(prev_value) != bool(value):
                    from apps.devices.plc_db100 import format_db_address
                    pt = active_points[name]
                    raw_db_num = getattr(self.plc, 'db_number', get_db_number())
                    db_num = raw_db_num if isinstance(raw_db_num, int) else get_db_number()
                    addr = format_db_address(pt.data_type, pt.offset, pt.bit, db_number=db_num)
                    transition = '关(0) → 开(1)' if bool(value) else '开(1) → 关(0)'
                    record(
                        'plc',
                        f'PLC 状态变化：{pt.description} [{addr}] {transition}',
                        level='INFO',
                        event_code='plc.state_changed',
                        context={'point': name, 'value': bool(value), 'previous': bool(prev_value), 'address': addr},
                    )
        plc_points = getattr(self.plc, 'points_by_name', None)
        scan_pt = plc_points.get('scan_complete') if isinstance(plc_points, dict) else None
        if scan_pt is None:
            scan_pt = active_points['scan_complete']
        raw_db = getattr(self.plc, 'db_number', get_db_number())
        scan_db = raw_db if isinstance(raw_db, int) else get_db_number()
        scan_addr = f'{scan_pt.offset}.{scan_pt.bit}'
        if scan_db != get_db_number():
            scan_addr = f'DB{scan_db}.DBX{scan_addr}'
        events, messages = collect_events(
            observed, samples,
            initialize=not getattr(self, '_inputs_initialized', False),
            scan_address=scan_addr,
        )
        self._inputs_initialized = True
        if 'vision_rack_slot' in observed and (
            not getattr(self, '_vision_slot_synced', False)
            or observed['vision_rack_slot'] != prev_vision_slot
        ):
            from apps.vision.plc_defaults import set_active_rack_slot
            set_active_rack_slot(observed['vision_rack_slot'] or None, ownership_held=True)
            self._vision_slot_synced = True
        for accepted in events:
            ensure_trace(accepted)
        queue.extend(events)
        for category, message in messages:
            record(category, message)
            if category == '3d' and '收到3D定位触发' in message:
                logging.getLogger('plc_listener').info('%s', message)
        # The new contract always requires real rising edges, including debug mode.
        queue[:] = [job for job in queue if not job.get('debug_repeat') or job.get('mes_started')]
        if json.dumps(state, sort_keys=True, default=str) != before_state:
            self._save_io(cycle)
        for accepted in events:
            event(CATEGORIES.get(accepted['trigger'], 'mes'), 'PLC 上升沿或有效新条码',
                  '锁定输入并加入任务队列', '已受理，新任务编号已持久化',
                  trace_id=accepted['trace_id'], event_code='workflow.accepted',
                  trigger=accepted['trigger'], inputs=accepted.get('data'), cycle_id=cycle.pk)
        handlers = {
            'mark_trigger': (StationPhase.WAIT_PRODUCT, self._product_trigger,
                             ('product_mes_upload_done', 'product_mes_upload_success')),
            'local_stage': (StationPhase.WAIT_PRODUCT, self._local_stage_trigger, ()),
            'rack_trigger': (StationPhase.WAIT_RACK, self._rack_trigger, ('rack_done', 'rack_result')),
            'position_trigger': (StationPhase.WAIT_POSITION, self._position_trigger,
                                 ('position_done', 'position_success')),
            'boxing_trigger': (StationPhase.WAIT_BOXING, self._mes_box_trigger, ('mes_upload_done', 'mes_upload_success')),
        }
        changed = False
        # Pending HTTP work in one channel must not stop other independent channels.
        blocked = set()
        # Prioritize vision while preserving order on its shared feedback channel.
        # Stable sorting preserves capture order within each camera.
        dispatch = sorted(queue, key=lambda job: not (
            job['trigger'] == 'position_trigger'))
        for pending in dispatch:
            with trace_scope(ensure_trace(pending)):
                trigger = pending['trigger']
                # Both racks share these feedback bits; serialize each shared channel.
                channel = (trigger, None if trigger in ('mark_trigger', 'position_trigger', 'rack_trigger', 'boxing_trigger')
                           else pending.get('data', {}).get('rack_slot'))
                if channel in blocked:
                    continue
                if trigger == 'boxing_trigger' and any(
                    job is not pending and job['trigger'] == 'mark_trigger' and
                    job.get('data', {}).get('rack_round') == pending['data'].get('rack_round')
                    for job in queue[:queue.index(pending)]
                ):
                    continue
                phase, execute, feedback = handlers[trigger]
                state['pending'] = pending
                cycle.phase = phase
                try:
                    # Accept ownership of the shared feedback before camera/MES work.
                    # Queued work on the other rack must not clear an active result.
                    if not pending.get('feedback_cleared'):
                        for name in feedback:
                            if name in ACTIVE_OUTPUT_NAMES:
                                self._write(name, False, POINTS_BY_NAME[name].offset)
                        pending['feedback_cleared'] = True
                        self._save_io(cycle)
                    result = execute(cycle, snapshot)
                except RemotePending:
                    blocked.add(channel)
                except Exception as exc:
                    if not pending.get('feedback_cleared'):
                        # Retry the reset; never start work or publish done on a failed reset.
                        blocked.add(channel)
                        record('plc', f'[报警] 新任务完成位清零失败，等待重试：{exc}')
                        state.pop('pending', None)
                        continue
                    # A camera/MES/recipe error belongs to this input only. Keep
                    # servicing other inputs instead of locking the shared station.
                    event(CATEGORIES.get(trigger, 'connection'), str(exc), '结束本路任务并处理失败输出',
                          '接下来尝试失败回写，其他通道继续运行', level='ERROR',
                          cycle_id=cycle.pk, trigger=trigger, accepted_at=pending.get('accepted_at'), job_id=pending.get('position_job_id'))
                    self._write_failure_result(cycle)
                    if trigger in ('rack_trigger', 'boxing_trigger'):
                        data = pending.get('data', {})
                        record('mes', f'料框 {data.get("rack_slot", 1)}（{data.get("rack_barcode") or "空"}）'
                               f'{"料框处理" if trigger == "rack_trigger" else "MES 封箱上传"}失败：{exc}', level='ERROR')
                    self._skip_channel_failure_log = True
                    try:
                        self._channel_failure(cycle, trigger, str(exc),
                                              getattr(exc, 'source', AlarmSource.WORKFLOW))
                    finally:
                        self._skip_channel_failure_log = False
                    queue.remove(pending)
                    changed = True
                else:
                    if not result:
                        blocked.add(channel)
                    if result:
                        queue.remove(pending)
                        changed = True
                        event(CATEGORIES[trigger], '本路业务执行完成', trigger, '执行成功', event_code='workflow.completed')
                        if (trigger == 'boxing_trigger' and cycle.mes_upload_success and
                                pending['data'].get('rack_round') == state.get('active_rack_round')):
                            cycle.finished_at = timezone.now()
                            cycle.save(update_fields=['finished_at', 'updated_at'])
                            # Independent input queues must survive MES completion.
                            self._set_phase(cycle, StationPhase.WAIT_RACK,
                                            workflow_state=WorkflowState.COMPLETED)
                        elif cycle.phase != StationPhase.LOCKED:
                            self._set_phase(cycle, StationPhase.WAIT_RACK)
                    if cycle.phase in (StationPhase.LOCKED, StationPhase.COMPLETED):
                        if cycle.phase == StationPhase.COMPLETED:
                            state.pop('pending', None)
                        self._save_io(cycle)
                        return changed
                state.pop('pending', None)
                cycle.save(update_fields=['io_state', 'phase', 'updated_at'])
        return changed

    def _channel_failure(self, cycle, trigger, message, source):
        pending = dict(cycle.io_state.get('pending') or {})
        if trigger in ('mark_trigger', 'local_stage'):
            data = pending.get('data', {})
            product_code = data.get('product_barcode', '')
            cycle.io_state.setdefault('product_binding_errors', {}).setdefault(
                data.get('rack_round') or '', {})[product_code] = message
            record('mes', f'产品条码 {product_code or "（空条码）"} 未绑定成功：{message}',
                   level='ERROR', event_code='product.binding_failed')
        error_key = f"{trigger}:{pending.get('data', {}).get('rack_slot', 1)}"
        previous = (cycle.io_state.get('channel_errors', {}).get(error_key) or {}).get('pending') or {}
        if (trigger == 'boxing_trigger' and previous.get('mes_started') and
                previous.get('data', {}).get('rack_round') == pending.get('data', {}).get('rack_round')):
            pending = previous
        cycle.io_state.setdefault('channel_errors', {})[error_key] = {
            'message': message, 'at': timezone.now().isoformat(), 'pending': pending,
        }
        if not getattr(self, '_skip_channel_failure_log', False):
            record(CATEGORIES.get(trigger, 'connection'), f'[报警] 本路执行失败，其他监听继续：{message}')
        self._save_io(cycle)

    def _set_phase(self, cycle, phase, *, event_type='', source=EventSource.SYSTEM,
                   message='', payload=None, workflow_state=None):
        old = cycle.phase
        cycle.phase = phase
        cycle.save(update_fields=['phase', 'updated_at'])
        if workflow_state and cycle.workflow_id:
            workflow = cycle.workflow
            workflow.current_state = workflow_state
            workflow.current_stage = STATE_STAGE_MAP.get(
                workflow_state, workflow.current_stage,
            )
            workflow.is_locked = workflow_state == WorkflowState.LOCKED
            if workflow_state == WorkflowState.COMPLETED:
                workflow.finished_at = timezone.now()
            workflow.save(update_fields=[
                'current_state', 'current_stage', 'is_locked', 'finished_at', 'updated_at',
            ])
            workflow.product.current_state = workflow_state
            workflow.product.save(update_fields=['current_state', 'updated_at'])
        if cycle.workflow_id and event_type:
            WorkflowEvent.objects.create(
                workflow=cycle.workflow, event_type=event_type,
                from_state=old, to_state=phase, source=source,
                payload=payload or {}, occurred_at=timezone.now(),
                success=True, message=message,
            )

    @staticmethod
    def _format_point_value(value):
        if value in ('', None):
            return '空'
        if isinstance(value, bool):
            return '开(1)' if value else '关(0)'
        if isinstance(value, float):
            return f'{value:.3f}'
        return str(value)

    def _record_input(self, name, value, offset):
        raw_points = getattr(self.plc, 'points_by_name', None)
        plc_points = raw_points if isinstance(raw_points, dict) else get_points_by_name()
        point = plc_points.get(name) or POINTS_BY_NAME.get(name)
        label = f'{point.description}（{name}）' if point else name
        display = self._format_point_value(value)
        point_offset = point.offset if point else offset
        point_bit = point.bit if point else 0
        raw_db = getattr(self.plc, 'db_number', None)
        db_number = raw_db if isinstance(raw_db, int) else get_db_number()
        from apps.devices.plc_db100 import format_db_address
        address = format_db_address(point.data_type, point_offset, point_bit, db_number=db_number)
        event('plc', 'PLC 输入发生变化', f'读取 {label} = {display}', '已保存信号，后续按上升沿及业务条件分派',
              event_code='plc.input_changed',
              point=name, value=value, db=db_number, offset=point_offset, bit=point_bit, address=address)
        self.devices.record_signal(
            self.plc_device_code, name, value, raw_payload={'db': db_number, 'offset': point_offset, 'bit': point_bit},
        )

    def _write(self, name, value, offset):
        # Only commissioned outputs participate in PLC I/O.
        if name not in ACTIVE_OUTPUT_NAMES:
            return
        raw_points = getattr(self.plc, 'points_by_name', None)
        plc_points = raw_points if isinstance(raw_points, dict) else get_points_by_name()
        point = plc_points.get(name) or POINTS_BY_NAME[name]
        raw_db = getattr(self.plc, 'db_number', None)
        db_number = raw_db if isinstance(raw_db, int) else get_db_number()
        actual_offset = point.offset
        from apps.devices.plc_db100 import format_db_address
        address = format_db_address(point.data_type, actual_offset, point.bit, db_number=db_number)
        display = self._format_point_value(value)
        label = f'{point.description}（{name}）'
        try:
            self.plc.write_point(name, value)
        except Exception as exc:
            event('plc', '业务流程要求更新输出', f'写入 {label} = {display}', '写调用失败：' + str(exc),
                  level='ERROR', event_code='plc.write_failed', point=name, value=value,
                  db=db_number, offset=actual_offset, bit=point.bit, address=address)
            raise
        event_code = 'plc.axis_written' if name.startswith('layer_delta_') else 'plc.output_written'
        event('plc', '业务流程要求更新输出', f'写入 {label} = {display}', '写调用完成；回读确认以对应任务最终记录为准',
              event_code=event_code, point=name, value=value,
              db=db_number, offset=actual_offset, bit=point.bit, address=address)
        self.devices.record_signal(
            self.plc_device_code, name,
            int(bool(value)) if isinstance(value, bool) else value,
            direction='OUT',
            raw_payload={'db': db_number, 'offset': point.offset, 'bit': point.bit},
        )

    def _write_failure_result(self, cycle):
        """Publish failure results before asserting completion."""
        trigger = (cycle.io_state.get('pending') or {}).get('trigger')
        if trigger == 'local_stage':
            return
        phase = {'position_trigger': StationPhase.WAIT_POSITION,
                 'mark_trigger': StationPhase.WAIT_PRODUCT, 'rack_trigger': StationPhase.WAIT_RACK,
                 'foam_trigger': StationPhase.WAIT_FOAM, 'boxing_trigger': StationPhase.WAIT_BOXING}.get(trigger, cycle.phase)
        if phase == StationPhase.WAIT_POSITION:
            from apps.devices.plc_db100 import rack_z_point_names, normalize_rack_slot
            pending = cycle.io_state.get('pending') or {}
            slot = normalize_rack_slot((pending.get('data') or {}).get('rack_slot') or 1)
            try:
                for index, name in enumerate(rack_z_point_names(slot)):
                    self._write(name, 999.0, (102 if slot == 1 else 122) + index * 4)
            except Exception:
                return
        failure_outputs = {
            StationPhase.WAIT_POSITION: (('position_success', False, 71), ('position_done', True, 71)),
            StationPhase.WAIT_FOAM: (('foam_passed', False, 74),),
            StationPhase.WAIT_PRODUCT: (('product_mes_upload_success', False, 48), ('product_mes_upload_done', True, 48)),
            StationPhase.WAIT_RACK: (('rack_result', False, 52), ('rack_done', True, 51)),
            StationPhase.WAIT_BOXING: (('mes_upload_success', False, 74), ('mes_upload_done', True, 74)),
            StationPhase.WAIT_RECIPE_VERIFY: (('boxing_allowed', False, 55), ('recipe_verify_done', True, 54)),
        }
        for name, value, offset in failure_outputs.get(phase, ()):
            try:
                self._write(name, value, offset)
            except Exception:
                # Never assert completion if publishing its result failed.
                break

    def _product_trigger(self, cycle, snapshot):
        from apps.core.barcode_validator import validate_product_barcode
        from apps.core.constants import MesAction
        from apps.production.models import Product
        pending = self._accept(cycle, snapshot, 'mark_trigger', ('product_barcode',))
        if pending is None:
            return False
        rack_code = pending['data'].get('rack_barcode', cycle.rack.rack_code if cycle.rack_id else '')
        if not rack_code:
            raise StationStepError('尚未读取有效料框码，无法绑定产品', AlarmSource.SCANNER)
        from apps.core.barcode_validator import validate_rack_barcode
        rack_validation = validate_rack_barcode(rack_code)
        if not rack_validation.is_valid:
            raise StationStepError(rack_validation.error_message, AlarmSource.SCANNER)
        rack = self.production.get_or_create_rack(rack_validation.cleaned_code)
        pending['rack_id'] = rack.pk
        if not pending.get('feedback_cleared'):
            self._write('product_mes_upload_success', False, 48)
        if not pending.get('product_id'):
            debug_product_id = None
            if pending.get('debug_repeat'):
                debug_product_id = Product.objects.filter(
                    product_code=pending['data']['product_barcode'], rack=rack
                ).values_list('pk', flat=True).first()
            val = validate_product_barcode(pending['data']['product_barcode'], rack_code=rack.rack_code,
                                           current_product_id=debug_product_id,
                                           check_db_duplicate=not bool(pending['data'].get('product_scan_at')))
            if not val.is_valid:
                raise StationStepError(val.error_message, AlarmSource.SCANNER)
            with transaction.atomic():
                product = self.production.create_product(val.cleaned_code)
                workflow, _ = WorkflowInstance.objects.get_or_create(product=product,
                    defaults={'current_state': WorkflowState.BARCODE_READ,
                              'current_stage': Stage.STAGE_ONE, 'started_at': timezone.now()})
                if cycle.rack_id == rack.pk and (not pending['data'].get('rack_round') or
                        pending['data']['rack_round'] == cycle.io_state.get('active_rack_round')):
                    cycle.workflow = workflow
                self.production.bind_product_to_rack(product, rack)
                pending['product_id'] = product.pk
                cycle.save(update_fields=['workflow', 'io_state', 'updated_at'])
        product = Product.objects.get(pk=pending['product_id'])
        round_id = pending['data'].get('rack_round') or cycle.io_state.get('active_rack_round') or ''
        from apps.mes.binding_service import stage_local_product, sync_product_bound
        stage_local_product(rack.rack_code, round_id, product.product_code)
        upload = self._mes_response(cycle, pending, MesAction.UPLOAD_PRODUCT_BARCODE,
            lambda: self.mes.upload_product_barcode(product.product_code, rack.rack_code,
                                                   product=product, rack=rack), product=product)
        success = bool(upload.get('success'))
        same_round = (not pending['data'].get('rack_round') or
                      pending['data']['rack_round'] == cycle.io_state.get('active_rack_round'))
        sync_product_bound(rack.rack_code, round_id, product.product_code, upload, success=success)
        if success:
            err_key = f"mark_trigger:{pending.get('data', {}).get('rack_slot', 1)}"
            existing_err = (cycle.io_state.get('channel_errors') or {}).get(err_key)
            if existing_err and (existing_err.get('pending') or {}).get('data', {}).get('rack_round') == round_id:
                cycle.io_state['channel_errors'].pop(err_key, None)
                self._save_io(cycle)
        if success and round_id:
            round_products = cycle.io_state.setdefault('round_products', {}).setdefault(round_id, [])
            if product.product_code not in round_products:
                round_products.append(product.product_code)
            self._save_io(cycle)
        if success and same_round and cycle.rack_id == rack.pk and product.product_code not in cycle.bound_product_codes:
            cycle.bound_product_codes.append(product.product_code)
            cycle.loaded_quantity = len(cycle.bound_product_codes)
            cycle.save(update_fields=['bound_product_codes', 'loaded_quantity', 'updated_at'])
        self._write('product_mes_upload_success', success, 48)
        self._write('product_mes_upload_done', True, 48)
        self._set_phase(cycle, StationPhase.WAIT_MARK_RESET,
                        workflow_state=WorkflowState.BARCODE_READ if same_round and cycle.rack_id == rack.pk else None)
        if not success:
            self._channel_failure(cycle, 'mark_trigger', upload.get('error') or '单件 MES 绑定失败', AlarmSource.MES)
        return True

    def _local_stage_trigger(self, cycle, snapshot):
        from apps.core.barcode_validator import validate_product_barcode
        from apps.mes.binding_service import stage_local_product
        pending = self._accept(cycle, snapshot, 'local_stage', ('product_barcode',))
        if pending is None:
            return False
        raw_product = pending['data'].get('product_barcode', '')
        val = validate_product_barcode(raw_product, check_db_duplicate=False)
        if not val.is_valid:
            raise StationStepError(val.error_message, AlarmSource.SCANNER)
        slot = pending['data'].get('rack_slot', 1)
        round_id = pending['data'].get('rack_round') or f"local:{pending['accepted_at']}:{slot}"
        binding = stage_local_product('', round_id, val.cleaned_code)
        record(
            'mes',
            f'无有效料框{slot}码，产品条码 {val.cleaned_code} 已本机暂存到记录 #{binding.pk}（当前共 {len(binding.product_codes)} 件，不上传 MES）',
            level='ERROR',
        )
        return True

    def _mark_reset(self, cycle, snapshot):
        pending = cycle.io_state.get('pending') or {}
        if 'product_mes_upload_done' in ACTIVE_OUTPUT_NAMES and self.plc.read_point('product_mes_upload_done'):
            return False
        if not (pending.get('response') or {}).get('success'):
            self._set_phase(cycle, StationPhase.WAIT_PRODUCT)
            return True  # retain the same product for deliberate retry/reconciliation
        self._acknowledged(cycle, 'product_mes_upload_done')
        self._set_phase(cycle, StationPhase.WAIT_PRODUCT)
        return True

    def _rack_trigger(self, cycle, snapshot):
        from apps.core.barcode_validator import validate_rack_barcode
        from apps.core.constants import MesAction
        from apps.vision.plc_defaults import clear_recipe_for_rack_slot, select_recipe_for_rack_type
        pending = self._accept(cycle, snapshot, 'rack_trigger', ('rack_barcode',))
        if pending is None:
            return False
        slot = pending['data'].get('rack_slot', 1)
        slot_key = str(slot)
        type_point = 'rack_type_code_2' if slot == 2 else 'rack_type_code'
        val = validate_rack_barcode(pending['data']['rack_barcode'])
        if not val.is_valid:
            clear_recipe_for_rack_slot(slot)
            cycle.io_state.setdefault('rack_mes_errors', {})[slot_key] = {
                'rack_code': str(pending['data'].get('rack_barcode') or '').strip(),
                'error': val.error_message,
                'pending': False,
                'at': timezone.now().isoformat(),
            }
            self._save_io(cycle)
            raise StationStepError(val.error_message, AlarmSource.SCANNER)
        rack = self.production.get_or_create_rack(val.cleaned_code)
        pending['rack_id'] = rack.pk
        if not pending.get('round_started'):
            # Never leave the previous rack's 3D recipe active while a new rack is being resolved.
            clear_recipe_for_rack_slot(slot)
            cycle.io_state.setdefault('rack_mes_errors', {})[slot_key] = {
                'rack_code': rack.rack_code,
                'error': 'MES 查询尚未返回',
                'pending': True,
                'at': timezone.now().isoformat(),
            }
            cycle.rack = rack
            cycle.bin_code = ''
            cycle.workflow = None
            cycle.mes_upload_success = None
            from django.utils.dateparse import parse_datetime
            cycle.started_at = parse_datetime(pending['accepted_at'])
            cycle.bound_product_codes = list(cycle.io_state.get('round_products', {}).get(pending['data'].get('rack_round', pending['accepted_at']), []))
            cycle.loaded_quantity = len(cycle.bound_product_codes)
            cycle.planned_quantity = 0
            cycle.io_state['active_rack_round'] = pending['data'].get('rack_round', pending['accepted_at'])
            pending['round_started'] = True
            cycle.save(update_fields=['rack', 'io_state', 'bin_code', 'workflow',
                                      'mes_upload_success', 'started_at', 'bound_product_codes',
                                      'loaded_quantity', 'planned_quantity', 'updated_at'])

        def _fail_mes_rack(error_message):
            clear_recipe_for_rack_slot(slot)
            cycle.io_state.setdefault('rack_mes_errors', {})[slot_key] = {
                'rack_code': rack.rack_code,
                'error': error_message,
                'pending': False,
                'at': timezone.now().isoformat(),
            }
            self._save_io(cycle)
            # Replace the previous rack's type when MES cannot resolve this rack.
            self._write(type_point, 99, POINTS_BY_NAME[type_point].offset)
            raise StationStepError(error_message, AlarmSource.MES)

        response = self._mes_response(cycle, pending, MesAction.GET_RACK_RECIPE,
            lambda: self.mes.get_rack_recipe(rack.rack_code, rack=rack))
        if not response.get('success'):
            _fail_mes_rack(response.get('error') or 'MES 查询失败')
        from apps.mes.services import map_pkg_type
        response = map_pkg_type(response)
        if not response.get('success'):
            _fail_mes_rack(response.get('error') or '料框类型映射无效')
        recipe = self.production.sync_recipe_from_mes(rack, response)
        from apps.mes.services import resolve_plc_rack_type
        try:
            number = resolve_plc_rack_type(response)
        except ValueError as exc:
            _fail_mes_rack(str(exc))
        from apps.mes.binding_service import sync_rack_queried
        sync_rack_queried(rack.rack_code, pending['data'].get('rack_round', pending['accepted_at']),
                          response, recipe=recipe)
        # Mapping the MES rack type does not require a local vision/packing recipe.
        if cycle.io_state.get('active_rack_round') == pending['data'].get('rack_round', pending['accepted_at']):
            cycle.planned_quantity = recipe.total_quantity if recipe else 0
            cycle.save(update_fields=['planned_quantity', 'updated_at'])
        try:
            select_recipe_for_rack_type(
                response.get('rack_type') or (response.get('recipe') or {}).get('rack_type'),
                slot)
        except ValueError as exc:
            cycle.io_state.get('rack_mes_errors', {}).pop(slot_key, None)
            self._save_io(cycle)
            raise StationStepError(str(exc), AlarmSource.VISION) from exc
        cycle.io_state.get('rack_mes_errors', {}).pop(slot_key, None)
        cycle.io_state.get('channel_errors', {}).pop(f'rack_trigger:{slot}', None)
        self._save_io(cycle)
        self._write(type_point, number, POINTS_BY_NAME[type_point].offset)
        self._write('rack_result', True, 48)
        self._write('rack_done', True, 48)
        record('mes', f'料框 {slot}（{rack.rack_code}）料框处理成功，MES 查询完成，料架种类={number}')
        self._set_phase(cycle, StationPhase.WAIT_RACK_RESET)
        return True

    def _rack_reset(self, cycle, snapshot):
        if not self._acknowledged(cycle, 'rack_done'):
            return False
        self._set_phase(cycle, StationPhase.WAIT_PRODUCT)
        return True

    def _position_trigger(self, cycle, snapshot):
        pending = self._accept(cycle, snapshot, 'position_trigger')
        if pending is None:
            return False
        trigger_label = f"3D定位触发{(pending.get('data') or {}).get('rack_slot') or 1}"
        asynchronous = isinstance(self.vision, ExistingVisionGateway) and not self.vision.simulated
        if asynchronous and 'values' not in pending:
            import uuid
            job_id = pending.get('position_job_id')
            if not job_id:
                if pending.get('capture_started'):
                    raise StationStepError('上次 3D 任务被中断，请重新触发', AlarmSource.VISION)
                job_id = uuid.uuid4().hex
                pending.update(position_job_id=job_id, capture_started=True)
                self._save_io(cycle)
                self._position_futures[job_id] = self.vision.submit_position(
                    correlation={'cycle_id': cycle.pk, 'job_id': job_id, 'accepted_at': pending.get('accepted_at'),
                                 'rack_slot': pending.get('data', {}).get('rack_slot')})
            from apps.vision.models import VisionTask
            from apps.vision.task_lifecycle import expire, fail
            task = VisionTask.objects.filter(job_id=job_id).first()
            future = self._position_futures.get(job_id)
            if task:
                expire(task)
                if task.status == 'FAILED' and task.stage == 'COMPLETED' and future and not future.done():
                    return False
                local_result = (future.result() if future and future.done() and not future.exception() else {})
                if task.status == 'FAILED' and not local_result.get('detection_only'):
                    self._position_futures.pop(job_id, None)
                    raise StationStepError(task.error_message, AlarmSource.VISION)
            if future is None:
                if task:
                    fail(task, '后台 3D 任务已中断，请重新触发')
                raise StationStepError('后台 3D 任务已中断，请重新触发', AlarmSource.VISION)
            if not future.done():
                return False
            queue = cycle.io_state.get('listener_queue', [])
            if pending in queue and any(job.get('trigger') == 'position_trigger'
                                        for job in queue[:queue.index(pending)]):
                return False
            try:
                pending['values'] = future.result()
            finally:
                self._position_futures.pop(job_id, None)
            self._save_io(cycle)
        elif not asynchronous:
            if 'values' not in pending:
                if pending.get('capture_started'):
                    raise StationStepError('上次 3D 任务被中断，请确认后重新触发', AlarmSource.VISION)
                pending['capture_started'] = True
                self._save_io(cycle)
                record('3d', f'{trigger_label}已受理，正在检查自动匹配配方并请求相机拍照')
                def captured():
                    record('3d', f'{trigger_label}：3D相机采集完成，开始自动计算并保存视觉历史')
                values = self.vision.calculate_position_offsets(
                    cycle, on_captured=captured,
                )
                pending['values'] = values
                self._save_io(cycle)
        if pending['values'].get('detection_only'):
            result = pending['values']
            # The persisted vision.result event already records this detection outcome.
            self._set_phase(cycle, StationPhase.WAIT_POSITION_RESET)
            return True
        # Recheck at the publication boundary, including queued/retried results.
        if asynchronous and pending.get('position_job_id'):
            from apps.vision.models import VisionTask
            task = VisionTask.objects.filter(job_id=pending['position_job_id']).first()
            if task and (task.status != 'SUCCESS' or (task.deadline_at and timezone.now() >= task.deadline_at)):
                raise StationStepError('3D 结果已失效或超过回写时限，禁止写入旧补偿', AlarmSource.VISION)
        values = pending['values']
        from apps.devices.plc_db100 import normalize_rack_slot, position_z_values
        rack_slot = normalize_rack_slot((pending.get('data') or {}).get('rack_slot') or 1)
        height_recipe = bool(values.get('trajectory_height_recipe'))
        if height_recipe:
            if rack_slot != values.get('trajectory_rack_slot', 1):
                raise StationStepError('轨迹配方回写与3D触发料架不一致', AlarmSource.VISION)
            import struct
            sequence = values.get('z_compensations') or []
            if len(sequence) != 5:
                raise StationStepError('轨迹配方必须提供5项补偿', AlarmSource.VISION)
            from apps.devices.trajectory_recipe import plc_integer_values
            rounded = struct.unpack('>5f', struct.pack('>5f', *plc_integer_values(sequence)))
            z_values = {f'layer_delta_z{rack_slot}_{i}': value for i, value in enumerate(rounded)}
        else:
            z_values = position_z_values(values, rack_slot=rack_slot)
        local_xyz = {
            axis: float(values[axis])
            for axis in ('x', 'y', 'z', 'x2', 'y2', 'z2', 'x3', 'y3', 'z3', 'x4', 'y4', 'z4')
            if axis in values and values[axis] is not None
        }
        active_points = get_points_by_name()
        z_offsets = [active_points[name].offset for name in z_values]
        raw_db = getattr(self.plc, 'db_number', get_db_number())
        db_num = raw_db if isinstance(raw_db, int) else get_db_number()
        if height_recipe:
            db_num = values['trajectory_db']
            base_offset = 102 if rack_slot == 1 else 122
            z_offsets = [base_offset + 4 * i for i in range(5)]
        addr_range = f'DB{db_num}.DBD{min(z_offsets)}～{max(z_offsets)}'
        audit = dict(
            cycle_id=cycle.pk,
            rack_slot=rack_slot,
            job_id=pending.get('position_job_id'),
            accepted_at=pending.get('accepted_at'),
            db=db_num, address_range=addr_range, fallback_used=values.get('fallback_used', False),
        )
        from time import perf_counter
        plc_started = perf_counter()
        from apps.vision.task_lifecycle import plc_feedback
        plc_feedback(pending.get('position_job_id'), 'WRITING')
        event('plc', '3D 补偿有效且通过限值校验', f'写入料架{rack_slot} {addr_range} 层高补偿 Z_{rack_slot}[0..4]',
              '开始写入及逐值回读', event_code='plc.write_started', z_values=z_values, values=local_xyz, **audit)
        try:
            if height_recipe:
                from apps.devices.trajectory_recipe import write_recipe
                write_recipe({'plc_db': db_num, 'rack_slot': rack_slot},
                             {'robot_deviation': list(z_values.values())}, adapter=self.plc)
            else:
                for name, value in z_values.items():
                    self._write(name, value, POINTS_BY_NAME[name].offset)
                for name, value in z_values.items():
                    actual = self.plc.read_point(name)
                    if actual != value:
                        raise StationStepError(f'{name} 写后回读不一致：期望 {value}，实际 {actual}', AlarmSource.DEVICE)
            self._write('position_success', True, 71)
            self._write('position_done', True, 71)
        except Exception as exc:
            plc_feedback(pending.get('position_job_id'), 'FAILED', str(exc))
            event('plc', str(exc), f'写入并核对料架{rack_slot}补偿',
                  '本次回写未确认成功，不能按成功结果使用', level='ERROR',
                  event_code='plc.batch_write_failed', z_values=z_values, values=local_xyz, **audit)
            raise
        plc_feedback(pending.get('position_job_id'), 'VERIFIED')
        event('plc', f'料架{rack_slot}层高补偿 Z_{rack_slot}[0..4] 已写入且逐值回读通过', '完成本次定位回写',
              f'料架{rack_slot} 5 个 Z 值回读一致，执行成功', event_code='plc.write_verified',
              elapsed_ms=round((perf_counter()-plc_started)*1000,2), z_values=z_values, values=local_xyz, **audit)
        delta_z = Decimal(str(z_values[f'layer_delta_z{rack_slot}_1']))
        cycle.position_delta_z = delta_z
        matrix = [
            [local_xyz.get(a, 0.0) for a in ('x', 'y', 'z')],
            [local_xyz.get(a, 0.0) for a in ('x2', 'y2', 'z2')],
        ]
        if all(a in local_xyz for a in ('x3', 'y3', 'z3')):
            matrix.append([local_xyz['x3'], local_xyz['y3'], local_xyz['z3']])
        if all(a in local_xyz for a in ('x4', 'y4', 'z4')):
            matrix.append([local_xyz['x4'], local_xyz['y4'], local_xyz['z4']])
        cycle.positioning_matrix = matrix
        cycle.save(update_fields=['position_delta_z', 'positioning_matrix', 'updated_at'])
        self._set_phase(
            cycle, StationPhase.WAIT_POSITION_RESET, event_type='POSITIONED',
            source=EventSource.VISION, message=f'{trigger_label}：料架{rack_slot}层高补偿 Z_{rack_slot}[0..4] 已写入 {addr_range}',
            payload={**local_xyz, 'rack_slot': rack_slot, 'z_values': z_values},
            workflow_state=WorkflowState.RACK_LOCATED,
        )
        return True

    def _position_reset(self, cycle, snapshot):
        if not self._acknowledged(cycle, 'position_done', 'position_success'):
            return False
        self._set_phase(cycle, StationPhase.WAIT_PRODUCT)
        return True

    def _recipe_trigger(self, cycle, snapshot):
        if not snapshot.get('recipe_verify_trigger'):
            return False
        self._record_input('recipe_verify_trigger', True, 46)
        height, spacing = self.vision.measure_recipe(cycle)
        recipe = cycle.rack.current_recipe
        tolerance = Decimal(str(recipe.tolerance_z))
        height_ok = abs(Decimal(str(height)) - recipe.layer_height) <= tolerance
        spacing_ok = abs(Decimal(str(spacing)) - recipe.layer_spacing) <= tolerance
        passed = bool(height_ok and spacing_ok)
        cycle.measured_layer_height = Decimal(str(height))
        cycle.measured_layer_spacing = Decimal(str(spacing))
        cycle.recipe_verified = passed
        cycle.save(update_fields=[
            'measured_layer_height', 'measured_layer_spacing',
            'recipe_verified', 'updated_at',
        ])
        self._write('boxing_allowed', passed, 49)
        self._write('recipe_verify_done', True, 48)
        if not passed:
            raise StationStepError(
                f'配方校验不通过：层高 {height:.3f}/{recipe.layer_height}，'
                f'层距 {spacing:.3f}/{recipe.layer_spacing}，容差 ±{tolerance}',
                AlarmSource.RECIPE,
            )
        self._set_phase(
            cycle, StationPhase.WAIT_RECIPE_RESET, event_type='RECIPE_VERIFIED',
            source=EventSource.VISION, message='实测层高层距在 MES 配方容差内',
            payload={'layer_height': height, 'layer_spacing': spacing},
            workflow_state=WorkflowState.RECIPE_VERIFIED,
        )
        return True

    def _recipe_reset(self, cycle, snapshot):
        if snapshot.get('recipe_verify_trigger'):
            return False
        self._write('boxing_allowed', False, 49)
        self._write('recipe_verify_done', False, 48)
        if cycle.recipe_verified is False:
            cycle.recipe_verified = None
            cycle.save(update_fields=['recipe_verified', 'updated_at'])
            self._set_phase(cycle, StationPhase.WAIT_RECIPE_VERIFY)
        else:
            self._set_phase(cycle, StationPhase.WAIT_POSITION)
        return True

    def _foam_trigger(self, cycle, snapshot):
        """Retired DB2.DBX68.4 handler; old callers cannot start a capture."""
        return False

    def _foam_reset(self, cycle, snapshot):
        return False

    def _mes_box_trigger(self, cycle, snapshot):
        from apps.core.constants import MesAction
        from apps.core.barcode_validator import validate_rack_barcode
        pending = self._accept(cycle, snapshot, 'boxing_trigger')
        if pending is None:
            return False
        rack_code = pending['data'].get('rack_barcode', cycle.rack.rack_code if cycle.rack_id else '')
        validation = validate_rack_barcode(rack_code)
        if not validation.is_valid:
            raise StationStepError(validation.error_message, AlarmSource.SCANNER)
        rack = self.production.get_or_create_rack(validation.cleaned_code)
        pending['rack_id'] = rack.pk
        round_id = pending['data'].get('rack_round') or cycle.io_state.get('active_rack_round') or ''
        slot = pending.get('data', {}).get('rack_slot', 1)
        previous = (cycle.io_state.get('channel_errors', {}).get(f'boxing_trigger:{slot}') or {}).get('pending') or {}
        if previous.get('mes_started') and previous.get('data', {}).get('rack_round') == round_id:
            raise StationStepError('上次封箱提交需核对 MES 结果；保留请求记录，禁止新触发重复提交', AlarmSource.MES)
        from apps.mes.binding_service import (
            get_or_create_round_binding,
            mark_boxing_result,
            validate_boxing_readiness,
        )
        binding = get_or_create_round_binding(rack.rack_code, round_id)
        # Ensure round_products from station state are mirrored on the ledger row.
        round_products = list(cycle.io_state.get('round_products', {}).get(round_id, []))
        if not round_products and cycle.rack_id == rack.pk and round_id == cycle.io_state.get('active_rack_round'):
            round_products = list(cycle.bound_product_codes or [])
        if round_products:
            merged_products = list(dict.fromkeys(list(binding.product_codes or []) + round_products))
            merged_bound = list(dict.fromkeys(list(binding.bound_product_codes or []) + round_products))
            if merged_products != (binding.product_codes or []) or merged_bound != (binding.bound_product_codes or []):
                binding.product_codes = merged_products
                binding.bound_product_codes = merged_bound
                binding.save(update_fields=['product_codes', 'bound_product_codes', 'updated_at'])
        if not pending.get('mes_started'):
            mark_err = (cycle.io_state.get('channel_errors') or {}).get(f'mark_trigger:{slot}') or {}
            mark_err_round = (mark_err.get('pending') or {}).get('data', {}).get('rack_round')
            has_unresolved_mark_error = bool(mark_err) and mark_err_round == round_id
            pending_error_detail = (
                f'本轮存在产品条码绑定异常，禁止自动封箱：{mark_err.get("message", "")}'
                if has_unresolved_mark_error else ''
            )
            ready, reason, _meta = validate_boxing_readiness(
                binding,
                has_unresolved_mark_error=has_unresolved_mark_error,
                pending_error_detail=pending_error_detail,
            )
            if not ready:
                mark_boxing_result(binding, success=False, error=reason)
                raise StationStepError(reason, AlarmSource.MES)
        if 'payload' not in pending:
            pending['payload'] = {'rack_code': rack.rack_code,
                'completed_at': timezone.now().isoformat()}
            self._save_io(cycle)
        try:
            response = self._mes_response(cycle, pending, MesAction.UPLOAD_BOXING_RESULT,
                lambda: self.mes.upload_boxing_result(pending['payload'], rack=rack))
        except RemotePending:
            raise
        except Exception as exc:
            mark_boxing_result(binding, success=False, error=f'封箱请求异常：{exc}')
            raise
        if not response.get('success'):
            err = response.get('error') or 'MES 封箱失败'
            mark_boxing_result(binding, success=False, error=err)
            raise StationStepError(err, AlarmSource.MES)
        from apps.mes.binding_service import sync_mes_parameters
        sync_mes_parameters(binding, response)
        bin_code = response.get('bin_code') or (response.get('mes_data') or {}).get('BinCode')
        bin_code = str(bin_code or '').strip()
        if not bin_code:
            err = 'MES 封箱已返回但缺少区位号，请查询确认，不重复封箱'
            mark_boxing_result(binding, success=False, error=err)
            raise StationStepError(err, AlarmSource.MES)
        returned_rack = response.get('rack_code') or (response.get('mes_data') or {}).get('RackCode')
        if returned_rack and str(returned_rack).strip() != rack.rack_code:
            err = 'MES 返回料框码与请求不一致，区位号未绑定'
            mark_boxing_result(binding, success=False, error=err)
            raise StationStepError(err, AlarmSource.MES)
        mark_boxing_result(binding, success=True, bin_code=bin_code)
        # Preserve the original rack/round association after the station moves on.
        cycle.io_state.setdefault('boxing_results', {})[round_id or pending['accepted_at']] = {
            'rack_id': rack.pk, 'rack_code': rack.rack_code, 'bin_code': bin_code,
            'completed_at': timezone.now().isoformat(),
        }
        if cycle.rack_id == rack.pk and round_id == cycle.io_state.get('active_rack_round'):
            cycle.bin_code = bin_code
            cycle.mes_upload_success = True
        cycle.save(update_fields=['io_state', 'bin_code', 'mes_upload_success', 'updated_at'])
        self._write('mes_upload_success', True, 74)
        self._write('mes_upload_done', True, 74)
        record('mes', f'料框 {pending["data"].get("rack_slot", 1)}（{rack.rack_code}）MES 封箱上传成功，区位号={bin_code}')
        self._set_phase(cycle, StationPhase.WAIT_BOXING_RESET, event_type='BOXING_UPLOADED',
            source=EventSource.MES, message=f'封箱成功，区位号 {bin_code}',
            payload={**pending['payload'], 'bin_code': bin_code})
        return True

    def _boxing_reset(self, cycle, snapshot):
        if 'mes_upload_done' in ACTIVE_OUTPUT_NAMES and self.plc.read_point('mes_upload_done'):
            return False
        if not cycle.mes_upload_success:
            self._set_phase(cycle, StationPhase.WAIT_BOXING)
            return True
        self._acknowledged(cycle, 'mes_upload_done')
        cycle.finished_at = timezone.now()
        cycle.save(update_fields=['finished_at', 'updated_at'])
        self._set_phase(cycle, StationPhase.COMPLETED, event_type='RACK_FULL',
            source=EventSource.PLC, message='MES 封箱及本地保存成功，PLC 已确认',
            workflow_state=WorkflowState.COMPLETED)
        return True

    def _lock(self, cycle, message, source):
        trigger = (cycle.io_state.get('pending') or {}).get('trigger')
        event(CATEGORIES.get(trigger, 'connection'), message, '锁定工位', '已进入锁定处理',
              level='ERROR', event_code='workflow.locked', cycle_id=cycle.pk)
        workflow = cycle.workflow if cycle.workflow_id else None
        product = cycle.product
        rack = cycle.rack or (product.rack if product else None)
        scene_by_phase = {
            StationPhase.WAIT_RACK: '场景一：料框到位',
            StationPhase.WAIT_RACK_RESET: '场景一：料框到位',
            StationPhase.WAIT_POSITION: '场景二：料架定位补偿',
            StationPhase.WAIT_POSITION_RESET: '场景二：料架定位补偿',
            StationPhase.WAIT_PRODUCT: '产品条码暂存',
            StationPhase.WAIT_MARK_RESET: '产品条码暂存',
            StationPhase.WAIT_RECIPE_VERIFY: '产品条码暂存',
            StationPhase.WAIT_RECIPE_RESET: '产品条码暂存',
            StationPhase.WAIT_FOAM: '场景三：泡棉检测',
            StationPhase.WAIT_FOAM_RESET: '场景三：泡棉检测',
            StationPhase.WAIT_BOXING: '场景四：装箱完成与上传',
            StationPhase.WAIT_BOXING_RESET: '场景四：装箱完成与上传',
        }
        recipe = rack.current_recipe if rack and rack.current_recipe_id else None
        self.alarms.create(
            source=source, message=message, level=AlarmLevel.ERROR,
            product=product, rack=rack, workflow=workflow,
            lock_workstation=True,
            scene=scene_by_phase.get(cycle.phase, '工位流程'),
            phase=cycle.phase,
            context={
                'station_cycle_id': cycle.pk,
                'loaded_quantity': cycle.loaded_quantity,
                'planned_quantity': cycle.planned_quantity,
                'position_delta_z': (
                    float(cycle.position_delta_z)
                    if cycle.position_delta_z is not None else None
                ),
                'measured_layer_height': (
                    float(cycle.measured_layer_height)
                    if cycle.measured_layer_height is not None else None
                ),
                'measured_layer_spacing': (
                    float(cycle.measured_layer_spacing)
                    if cycle.measured_layer_spacing is not None else None
                ),
                'recipe_layer_height': (
                    float(recipe.layer_height) if recipe else None
                ),
                'recipe_layer_spacing': (
                    float(recipe.layer_spacing) if recipe else None
                ),
                'recipe_tolerance_z': (
                    float(recipe.tolerance_z) if recipe else None
                ),
            },
        )
        cycle.resume_phase = cycle.phase
        cycle.is_locked = True
        cycle.last_error = message
        cycle.phase = StationPhase.LOCKED
        cycle.save(update_fields=[
            'resume_phase', 'is_locked', 'last_error', 'phase', 'updated_at',
        ])
        if workflow:
            previous_state = workflow.current_state
            workflow.last_error = message
            workflow.current_state = WorkflowState.LOCKED
            workflow.is_locked = True
            workflow.save(update_fields=[
                'last_error', 'current_state', 'is_locked', 'updated_at',
            ])
            workflow.product.current_state = WorkflowState.LOCKED
            workflow.product.save(update_fields=['current_state', 'updated_at'])
            WorkflowEvent.objects.create(
                workflow=workflow, event_type='STATION_LOCKED',
                from_state=previous_state, to_state=WorkflowState.LOCKED,
                source=EventSource.SYSTEM, occurred_at=timezone.now(),
                message=message, success=False,
            )
        try:
            self._write('workstation_locked', True, 74)
        except Exception:
            pass

    def unlock(self, cycle, operator_note=''):
        if cycle.phase != StationPhase.LOCKED:
            return cycle
        pending = cycle.io_state.get('pending') or {}
        trigger = pending.get('trigger')
        bits = {'rack_trigger': ('rack_done',), 'mark_trigger': ('product_mes_upload_done',),
                'position_trigger': ('position_done', 'position_success'),
                'foam_trigger': ('foam_done',), 'boxing_trigger': ('mes_upload_done',)}
        if any(self.plc.read_point(bit) for bit in bits.get(trigger, ()) if bit in ACTIVE_OUTPUT_NAMES):
            raise StationStepError('请先由 PLC 读取并复位本次完成反馈，再解除锁定', AlarmSource.DEVICE)
        if trigger in ('rack_trigger', 'foam_trigger') or (
            trigger == 'position_trigger' and 'values' not in pending
        ) or (trigger == 'mark_trigger' and not pending.get('product_id')):
            cycle.io_state.pop('pending', None)
            cycle.io_state.get('channels', {}).pop(trigger, None)
            queue = cycle.io_state.get('listener_queue', [])
            if pending in queue:
                queue.remove(pending)
            self._save_io(cycle)
        # Preserve MES responses and valid calculated data for local recovery.
        # Resume from the phase that failed. Result/done outputs must first wait
        # for the PLC trigger to reset before allowing a retry.
        if trigger:
            resume = StationPhase.WAIT_RACK if trigger == 'rack_trigger' else StationPhase.WAIT_PRODUCT
        elif cycle.recipe_verified is False:
            resume = StationPhase.WAIT_RECIPE_RESET
        elif cycle.foam_passed is False:
            resume = StationPhase.WAIT_FOAM_RESET
        elif cycle.mes_upload_success is False:
            resume = StationPhase.WAIT_BOXING_RESET
        else:
            resume = cycle.resume_phase or StationPhase.WAIT_RACK
        # PLC unlock is part of the operation: do it before committing database
        # state so a communication failure cannot show a false unlocked status.
        self._write('workstation_locked', False, 74)
        cycle.is_locked = False
        cycle.last_error = ''
        cycle.phase = resume
        cycle.resume_phase = ''
        cycle.save(update_fields=[
            'is_locked', 'last_error', 'phase', 'resume_phase', 'recipe_verified', 'foam_passed',
            'mes_upload_success', 'updated_at',
        ])
        if cycle.workflow_id:
            workflow_state = self._workflow_state_for_phase(resume)
            cycle.workflow.is_locked = False
            cycle.workflow.last_error = ''
            cycle.workflow.current_state = workflow_state
            cycle.workflow.current_stage = STATE_STAGE_MAP.get(
                workflow_state, cycle.workflow.current_stage,
            )
            cycle.workflow.save(update_fields=[
                'is_locked', 'last_error', 'current_state', 'current_stage', 'updated_at',
            ])
            cycle.workflow.product.current_state = workflow_state
            cycle.workflow.product.save(update_fields=['current_state', 'updated_at'])
            WorkflowEvent.objects.create(
                workflow=cycle.workflow, event_type='STATION_UNLOCKED',
                from_state=StationPhase.LOCKED, to_state=resume,
                source=EventSource.OPERATOR, occurred_at=timezone.now(),
                message=operator_note or '人工解除工位锁定', success=True,
            )
        return cycle

    @staticmethod
    def _workflow_state_for_phase(phase):
        if phase in (StationPhase.WAIT_PRODUCT, StationPhase.WAIT_MARK_RESET):
            return WorkflowState.BARCODE_READ
        if phase in (StationPhase.WAIT_RACK, StationPhase.WAIT_RACK_RESET):
            return WorkflowState.RECIPE_LOADED
        if phase in (StationPhase.WAIT_POSITION, StationPhase.WAIT_POSITION_RESET):
            return WorkflowState.RECIPE_LOADED
        if phase in (StationPhase.WAIT_RECIPE_VERIFY, StationPhase.WAIT_RECIPE_RESET):
            return WorkflowState.RACK_LOCATED
        if phase in (StationPhase.WAIT_FOAM, StationPhase.WAIT_FOAM_RESET):
            return WorkflowState.RECIPE_VERIFIED
        return WorkflowState.BOXING
