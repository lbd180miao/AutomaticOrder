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
        self.trigger_phase = 'waiting'
        self.trigger_value = None
        self.recording_path = ''
        self.cleanup_at = 0
        self._manual_mode = False
        from apps.devices.repeated_events import RepeatedEvents
        self.audit_summary = RepeatedEvents()

    def _audit(self, key, state, cause, action, result, level='INFO'):
        self.audit_states[key] = state
        self.audit_summary.observe('foam.' + key, (self.generation, state), '2d', cause, action, result, level=level,
              session=self.session_id, generation=self.generation)

    def set_manual(self, enabled, recipe_id=None):
        from apps.devices.plc_position_debug import ownership, active
        # The same cross-process lock guards a complete automatic dispatch.
        # Never acknowledge a pause while that dispatch is still executing.
        with ownership() as (state, save):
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
                    self.result = self.image = None
                    self.result_at = 0
                from django.conf import settings
                if getattr(settings, 'FOAM_STREAM_AUTO_START', False):
                    try:
                        self.start()
                    except Exception as exc:
                        with self.lock:
                            self.error = f'已退出手动调试；自动检测启动失败：{exc}'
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
                        '进入手动观察' if enabled else '恢复自动观察', '自动模式等待 68.4 上升沿录制 5 秒；手动模式连续观察且暂停回写')

    def select_debug_recipe(self, recipe_id):
        from apps.devices.plc_position_debug import ownership
        with ownership() as (state, save):
            if not state.get('foam_manual'):
                raise ValueError('请先进入手动连续调试，再切换相机调试配方')
            debug_selection(recipe_id)
            state['foam_debug_recipe_id'] = recipe_id
            save()
            self.reset()

    @staticmethod
    def active_selection():
        from apps.devices.plc_position_debug import ownership
        with ownership() as (state, save):
            recipe_id = state.get('foam_debug_recipe_id') if state.get('foam_manual') else None
        return debug_selection(recipe_id) if recipe_id else current_selection()

    @staticmethod
    def manual_status():
        from apps.devices.plc_position_debug import ownership
        with ownership() as (state, save):
            return bool(state.get('foam_manual'))

    def start(self, *, selection=None):
        with self.lock:
            if any(t.is_alive() for t in self.threads):
                if self.halt.is_set():
                    raise RuntimeError('相机正在停止，请稍后重试')
                return
            processing_error = ''
            try:
                selection = selection or current_selection()
                detector = FoamStreamInspector(profile_path(), foam_color=selection['foam_color'])
            except Exception as exc:
                # Preview must remain available while recipe/algorithm setup retries.
                selection, detector = None, None
                processing_error = f'检测初始化失败，正在重试：{exc}'
            from apps.devices.adapters.camera import CameraAdapter
            with CameraAdapter._capture_lock:
                if CameraAdapter._stream_active:
                    raise RuntimeError('2D 相机已有连续采集任务')
                CameraAdapter._stream_active = True
            self.detector = detector
            self.selection = selection
            self.halt.clear()
            self.trigger_pending.clear()
            self.trigger_phase = 'waiting'
            self.trigger_value = None
            self.changed.clear()
            self.latest = self.result = self.image = None
            self.preview = None
            self.preview_at = 0
            self.processing_fps = 0
            self.result_at = 0
            self.error = ''
            self.processing_error = processing_error
            self.started_at = time.monotonic()
            self.generation += 1
            self.threads = [threading.Thread(target=self._capture,name='foam-live-capture',daemon=True),
                            threading.Thread(target=self._process,name='foam-live-detect',daemon=True),
                            threading.Thread(target=self._write_plc,name='foam-live-plc',daemon=True)]
            for thread in self.threads:
                thread.start()
            self._audit('lifecycle', 'running', '收到连续检测启动请求', '启动采集和检测线程',
                        f'已启动；使用模板 {profile_path()}；自动模式由结果线程回写 DB2.DBX96.1')

    def stop(self):
        was_running = any(t.is_alive() for t in self.threads)
        self.halt.set()
        self.changed.set()
        for thread in self.threads:
            thread.join(timeout=1)
        if was_running:
            self._audit('lifecycle', 'stopping' if any(t.is_alive() for t in self.threads) else 'stopped',
                        '收到停止请求或程序退出', '停止连续检测',
                        '仍有线程退出中' if any(t.is_alive() for t in self.threads) else '采集和检测线程已停止')

    def reset(self):
        with self.lock:
            if any(t.is_alive() for t in self.threads):
                self.generation += 1
                self.trigger_pending.clear()
                self.trigger_phase = 'waiting'
                self.result = self.image = None
                self.result_at = 0
                self.audit_states.pop('decision', None)
                self._audit('reset', self.generation, '检测模式或模板重置', '清除上一轮判定', '等待新帧重新判断；自动模式由结果线程同步 PLC')

    def _capture(self):
        from apps.devices.adapters.camera import CameraAdapter
        adapter = CameraAdapter()
        index = 0
        try:
            while not self.halt.is_set():
                from apps.devices.plc_position_debug import DebugBusy
                try:
                    manual = self.manual_status()
                    self._manual_mode = manual
                except DebugBusy:
                    self.halt.wait(.02)
                    continue
                from .foam_trigger_video import cleanup_recordings, record_and_analyze
                if time.monotonic() >= self.cleanup_at:
                    try:
                        cleanup_recordings()
                        self.cleanup_at = time.monotonic() + 3600
                    except Exception as exc:
                        self._audit('cleanup', 'failed', str(exc), '清理两天前的触发录像', '稍后重试', 'ERROR')
                        self.cleanup_at = time.monotonic() + 60
                if not manual:
                    if not self.trigger_pending.wait(.1):
                        if CameraAdapter._worker is not None:
                            CameraAdapter.close_worker()
                        continue
                    with self.lock:
                        self.trigger_pending.clear()
                        generation = self.generation
                    try:
                        record_and_analyze(self, adapter, generation)
                    except Exception as exc:
                        with self.lock:
                            if generation == self.generation:
                                self.error = f'2D 触发检测失败：{exc}'
                                self.result = self.image = None
                                self.result_at = 0
                                self.trigger_phase = 'failed'
                        self._audit('trigger', 'failed', str(exc), '结束本次检测', '等待下一次 68.4 上升沿', 'ERROR')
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
            with CameraAdapter._capture_lock:
                CameraAdapter.close_worker()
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
                        detector = FoamStreamInspector(profile_path(), foam_color=selection['foam_color'])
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
                if result['state'] == 'FALLEN':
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
                                '依据：' + json.dumps({'sides': evidence, 'registration': result.get('registration')}, ensure_ascii=False) + '；自动模式由结果线程回写 DB2.DBX96.1',
                                'ERROR' if result['state'] == 'FALLEN' else 'WARN' if result['state'] == 'UNKNOWN' else 'INFO')
                    if result['state'] == 'FALLEN' and previous.get('state') != 'FALLEN':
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

    def _sync_plc(self, adapter, *, stopping=False):
        from apps.devices.plc_position_debug import ownership, active
        # Match the mode switch's lock order; no automatic writes during debug.
        with ownership() as (state, save):
            if active(state):
                return
            # Invalidate old OK even when a different server process changes the DB
            # while this process is still computing a frame with the old recipe.
            try:
                selection = current_selection()
            except Exception:
                selection = None
            with self.lock:
                if self.trigger_phase == 'complete' and selection != self.selection:
                    self.result_at = 0
                fresh = (not stopping and not self.halt.is_set()
                         and selection is not None and selection == self.selection
                         and not self.error and not self.processing_error
                         and self.result_at and self.trigger_phase == 'complete')
                passed = bool(fresh and (self.result or {}).get('state') == 'NORMAL')
            # Network timeouts must not hold the camera/preview lock.
            adapter.write_point('foam_ok', passed)
            with self.lock:
                self.plc_error = ''
            self._audit('plc', passed, '触发录像检测结果更新',
                        f'写入 DB2.DBX96.1={int(passed)}', 'PLC 写入成功')

    def _write_plc(self):
        from apps.devices.services import get_plc_adapter
        from apps.devices.plc_position_debug import DebugBusy
        from django.db import close_old_connections
        adapter = None
        try:
            while not self.halt.is_set():
                delay = .02
                try:
                    if adapter is None:
                        close_old_connections()
                        adapter = get_plc_adapter()
                    self.observe_trigger(bool(adapter.read_point('foam_trigger')))
                    self._sync_plc(adapter)
                except DebugBusy:
                    pass
                except Exception as exc:
                    with self.lock:
                        self.plc_error = f'泡棉结果写入 PLC 失败，正在重试：{exc}'
                    self._audit('plc', 'failed', str(exc), '重试写入 DB2.DBX96.1',
                                '连续检测继续运行', 'ERROR')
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

    def observe_trigger(self, value):
        manual = self.manual_status()
        with self.lock:
            rising = value and self.trigger_value is False
            self.trigger_value = value
            if not rising or manual:
                return False
            if self.trigger_phase in ('recording', 'analyzing'):
                self._audit('trigger-busy', self.generation, '68.4 再次上升', '拒绝重叠录像', '当前检测未完成，请完成后重新触发', 'WARN')
                return False
            self.generation += 1
            self.result = self.image = self.latest = None
            self.result_at = 0
            self.error = self.processing_error = ''
            self.recording_path = ''
            self.trigger_phase = 'recording'
            self.trigger_pending.set()
            self._audit('trigger', self.generation, 'DB2.DBX68.4 0→1', '录制 5 秒并分析录像', '清除上一轮结果，开始本次检测')
            return True

    def status(self):
        manual = self._manual_mode
        with self.lock:
            age = time.monotonic()-self.result_at if self.result_at else None
            running = bool(self.threads) and not self.halt.is_set() and all(t.is_alive() for t in self.threads)
            stale = not running or bool(self.error or self.processing_error) or age is None or (age > 2 if manual else self.trigger_phase != 'complete')
            preview_stale = not running or bool(self.error) or time.monotonic()-self.preview_at > 2
            return {'running':running,'stopping':self.halt.is_set() and any(t.is_alive() for t in self.threads),
                    'trigger_phase':self.trigger_phase, 'trigger_value':self.trigger_value,
                    'recording_path':self.recording_path, 'manual':manual,
                    'selection':copy.deepcopy(self.selection),
                    'error':self.error,'processing_error':self.processing_error,'plc_error':self.plc_error,'result':None if stale else copy.deepcopy(self.result),
                    'image':None if preview_stale else self.preview,
                    'result_image':None if stale else self.image,
                    'processing_fps':self.processing_fps if not stale else 0,
                    'preview_stale':preview_stale,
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
            runtime._audit('lifecycle', 'failed', str(exc), '尝试自动启动连续检测', '启动失败，其他服务继续运行', 'ERROR')
            with runtime.lock:
                runtime.error = f'连续泡棉检测启动失败：{exc}'
            logging.getLogger(__name__).exception('连续泡棉检测启动失败，其他服务继续运行')


def retry_automatic_after_recipe_change():
    """Retry only in the serving process that requested automatic operation.

    A database write from a command or an external-computer UI must never
    implicitly claim camera ownership. Keep manual-debug ownership unchanged.
    """
    from django.conf import settings
    from apps.devices.plc_position_debug import ownership, active
    if not getattr(settings, 'FOAM_STREAM_AUTO_START', False) or not runtime.automatic_requested:
        return
    try:
        with ownership() as (state, save):
            if active(state):
                return
            runtime.start()
    except Exception as exc:
        with runtime.lock:
            runtime.error = f'默认配方已保存；自动检测启动失败：{exc}'
