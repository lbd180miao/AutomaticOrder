"""Server-owned PLC-triggered camera pipeline with continuous manual preview.

Acquisition overwrites one latest-frame slot; inference never builds a backlog.
Automatic live detection publishes its verdict to DB2.DBX96.1.
"""
import atexit
import copy
import threading
import time
import uuid

from .algorithms.foam_stream import FoamStreamInspector
from .foam_video_sessions import profile_path, encode_preview
from .foam_selection import current_selection, debug_selection


class LiveFoamRuntime:
    def __init__(self):
        self.lock = threading.RLock()
        self.halt = threading.Event()
        self.changed = threading.Event()
        self.threads = []
        self.latest = None
        self.result = None
        self.image = None
        self.error = ''
        self.generation = 0
        self.started_at = None
        self.result_at = 0
        self.ng_event = 0
        self.preview = None
        self.preview_at = 0
        self.processing_fps = 0
        self.session_id = uuid.uuid4().hex
        self.processing_error = ''
        self.plc_error = ''
        self.audit_states = {}
        self.selection = None
        self.automatic_requested = False
        self.trigger_pending = threading.Event()
        self._completion_reset_pending = False
        self.trigger_phase = 'waiting'
        self.trigger_value = None
        self.trigger_received_at = None
        self.recording_source = 'DB2.DBX210.4 0→1'
        self.recording_path = ''
        self.recording_duration = None
        self.configured_duration = None
        self.configured_video_dir = None
        self.cleanup_at = 0
        self._manual_mode = False
        self._last_plc_passed = None
        self._last_plc_sync_at = 0.0
        self._last_init_retry_at = 0.0
        self._last_warm_retry_at = -10.0
        self._cached_selection = None
        self._selection_checked_at = 0.0
        from apps.devices.repeated_events import RepeatedEvents
        self.audit_summary = RepeatedEvents(emit_summaries=False)

    def _audit(self, key, state, cause, action, result, level='INFO', *,
               category='2d', event_code=None, generation=None, **extra):
        gen = self.generation if generation is None else generation
        self.audit_states[key] = state
        self.audit_summary.observe(
            'foam.' + key, (gen, state), category, cause, action, result,
            level=level, event_code=event_code, session=self.session_id, generation=gen, **extra,
        )

    def _audit_plc_write(self, adapter, point_name, value, stage, *, generation=None, error=''):
        from apps.devices.plc_db100 import POINTS_BY_NAME, format_db_address, get_db_number
        plc_points = getattr(adapter, 'points_by_name', None)
        point = (plc_points.get(point_name) if isinstance(plc_points, dict) else None) or POINTS_BY_NAME[point_name]
        raw_db = getattr(adapter, 'db_number', None)
        db_number = raw_db if isinstance(raw_db, int) else get_db_number()
        address = format_db_address(point.data_type, point.offset, point.bit, db_number=db_number)
        label = f'{point.description}（{point.name}）'
        display = '开(1)' if value else '关(0)'
        failed = bool(error)
        self._audit(
            f'plc-{point_name}',
            (stage, bool(value), failed),
            '业务流程要求更新输出',
            f'写入 {label} = {display}',
            ('写调用失败：' + error) if failed else 'PLC 写入成功',
            level='ERROR' if failed else 'INFO',
            category='plc',
            event_code='plc.write_failed' if failed else 'plc.output_written',
            generation=generation,
            point=point_name,
            value=bool(value),
            db=db_number,
            offset=point.offset,
            bit=point.bit,
            address=address,
        )

    def set_manual(self, enabled, recipe_id=None):
        from apps.devices.plc_position_debug import ownership, active
        # The same cross-process lock guards a complete automatic dispatch.
        # Never acknowledge a pause while that dispatch is still executing.
        with ownership(wait_timeout=0.5) as (state, save):
            if enabled and not state.get('foam_manual') and active(state):
                raise ValueError('其他工序正在调试，请先退出该调试')
            if not enabled:
                # Releasing the persisted pause must not depend on a camera or
                # recipe being available. Invalidate old OK before dispatch resumes.
                state['foam_manual'] = False
                state['foam_debug_recipe_id'] = None
                save()
                with self.lock:
                    self._manual_mode = False
                    self.generation += 1
                    self.trigger_pending.clear()
                    self.trigger_phase = 'waiting'
                    self.trigger_received_at = None
                    self.recording_source = 'DB2.DBX210.4 0→1'
                    self.recording_duration = None
                    self.result = self.image = None
                    self.result_at = 0
                    self.error = ''
                    self.processing_error = ''
                    self._last_plc_passed = None
                    self._last_plc_sync_at = 0.0
                    self._selection_checked_at = 0.0
                from django.conf import settings
                if getattr(settings, 'FOAM_STREAM_AUTO_START', False):
                    try:
                        self.start()
                    except Exception as exc:
                        with self.lock:
                            self.error = f'已退出手动调试；2D 触发检测启动失败：{exc}'
                self._audit('mode', False, '人工退出调试', '解除手动暂停并使旧结果失效',
                            '自动工序可恢复；视觉检测是否就绪请查看检测状态')
                return
            if recipe_id is not None:
                self.start(selection=debug_selection(recipe_id))
            else:
                self.start()
            state['foam_manual'] = bool(enabled)
            self._manual_mode = bool(enabled)
            state['foam_debug_recipe_id'] = recipe_id if enabled else None
            save()
            self.reset()
            self._audit('mode', bool(enabled), '人工切换检测模式',
                        '进入手动观察' if enabled else '恢复自动观察', '自动模式等待 210.4 上升沿按配方时间录制；手动模式连续观察且暂停回写')

    def select_debug_recipe(self, recipe_id):
        from apps.devices.plc_position_debug import ownership
        with ownership(wait_timeout=0.5) as (state, save):
            if not state.get('foam_manual'):
                raise ValueError('请先进入手动连续调试，再切换相机调试配方')
            debug_selection(recipe_id)
            state['foam_debug_recipe_id'] = recipe_id
            save()
            self.reset()

    @staticmethod
    def active_selection():
        from apps.devices.plc_position_debug import ownership
        with ownership(wait_timeout=0.5) as (state, save):
            recipe_id = state.get('foam_debug_recipe_id') if state.get('foam_manual') else None
        return debug_selection(recipe_id) if recipe_id else current_selection()

    @staticmethod
    def manual_status():
        from apps.devices.plc_position_debug import ownership
        with ownership(wait_timeout=0.05) as (state, save):
            return bool(state.get('foam_manual'))

    def _refresh_selection_after_recipe_change(self):
        try:
            selection = current_selection()
            detector = FoamStreamInspector(profile_path(selection.get('foam_algorithm', 'rack_2_3')), foam_color=selection['foam_color'], foam_algorithm=selection.get('foam_algorithm', 'rack_2_3'))
        except Exception as exc:
            with self.lock:
                self._cached_selection = None
                self._selection_checked_at = time.monotonic()
                self.configured_duration = None
                self.configured_video_dir = None
                self.processing_error = f'检测初始化失败，正在重试：{exc}'
                if self.trigger_phase == 'complete':
                    self.result_at = 0
                    self._last_plc_passed = None
                if self.error.startswith(('默认配方已保存；', '工作料框已切换；')):
                    self.error = ''
            return
        with self.lock:
            self._cached_selection = selection
            self._selection_checked_at = time.monotonic()
            self.configured_duration = selection.get('foam_duration_seconds')
            self.configured_video_dir = selection.get('video_2d_dir')
            if self.trigger_phase == 'complete' and selection != self.selection:
                self.result_at = 0
                self._last_plc_passed = None
            if self.trigger_phase not in ('recording', 'analyzing', 'complete'):
                self.detector = detector
                self.selection = selection
                self.processing_error = ''
            elif self.processing_error.startswith('检测初始化失败'):
                self.processing_error = ''
            if self.error.startswith(('默认配方已保存；', '工作料框已切换；')):
                self.error = ''

    def start(self, *, selection=None):
        with self.lock:
            if any(t.is_alive() for t in self.threads):
                if self.halt.is_set():
                    raise RuntimeError('相机正在停止，请稍后重试')
                already_running = True
            else:
                already_running = False
        if already_running:
            if selection is None:
                self._refresh_selection_after_recipe_change()
            return
        # Load DB selection and disk templates outside self.lock so status()/UI
        # and PLC threads never stall behind slow I/O.
        processing_error = ''
        try:
            selection = selection or current_selection()
            detector = FoamStreamInspector(profile_path(selection.get('foam_algorithm', 'rack_2_3')), foam_color=selection['foam_color'], foam_algorithm=selection.get('foam_algorithm', 'rack_2_3'))
        except Exception as exc:
            # Preview must remain available while recipe/algorithm setup retries.
            selection, detector = None, None
            processing_error = f'检测初始化失败，正在重试：{exc}'
        started_selection = selection
        with self.lock:
            if any(t.is_alive() for t in self.threads):
                if self.halt.is_set():
                    raise RuntimeError('相机正在停止，请稍后重试')
                return
            from apps.devices.adapters.camera import CameraAdapter
            with CameraAdapter._capture_lock:
                if CameraAdapter._stream_active:
                    raise RuntimeError('2D 相机已有连续采集任务')
                CameraAdapter._stream_active = True
            try:
                self.detector = detector
                self.selection = selection
                self._cached_selection = selection
                self._selection_checked_at = time.monotonic()
                self.configured_duration = selection.get('foam_duration_seconds') if selection else None
                self.configured_video_dir = selection.get('video_2d_dir') if selection else None
                self.recording_duration = None
                self.halt.clear()
                self.trigger_pending.clear()
                self.trigger_phase = 'waiting'
                self.trigger_value = None
                self.trigger_received_at = None
                self._last_warm_retry_at = -10.0
                self.changed.clear()
                self.latest = self.result = self.image = None
                self.preview = None
                self.preview_at = 0
                self.processing_fps = 0
                self.result_at = 0
                self.error = ''
                self.processing_error = processing_error
                self._last_plc_passed = None
                self._last_plc_sync_at = 0.0
                self._last_init_retry_at = time.monotonic()
                self.started_at = time.monotonic()
                self.generation += 1
                self.threads = [threading.Thread(target=self._capture,name='foam-live-capture',daemon=True),
                                threading.Thread(target=self._process,name='foam-live-detect',daemon=True),
                                threading.Thread(target=self._write_plc,name='foam-live-plc',daemon=True)]
                for thread in self.threads:
                    thread.start()
            except Exception:
                with CameraAdapter._capture_lock:
                    CameraAdapter._stream_active = False
                self.halt.set()
                raise
        self._audit('lifecycle', 'running', '收到 2D 泡棉触发检测启动请求', '启动触发监听与检测线程',
                    f'已启动；使用模板 {profile_path((started_selection or {}).get("foam_algorithm", "rack_2_3"))}；自动模式等待 DB2.DBX210.4 上升沿并回写 DB2.DBX96.0 / DB2.DBX96.1')

    def stop(self):
        was_running = any(t.is_alive() for t in self.threads)
        self.halt.set()
        self.changed.set()
        self.trigger_pending.set()
        for thread in self.threads:
            thread.join(timeout=1)
        if was_running:
            self._audit('lifecycle', 'stopping' if any(t.is_alive() for t in self.threads) else 'stopped',
                        '收到停止请求或程序退出', '停止 2D 泡棉检测',
                        '仍有线程退出中' if any(t.is_alive() for t in self.threads) else '采集和检测线程已停止')

    def reset(self):
        reset_generation = None
        with self.lock:
            if any(t.is_alive() for t in self.threads):
                self.generation += 1
                reset_generation = self.generation
                self.trigger_pending.clear()
                self.trigger_phase = 'waiting'
                self.trigger_received_at = None
                self.recording_source = 'DB2.DBX210.4 0→1'
                self.recording_duration = None
                self.result = self.image = None
                self.result_at = 0
                self.error = ''
                self.processing_error = ''
                self._last_plc_passed = None
                self._last_plc_sync_at = 0.0
                self._selection_checked_at = 0.0
                self.audit_states.pop('decision', None)
        if reset_generation is not None:
            self._audit('reset', reset_generation, '检测模式或模板重置', '清除上一轮判定', '等待新触发或新帧重新判断；自动模式由结果线程同步 PLC', generation=reset_generation)

    def _capture(self):
        from django.db import close_old_connections
        from apps.devices.adapters.camera import CameraAdapter
        adapter = CameraAdapter()
        index = 0
        was_manual = False
        try:
            while not self.halt.is_set():
                from apps.devices.plc_position_debug import DebugBusy
                try:
                    manual = self.manual_status()
                    self._manual_mode = manual
                except DebugBusy:
                    self.halt.wait(.02)
                    continue
                if was_manual and not manual:
                    adapter.stop_grabbing()
                was_manual = manual
                from .foam_trigger_video import cleanup_recordings, record_and_analyze
                from .recipe_paths import configured_video_2d_dirs
                if time.monotonic() >= self.cleanup_at:
                    try:
                        cleanup_recordings(directories=configured_video_2d_dirs())
                        self.cleanup_at = time.monotonic() + 3600
                    except Exception as exc:
                        self._audit('cleanup', 'failed', str(exc), '清理两天前的触发录像', '稍后重试', 'ERROR')
                        self.cleanup_at = time.monotonic() + 60
                if not manual:
                    if (self.processing_error.startswith('检测初始化失败')
                            and self.trigger_phase == 'waiting'
                            and time.monotonic() >= self._last_init_retry_at + 1.0):
                        close_old_connections()
                        self._last_init_retry_at = time.monotonic()
                        self._refresh_selection_after_recipe_change()
                    if (not self.trigger_pending.is_set()
                            and self.trigger_phase not in ('recording', 'analyzing')
                            and not CameraAdapter.is_worker_warm()
                            and time.monotonic() >= self._last_warm_retry_at + 5.0):
                        try:
                            adapter.warm_worker(
                                'CAM-INSPECT-FOAM-01', 'FOAM_INSPECTION',
                                continuous=True, halt_event=self.halt,
                            )
                            self._audit('standby', 'warm', '2D 自动触发空闲热待命', '保持海康相机进程与设备就绪（未启流，0 带宽占用）',
                                        '下次 210.4 触发将跳过 1~2 秒冷启动延迟')
                        except Exception as exc:
                            self._last_warm_retry_at = time.monotonic()
                            if not self.halt.is_set():
                                self._audit('standby', 'retry', str(exc), '2D 相机热待命预热暂未就绪',
                                            '不影响触发监听；5 秒后重试热待命', 'WARN')
                    if not self.trigger_pending.wait(.1):
                        continue
                    with self.lock:
                        if not self.trigger_pending.is_set() or self.trigger_phase != 'recording':
                            continue
                        if self._completion_reset_pending:
                            continue  # PLC clear must succeed before recording starts.
                        self.trigger_pending.clear()
                        generation = self.generation
                    try:
                        close_old_connections()
                        record_and_analyze(self, adapter, generation)
                    except Exception as exc:
                        self._last_warm_retry_at = time.monotonic()
                        with self.lock:
                            if generation == self.generation:
                                self.error = f'2D 触发检测失败：{exc}'
                                self.result = self.image = None
                                self.result_at = 0
                                self.trigger_phase = 'failed'
                        self._audit('trigger', 'failed', str(exc), '结束本次检测', '等待下一次 210.4 上升沿', 'ERROR')
                    continue
                with self.lock:
                    generation = self.generation
                try:
                    raw = adapter.acquire_frame('CAM-INSPECT-FOAM-01','FOAM_INSPECTION',continuous=True)
                    image = adapter.decode_frame(raw)
                    now = time.monotonic()
                    preview = encode_preview(image) if now-self.preview_at >= .1 else None
                except Exception as exc:
                    self._audit('capture', 'failed', str(exc), '暂停使用旧帧并安排相机重连',
                                '当前结果失效；每 2 秒重试，自动模式清除 PLC 合格位', 'ERROR')
                    with self.lock:
                        self.error = f'相机断流，正在重连：{exc}'
                        self.latest = None
                        self.result_at = 0
                    if self.halt.wait(2):
                        break
                    continue
                with self.lock:
                    if generation != self.generation:
                        continue
                    self._audit('capture', 'ok', '收到有效相机图像', '恢复或继续连续采集', '图像送入检测；相机采集正常')
                    self.error = ''
                    self.latest = (index,now,image,generation)
                    if preview is not None:
                        self.preview, self.preview_at = preview, now
                index += 1
                self.changed.set()
        except Exception as exc:
            self._audit('capture', 'stopped', str(exc), '终止连续采集', '采集失败，等待重新启动', 'ERROR')
            with self.lock:
                self.error = f'连续采集失败：{exc}'
            self.halt.set()
            self.changed.set()
        finally:
            close_old_connections()
            with CameraAdapter._capture_lock:
                try:
                    CameraAdapter.close_worker()
                finally:
                    CameraAdapter._stream_active = False

    def _process(self):
        from django.db import close_old_connections
        from apps.devices.plc_position_debug import DebugBusy
        last_index, generation = -1, -1
        try:
            while not self.halt.is_set():
                self.changed.wait(.2)
                self.changed.clear()
                try:
                    if not self.manual_status():
                        continue
                    close_old_connections()
                    selection = self.active_selection()
                    if self.detector is None or selection != self.selection:
                        detector = FoamStreamInspector(profile_path(selection.get('foam_algorithm', 'rack_2_3')), foam_color=selection['foam_color'], foam_algorithm=selection.get('foam_algorithm', 'rack_2_3'))
                        with self.lock:
                            self.detector, self.selection = detector, selection
                            self.generation += 1
                            self.result = self.image = None
                            self.result_at = 0
                            self.processing_error = ''
                except DebugBusy:
                    continue
                except Exception as exc:
                    with self.lock:
                        self.processing_error = f'视觉配方读取失败：{exc}'
                        self.result = self.image = None
                        self.result_at = 0
                    generation = -1
                    self.halt.wait(.2)
                    continue
                with self.lock:
                    latest = self.latest
                    current_generation = self.generation
                if latest is None or latest[0] == last_index:
                    continue
                index, timestamp, frame, gen = latest
                if gen != current_generation:
                    continue
                if gen != generation:
                    self.detector.reset()
                    generation = gen
                try:
                    result = self.detector.process(frame,timestamp=timestamp-self.started_at,frame_id=index)
                    result.update(selection)
                    preview = encode_preview(frame,result)
                except Exception as exc:
                    self._audit('process', 'failed', str(exc), '清除旧结果并重置判定器', '等待下一帧重试；自动模式由结果线程同步 PLC', 'ERROR')
                    with self.lock:
                        self.processing_error = f'检测异常，正在重试：{exc}'
                        self.result = self.image = None
                        self.result_at = 0
                    generation = -1
                    last_index = index
                    self.halt.wait(.2)
                    continue
                if result['state'] != 'NORMAL':
                    from .foam_ng_log import record
                    # Never publish or discard a confirmed NG before its audit is durable.
                    while not self.halt.is_set():
                        try:
                            record(f'{self.session_id}:{gen}:{index}', result)
                            break
                        except Exception as exc:
                            self._audit('archive', 'failed', str(exc), '重试保存 NG 依据', '暂停发布该结果，1 秒后重试', 'ERROR')
                            with self.lock:
                                self.processing_error = f'NG 日志保存失败，正在重试：{exc}'
                            self.halt.wait(1)
                    if self.halt.is_set():
                        break
                with self.lock:
                    if gen != self.generation:
                        continue
                    previous = self.result or {}
                    if self.audit_states.get('archive') == 'failed':
                        self._audit('archive', 'ok', 'NG 日志保存恢复', '发布已保存的判定', 'NG 依据已持久化')
                    self._audit('process', 'ok', '当前帧计算成功', '发布有效检测结果', '检测计算正常；自动模式由结果线程同步 PLC')
                    decision = (result['state'], tuple((k, v.get('state')) for k, v in sorted(result.get('sides', {}).items())))
                    import json
                    evidence = {k: {a: b for a, b in v.items() if a != 'polygon'} for k, v in result.get('sides', {}).items()}
                    self._audit('decision', decision, '新帧判定与上一状态不同或首次判定',
                                f"检测帧 {index}，状态 {previous.get('state', '无结果')} → {result['state']}",
                                '依据：' + json.dumps({'sides': evidence, 'registration': result.get('registration')}, ensure_ascii=False) + '；自动模式由结果线程回写 DB2.DBX96.0 / DB2.DBX96.1',
                                'ERROR' if result['state'] != 'NORMAL' else 'INFO',
                                raw_state=result['state'], effective_result='NG' if result['state'] != 'NORMAL' else 'OK')
                    if result['state'] != 'NORMAL' and (not previous or previous.get('state') == 'NORMAL'):
                        self.ng_event += 1
                    self.result, self.image = result, preview
                    self.processing_error = ''
                    self.processing_fps = 1 / max(.001, timestamp-self.result_at) if self.result_at else 0
                    self.result_at = timestamp
                last_index = index
        except Exception as exc:
            self._audit('process', 'stopped', str(exc), '终止连续检测', '等待重新启动；自动模式由结果线程同步 PLC', 'ERROR')
            with self.lock:
                self.error = f'连续检测失败：{exc}'
            self.halt.set()
        finally:
            close_old_connections()

    def _sync_plc(self, adapter, *, stopping=False, force=True):
        from apps.devices.plc_position_debug import ownership, active
        if self.recording_source == '手动录制按钮':
            return
        now = time.monotonic()
        selection = self._cached_selection
        if (force or stopping or self.trigger_phase == 'complete'
                or now - self._selection_checked_at >= 0.25 or selection is None):
            # Read DB recipe state outside the PLC file lock to avoid starving
            # StationWorkflowService and interactive PLC/recipe actions.
            try:
                selection = current_selection()
            except Exception:
                selection = None
            self._cached_selection = selection
            self._selection_checked_at = now

        def compute_passed():
            with self.lock:
                if selection is not None:
                    self.configured_duration = selection.get('foam_duration_seconds')
                    self.configured_video_dir = selection.get('video_2d_dir')
                if self.trigger_phase == 'complete' and selection != self.selection:
                    self.result_at = 0
                fresh = (not stopping and not self.halt.is_set()
                         and selection is not None and selection == self.selection
                         and not self.error and not self.processing_error
                         and self.result_at and self.trigger_phase == 'complete')
                # Only confirmed bilateral foam evidence may pass.
                return bool(fresh and self.result is not None
                            and self.result.get('state') == 'NORMAL')

        if not force and not stopping:
            passed_preview = compute_passed()
            with self.lock:
                if (self._last_plc_passed is not None
                        and not self._completion_reset_pending
                        and self._last_plc_passed == passed_preview
                        and getattr(self, '_last_plc_phase', None) == self.trigger_phase
                        and now - self._last_plc_sync_at < 0.5):
                    return
        # Match the mode switch's lock order; no automatic writes during debug.
        written = []
        failed_write = None
        write_exc = None
        with ownership() as (state, save):
            if active(state) or self.recording_source == '手动录制按钮':
                return
            passed = compute_passed()
            # Network timeouts must not hold the camera/preview lock.
            with self.lock:
                generation = self.generation
                phase = self.trigger_phase
                done = bool(not stopping and not self.halt.is_set()
                            and phase in ('complete', 'failed'))
                need_reset = bool(self._completion_reset_pending)
            stage = ('stopping' if stopping else
                     'done' if done else
                     'running' if phase in ('recording', 'analyzing') else phase)
            try:
                if need_reset:
                    failed_write = ('foam_done', False, 'reset')
                    adapter.write_point('foam_done', False)
                    written.append(failed_write)
                    failed_write = None
                    with self.lock:
                        self._completion_reset_pending = False
                        self.trigger_pending.set()
                failed_write = ('foam_ok', passed, stage)
                adapter.write_point('foam_ok', passed)
                written.append(failed_write)
                failed_write = None
                if done:
                    failed_write = ('foam_done', True, 'done')
                    adapter.write_point('foam_done', True)
                    written.append(failed_write)
                    failed_write = None
            except Exception as exc:
                write_exc = exc
        for point_name, point_value, point_stage in written:
            self._audit_plc_write(adapter, point_name, point_value, point_stage, generation=generation)
        if write_exc is not None:
            if failed_write is not None:
                self._audit_plc_write(adapter, failed_write[0], failed_write[1], failed_write[2],
                                      generation=generation, error=str(write_exc))
            raise write_exc
        with self.lock:
            self._last_plc_passed = passed
            self._last_plc_phase = phase
            self._last_plc_sync_at = time.monotonic()
            self.plc_error = ''
        if self.audit_states.get('plc') == 'failed':
            self._audit('plc', 'ok', 'PLC 通信恢复', '恢复泡棉触发监听与结果回写', '泡棉 PLC 通信正常')

    def _write_plc(self):
        from apps.devices.services import get_plc_adapter
        from apps.devices.plc_position_debug import DebugBusy
        from django.db import close_old_connections
        adapter = None
        last_db_cleanup = time.monotonic()
        try:
            while not self.halt.is_set():
                delay = .02
                try:
                    now = time.monotonic()
                    if adapter is None or now - last_db_cleanup >= 5.0:
                        close_old_connections()
                        last_db_cleanup = now
                    if adapter is None:
                        adapter = get_plc_adapter()
                    self.observe_trigger(bool(adapter.read_point('foam_trigger')), adapter=adapter)
                    self._sync_plc(adapter, force=False)
                except DebugBusy:
                    pass
                except Exception as exc:
                    with self.lock:
                        self.plc_error = f'泡棉结果写入 PLC 失败，正在重试：{exc}'
                        self._last_plc_passed = None
                        self._last_plc_sync_at = 0.0
                    self._audit('plc', 'failed', str(exc), '重试写入 DB2.DBX96.0 / DB2.DBX96.1',
                                '触发监听继续运行', 'ERROR')
                    if adapter is not None:
                        try:
                            adapter.disconnect()
                        except Exception:
                            pass
                    adapter = None
                    with self.lock:
                        self.trigger_value = None
                        self.result_at = 0
                    delay = 1
                self.halt.wait(delay)
        finally:
            if adapter is not None:
                try:
                    self._sync_plc(adapter, stopping=True)
                except Exception as exc:
                    with self.lock:
                        self.plc_error = f'停止检测时清除 PLC 合格位失败：{exc}'
                finally:
                    adapter.disconnect()
            close_old_connections()

    def observe_trigger(self, value, *, adapter=None):
        with self.lock:
            changed = self.trigger_value is None or value != self.trigger_value
        if changed:
            from apps.devices.plc_db100 import get_points_by_name, format_db_address, get_db_number
            points = getattr(adapter, 'points_by_name', None)
            point = (points.get('foam_trigger') if isinstance(points, dict) else None) or get_points_by_name()['foam_trigger']
            db = getattr(adapter, 'db_number', None)
            db = db if isinstance(db, int) else get_db_number()
            foam_addr = format_db_address(point.data_type, point.offset, point.bit, db_number=db)
            self._audit('trigger-input', bool(value), 'PLC 输入发生变化',
                        '读取泡棉视觉检测触发', '已读取触发电平', category='plc',
                        event_code='plc.input_changed', point='foam_trigger', value=bool(value),
                        db=db, offset=point.offset, bit=point.bit,
                        address=foam_addr)
        with self.lock:
            rising = value and self.trigger_value is False
            if not rising:
                self.trigger_value = value
                return False
        manual = self.manual_status()
        with self.lock:
            rising = value and self.trigger_value is False
            self.trigger_value = value
            if not rising:
                return False
            from apps.devices.plc_db100 import format_db_address, get_active_profile
            active_profile = get_active_profile()
            foam_pt = active_profile.points_by_name['foam_trigger']
            trigger_label = format_db_address(foam_pt.data_type, foam_pt.offset, foam_pt.bit, db_number=active_profile.db_number)
            if manual:
                self._audit('trigger-manual-ignored', (self.generation, trigger_label),
                            f'收到 2D 泡棉触发信号 {trigger_label} 0→1',
                            '当前处于手动调试模式，忽略本次自动触发',
                            '请退出手动调试后再由 PLC 触发自动检测', 'WARN',
                            event_code='foam.trigger_ignored')
                return False
            return self._queue_recording(f'{trigger_label} 0→1')

    def manual_record(self):
        from apps.devices.plc_position_debug import ownership, active
        with ownership(wait_timeout=0.5) as (state, save):
            if active(state):
                raise ValueError('请先退出手动调试并恢复自动，再手动录制')
            self.start()
            with self.lock:
                if not self._queue_recording('手动录制按钮'):
                    raise ValueError('当前正在录制或分析，请完成后再手动录制')

    def _queue_recording(self, source):
        """Called under self.lock by both PLC and operator triggers."""
        trigger_cause = source if source == '手动录制按钮' else f'收到 2D 泡棉触发信号 {source}'
        if self.trigger_phase in ('recording', 'analyzing'):
            self._audit('trigger-busy', self.generation, trigger_cause, '拒绝重叠录像', '当前检测未完成，请完成后重新触发', 'WARN')
            return False
        self.generation += 1
        self.result = self.image = self.latest = None
        self.result_at = 0
        self.error = self.processing_error = ''
        self.recording_path = ''
        self.recording_duration = None
        self.recording_source = source
        self.trigger_received_at = time.monotonic()
        self.trigger_phase = 'recording'
        self._completion_reset_pending = source != '手动录制按钮'
        if self._completion_reset_pending:
            self.trigger_pending.clear()
        else:
            self.trigger_pending.set()
        duration = self.configured_duration
        action = f'录制 {duration} 秒并分析录像' if duration else '按配方检测时间录制并分析录像'
        self._audit('trigger', self.generation, trigger_cause, action, '清除上一轮结果，开始本次检测')
        return True

    def status(self):
        manual = self._manual_mode
        with self.lock:
            age = time.monotonic()-self.result_at if self.result_at else None
            running = bool(self.threads) and not self.halt.is_set() and all(t.is_alive() for t in self.threads)
            stale = not running or bool(self.error or self.processing_error) or age is None or (age > 3.0 if manual else self.trigger_phase != 'complete')
            preview_stale = (
                not running or bool(self.error) or self.preview is None
                or (time.monotonic() - self.preview_at > 2
                    and not (not manual and self.trigger_phase == 'analyzing'))
            )
            # The main detection card must show the exact analyzed frame with
            # side boxes. Never put old result polygons on a newer raw frame.
            annotated = not stale and self.result is not None and self.image is not None
            from apps.devices.adapters.camera import CameraAdapter
            return {'running':running,'stopping':self.halt.is_set() and any(t.is_alive() for t in self.threads),
                    'trigger_phase':self.trigger_phase, 'trigger_value':self.trigger_value,
                    'camera_standby_warm':CameraAdapter.is_worker_warm(),
                    'manual_recording':self.recording_source == '手动录制按钮',
                    'recording_path':self.recording_path, 'recording_duration':self.recording_duration,
                    'configured_duration':self.configured_duration,
                    'configured_video_dir':self.configured_video_dir, 'manual':manual,
                    'selection':copy.deepcopy(self.selection),
                    'error':self.error,'processing_error':self.processing_error,'plc_error':self.plc_error,'result':None if stale else copy.deepcopy(self.result),
                    'image':self.image if annotated else None if preview_stale else self.preview,
                    'result_image':None if stale else self.image,
                    'processing_fps':self.processing_fps if not stale else 0,
                    'preview_stale':False if annotated else preview_stale,
                    'stale':stale,'age_seconds':age,
                    'ng_event':self.ng_event,'generation':self.generation}


runtime = LiveFoamRuntime()
atexit.register(runtime.stop)


def start_automatic():
    """Serving entry points only; external deployments do not start AGV hardware."""
    import logging
    from django.conf import settings
    if getattr(settings, 'FOAM_STREAM_AUTO_START', False):
        runtime.automatic_requested = True
        try:
            runtime.start()
        except Exception as exc:
            runtime._audit('lifecycle', 'failed', str(exc), '尝试自动启动 2D 触发检测', '启动失败，其他服务继续运行', 'ERROR')
            with runtime.lock:
                runtime.error = f'2D 泡棉触发检测启动失败：{exc}'
            logging.getLogger(__name__).exception('2D 泡棉触发检测启动失败，其他服务继续运行')


def retry_automatic_after_recipe_change(*, ownership_held=False, source='default'):
    """Retry or refresh automatic trigger detection after recipe/slot changes.

    A database write from a command or an external-computer UI must never
    implicitly claim camera ownership. Keep manual-debug ownership unchanged.
    """
    from django.conf import settings
    from apps.devices.plc_position_debug import ownership, active, DebugBusy
    if not getattr(settings, 'FOAM_STREAM_AUTO_START', False) or not runtime.automatic_requested:
        return
    prefix = '工作料框已切换；2D 触发检测启动失败：' if source == 'slot' else '默认配方已保存；2D 触发检测启动失败：'
    try:
        if ownership_held:
            runtime.start()
        else:
            with ownership(wait_timeout=0.5) as (state, save):
                if active(state):
                    return
                runtime.start()
    except DebugBusy as exc:
        with runtime.lock:
            running = bool(runtime.threads) and not runtime.halt.is_set() and all(t.is_alive() for t in runtime.threads)
            if running:
                # Runtime is already active; never clobber live status with a transient lock error.
                runtime._selection_checked_at = 0.0
                return
            runtime.error = f'{prefix}{exc}'
    except Exception as exc:
        with runtime.lock:
            runtime.error = f'{prefix}{exc}'
