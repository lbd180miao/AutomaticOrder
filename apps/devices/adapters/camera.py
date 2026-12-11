import atexit
import importlib
import json
import logging
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from django.conf import settings

from .base import BaseDeviceAdapter


logger = logging.getLogger(__name__)

# ── 海康 MVS 相机占用 / 访问失败 相关错误特征 ─────────────────────────────
# 0x80000203 = MV_E_RESOURCE_BUSY  (-2147483133)
# 0x80000206 = MV_E_ACCESS_DENIED  (-2147483130)
# -2147483115 = 老版本 SDK 设备占用
_CAMERA_BUSY_PATTERNS = (
    '0x80000203',       # MV_E_RESOURCE_BUSY (新版 SDK)
    '0x80000206',       # MV_E_ACCESS_DENIED
    '-2147483133',      # 0x80000203 有符号十进制
    '-2147483130',      # 0x80000206 有符号十进制
    '-2147483115',      # 老版本占用错误
    '打开设备失败',
    '设备被占用',
    'resource busy',
    'access denied',
    'open camera failed',
    'MV_E_RESOURCE_BUSY',
    'MV_E_ACCESS_DENIED',
)


def _is_camera_busy_error(error_msg: str) -> bool:
    """判断错误是否为相机资源占用/访问拒绝类错误。"""
    msg_lower = error_msg.lower()
    return any(
        pattern.lower() in msg_lower
        for pattern in _CAMERA_BUSY_PATTERNS
    )


class CameraAdapter(BaseDeviceAdapter):
    """Camera adapter backed by the Hikrobot ``chg_hik`` Python binding."""

    _dll_directory_handles = []
    _dll_directories_added = set()
    # 预览和正式检测可能由 Django 的不同请求线程同时触发。海康相机采用独占
    # 打开方式，进程内串行化比让 SDK busy 后进行 1s/2s 退避重试更快且稳定。
    _capture_lock = threading.RLock()
    _worker = None
    _worker_key = None
    _stream_active = False

    @classmethod
    def close_worker(cls):
        with cls._capture_lock:
            worker, cls._worker = cls._worker, None
            cls._worker_key = None
        if worker is not None:
            try:
                if worker.stdin:
                    worker.stdin.close()
            except OSError:
                pass
            try:
                worker.wait(timeout=2)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait(timeout=5)

    @classmethod
    def is_worker_warm(cls):
        with cls._capture_lock:
            return cls._worker is not None and cls._worker.poll() is None

    @staticmethod
    def _worker_payload_key(payload):
        key_payload = {k: v for k, v in payload.items() if k != 'result_path'}
        feature = Path(payload['feature_file'])
        key_payload['feature_mtime'] = feature.stat().st_mtime_ns if feature.is_file() else None
        return json.dumps(key_payload, sort_keys=True)

    def _persistent_capture(self, command, payload, result_path, *, request_extra=None, timeout=30, halt_event=None):
        cls = type(self)
        key = cls._worker_payload_key(payload)
        action = (request_extra or {}).get('action')
        request = {'result_path': str(result_path)}
        if request_extra:
            request.update(request_extra)
        for attempt in range(2):
            if cls._worker is None or cls._worker.poll() is not None or cls._worker_key != key:
                cls.close_worker()
                startup = dict(payload, persistent_worker=True)
                import param_storage
                env_file = param_storage.resolve_hik_env_file(
                    getattr(settings, 'DATA_DIR', settings.BASE_DIR),
                    settings.BASE_DIR,
                )
                worker_cwd = str(env_file.parent) if getattr(sys, 'frozen', False) and env_file.is_file() else str(settings.BASE_DIR)
                cls._worker = subprocess.Popen(
                    command + [json.dumps(startup)], cwd=worker_cwd,
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    text=True, encoding='utf-8',
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                )
                cls._worker_key = key
            worker = cls._worker
            try:
                worker.stdin.write(json.dumps(request) + '\n')
                worker.stdin.flush()
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    if halt_event is not None and halt_event.is_set():
                        cls.close_worker()
                        raise RuntimeError('相机请求已取消')
                    if result_path.is_file():
                        result = json.loads(result_path.read_text(encoding='utf-8'))
                        if not result.get('success'):
                            cls.close_worker()
                            raise RuntimeError(result.get('error', '相机取图失败'))
                        if action in ('warmup', 'stop_grabbing'):
                            return result
                        value = result['image_path']
                        if isinstance(value, dict) and value.get('shared_memory'):
                            from multiprocessing.shared_memory import SharedMemory
                            memory = SharedMemory(name=value.pop('shared_memory'))
                            try:
                                value['data'] = bytes(memory.buf[:value['size']])
                            finally:
                                memory.close()
                            return value
                        return value
                    if worker.poll() is not None:
                        break
                    time.sleep(0.01)
                else:
                    cls.close_worker()
                    raise RuntimeError(f'相机捕获超时({timeout}秒)，采集进程已重置')
            except (BrokenPipeError, OSError, ValueError):
                pass
            cls.close_worker()
        raise RuntimeError('相机采集进程异常退出，请检查 MVS SDK 和相机连接')

    def _prepare_runtime(self, sdk_lib_dir):
        """Expose the MVS runtime DLL directory to Python and Windows loader."""
        if not sdk_lib_dir:
            return

        import os

        # 保持原始路径格式用于环境变量，但规范化用于 add_dll_directory
        sdk_lib_dir_str = str(sdk_lib_dir)
        
        os.environ['HCMVS_LIB'] = sdk_lib_dir_str
        path_parts = os.environ.get('PATH', '').split(os.pathsep)
        if sdk_lib_dir_str not in path_parts:
            os.environ['PATH'] = os.pathsep.join([sdk_lib_dir_str, *path_parts])

        if hasattr(os, 'add_dll_directory'):
            norm_dir = os.path.normcase(os.path.abspath(sdk_lib_dir_str))
            if norm_dir not in self._dll_directories_added:
                try:
                    # add_dll_directory 需要绝对路径，接受正斜杠或反斜杠
                    handle = os.add_dll_directory(sdk_lib_dir_str)
                    self._dll_directory_handles.append(handle)
                    self._dll_directories_added.add(norm_dir)
                except (OSError, FileNotFoundError) as exc:
                    raise RuntimeError(
                        f'SDK目录无效: {sdk_lib_dir_str}\n'
                        f'错误: {exc}\n'
                        '请检查 SDK_LIB_DIR 配置是否正确'
                    ) from exc

    def _project_venv_site_packages(self):
        python_version = f'python{sys.version_info.major}.{sys.version_info.minor}'
        venv_dir = Path(settings.BASE_DIR) / '.venv'
        return [
            venv_dir / 'Lib' / 'site-packages',
            venv_dir / 'lib' / python_version / 'site-packages',
        ]

    def _import_chg_hik(self):
        try:
            return importlib.import_module('chg_hik')
        except ImportError as first_exc:
            for site_packages in self._project_venv_site_packages():
                if not site_packages.exists():
                    continue
                site_packages_path = str(site_packages)
                if site_packages_path not in sys.path:
                    sys.path.insert(0, site_packages_path)
                try:
                    return importlib.import_module('chg_hik')
                except ImportError:
                    continue

            raise RuntimeError(
                'Unable to import chg_hik. The active Python cannot see the Hik_camera '
                'binding; install it into the Python running Django or into the project '
                '.venv with `maturin develop --release`, and confirm the MVS SDK Env.json path.'
            ) from first_exc

    def _capture_with_worker(
        self,
        output_dir,
        camera_ip,
        pc_ip,
        camera_serial,
        feature_file,
        image_format,
        quality,
        sdk_lib_dir,
        camera_code,
        task_type,
    ):
        result_path = output_dir / f'.hik_capture_{uuid.uuid4().hex}.json'

        def read_worker_result():
            if not result_path.exists():
                return None
            raw_result = result_path.read_text(encoding='utf-8').strip()
            if not raw_result:
                raise RuntimeError(
                    f'Hik camera capture failed for {camera_code} ({task_type}): '
                    'invalid worker result: empty result file'
                )
            try:
                return json.loads(raw_result)
            except json.JSONDecodeError as exc:
                raise RuntimeError(
                    f'Hik camera capture failed for {camera_code} ({task_type}): '
                    f'invalid worker result: {exc}'
                ) from exc

        payload = {
            'base_dir': str(settings.BASE_DIR),
            'output_dir': output_dir.as_posix(),
            'camera_ip': camera_ip,
            'pc_ip': pc_ip,
            'camera_serial': camera_serial,
            'feature_file': feature_file.as_posix() if feature_file else '',
            'format': image_format,
            'quality': quality,
            'sdk_lib_dir': str(sdk_lib_dir) if sdk_lib_dir else '',
            'result_path': result_path.as_posix(),
        }
        command = ([sys.executable, '--hik-capture']
                   if getattr(sys, 'frozen', False)
                   else [sys.executable, '-m', 'apps.devices.adapters.hik_capture_worker'])
        if feature_file and getattr(settings, 'AUTOMATIC_ORDER', {}).get('HIK_CAMERA', {}).get('PERSISTENT_WORKER', False):
            try:
                return self._persistent_capture(command, payload, result_path)
            finally:
                result_path.unlink(missing_ok=True)
        command.append(json.dumps(payload))
        import param_storage
        env_file = param_storage.resolve_hik_env_file(
            getattr(settings, 'DATA_DIR', settings.BASE_DIR),
            settings.BASE_DIR,
        )
        worker_cwd = str(env_file.parent) if getattr(sys, 'frozen', False) and env_file.is_file() else str(settings.BASE_DIR)
        try:
            completed = subprocess.run(
                command,
                cwd=worker_cwd,
                capture_output=True,
                text=True,
                encoding='utf-8',
                errors='replace',
                timeout=30,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f'Hik camera capture timeout for {camera_code} ({task_type}): '
                '相机捕获超时(30秒)，请检查相机连接和网络配置'
            ) from exc

        try:
            result = read_worker_result()
            if result and result.get('success'):
                return result['image_path']

            if completed.returncode != 0:
                message = (result or {}).get('error')
                if not message:
                    message = (completed.stderr or '').strip() or (completed.stdout or '').strip()
                raise RuntimeError(
                    f'Hik camera capture failed for {camera_code} ({task_type}): {message}'
                )

            if not result:
                message = (completed.stderr or '').strip() or (completed.stdout or '').strip()
                raise RuntimeError(
                    f'Hik camera capture failed for {camera_code} ({task_type}): '
                    f'worker did not return a capture result. {message}'
                )

            if not result.get('success'):
                raise RuntimeError(
                    f'Hik camera capture failed for {camera_code} ({task_type}): '
                    f"{result.get('error', 'unknown error')}"
                )
            raise RuntimeError(
                f'Hik camera capture failed for {camera_code} ({task_type}): '
                'worker returned an invalid success payload'
            )
        finally:
            result_path.unlink(missing_ok=True)

    def _capture_direct(
        self,
        output_dir,
        camera_ip,
        pc_ip,
        image_format,
        quality,
        camera_code,
        task_type,
    ):
        chg_hik = self._import_chg_hik()
        camera = None
        camera_opened = False

        try:
            # 使用 POSIX 路径格式传递给 Camera（与原有行为一致）
            camera = chg_hik.Camera(
                output_dir=output_dir.as_posix(),
                format=image_format,
                quality=quality,
            )
            if camera_ip and pc_ip:
                camera.open(camera_ip=camera_ip, pc_ip=pc_ip)
            else:
                camera.open()
            camera_opened = True
            
            image_path = camera.capture()
            if not image_path:
                raise RuntimeError('相机返回空图像路径')
            
            # 验证文件存在性（仅在文件路径看起来是真实路径时）
            # 如果是测试环境的 mock，可能返回路径但不创建文件
            image_file = Path(image_path)
            if image_file.exists():
                if image_file.stat().st_size == 0:
                    raise RuntimeError(f'相机图像文件为空: {image_path}')
            # 如果文件不存在，假定是测试环境或相机会延迟写入
                
            return image_path
            
        except Exception as exc:
            raise RuntimeError(
                f'Hik camera capture failed for {camera_code} ({task_type}): {exc}'
            ) from exc
        finally:
            # 无论成功或失败，都必须关闭相机以释放资源
            if camera and camera_opened:
                try:
                    close_method = getattr(camera, 'close_camera', None) or getattr(camera, '__exit__', None)
                    if close_method:
                        if hasattr(camera, '__exit__'):
                            close_method(None, None, None)
                        else:
                            close_method()
                except Exception as close_exc:
                    # 关闭失败记录警告但不影响结果返回
                    import sys
                    sys.stderr.write(f'Warning: Failed to close camera: {close_exc}\n')

    def _build_stream_payload(self, *, continuous=True):
        config = getattr(settings, 'AUTOMATIC_ORDER', {}).get('HIK_CAMERA', {})
        output = Path(settings.MEDIA_ROOT) / 'hik_captures'
        output.mkdir(parents=True, exist_ok=True)
        feature = config.get('FEATURE_FILE') or ''
        if feature and not Path(feature).is_absolute():
            candidate = Path(getattr(settings, 'DATA_DIR', settings.BASE_DIR)) / feature
            feature = str(candidate if candidate.is_file() else (Path(settings.BASE_DIR) / feature))
        payload = dict(base_dir=str(settings.BASE_DIR), output_dir=str(output),
                       camera_ip=config.get('CAMERA_IP'), pc_ip=config.get('PC_IP'),
                       camera_serial=config.get('SERIAL_NUMBER'), feature_file=str(feature),
                       format=config.get('FORMAT', 'PNG'), quality=config.get('QUALITY', 5),
                       sdk_lib_dir=str(config.get('SDK_LIB_DIR') or ''), raw_frame=True,
                       continuous=continuous)
        command = ([sys.executable, '--hik-capture'] if getattr(sys, 'frozen', False)
                   else [sys.executable, '-m', 'apps.devices.adapters.hik_capture_worker'])
        return command, payload, output

    def warm_worker(self, camera_code, task_type, *, continuous=True, halt_event=None):
        """Open the persistent worker and device in hot standby without GigE streaming."""
        cls = type(self)
        command, payload, output = self._build_stream_payload(continuous=continuous)
        key = cls._worker_payload_key(payload)
        with cls._capture_lock:
            if cls._worker is not None and cls._worker.poll() is None and cls._worker_key == key:
                return {'success': True, 'warmed': True, 'already_warm': True}
            result_path = output / ('.warm_' + uuid.uuid4().hex + '.json')
            try:
                return self._persistent_capture(
                    command, payload, result_path,
                    request_extra={'action': 'warmup'}, timeout=15, halt_event=halt_event,
                )
            finally:
                result_path.unlink(missing_ok=True)

    def stop_grabbing(self):
        """Stop active GigE streaming while keeping the camera worker hot in standby."""
        cls = type(self)
        with cls._capture_lock:
            worker = cls._worker
            if worker is None or worker.poll() is not None:
                return False
            output = Path(settings.MEDIA_ROOT) / 'hik_captures'
            output.mkdir(parents=True, exist_ok=True)
            result_path = output / ('.stop_' + uuid.uuid4().hex + '.json')
            try:
                worker.stdin.write(json.dumps({
                    'action': 'stop_grabbing',
                    'result_path': str(result_path),
                }) + '\n')
                worker.stdin.flush()
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if result_path.is_file():
                        result = json.loads(result_path.read_text(encoding='utf-8'))
                        if result.get('success'):
                            return True
                        break
                    if worker.poll() is not None:
                        break
                    time.sleep(0.01)
            except (BrokenPipeError, OSError, ValueError):
                pass
            finally:
                result_path.unlink(missing_ok=True)
            cls.close_worker()
            return False

    def acquire_frame(self, camera_code, task_type, *, continuous=False, clear_buffer=False):
        command, payload, output = self._build_stream_payload(continuous=continuous)
        result_path = output / ('.raw_' + uuid.uuid4().hex + '.json')
        with type(self)._capture_lock:
            try:
                if type(self)._stream_active and not continuous:
                    raise RuntimeError('2D 相机连续检测运行中，请在视频工作台查看画面或先停止连续检测')
                if clear_buffer:
                    return self._persistent_capture(
                        command, payload, result_path,
                        request_extra={'clear_buffer': True},
                    )
                return self._persistent_capture(command, payload, result_path)
            finally:
                result_path.unlink(missing_ok=True)

    @staticmethod
    def decode_frame(frame):
        import cv2
        import numpy as np
        width, height = frame['width'], frame['height']
        pixel = frame['pixel_type']
        data = np.frombuffer(frame['data'], dtype=np.uint8)
        bayer = {0x01080008: cv2.COLOR_BayerGR2BGR, 0x01080009: cv2.COLOR_BayerRG2BGR,
                 0x0108000A: cv2.COLOR_BayerGB2BGR, 0x0108000B: cv2.COLOR_BayerBG2BGR}
        if pixel == 0x01080001 or pixel in bayer:
            image = data.reshape(height, width)
            if pixel in bayer:
                image = cv2.cvtColor(image, bayer[pixel])
        elif pixel in (0x02180014, 0x02180015):
            image = data.reshape(height, width, 3)
            if pixel == 0x02180014:
                image = cv2.cvtColor(image, cv2.COLOR_RGB2BGR)
        else:
            raise RuntimeError(f'异步采集暂不支持像素格式 {pixel:#x}，请配置 Mono8/Bayer8/RGB8/BGR8')
        return image

    def persist_frame(self, frame):
        import cv2
        image = self.decode_frame(frame)
        target = Path(settings.MEDIA_ROOT) / 'hik_captures' / (uuid.uuid4().hex + '.png')
        if not cv2.imwrite(str(target), image):
            raise RuntimeError('2D 图像保存失败')
        return str(target)

    def capture(self, camera_code, task_type):
        """串行执行相机采集，并记录排队与实际采集耗时。"""
        queued_at = time.perf_counter()
        with type(self)._capture_lock:
            if type(self)._stream_active:
                raise RuntimeError('2D 相机连续检测运行中，请先停止连续检测再进行单图拍照')
            lock_acquired_at = time.perf_counter()
            result = self._capture_locked(camera_code, task_type)
        finished_at = time.perf_counter()
        queue_ms = round((lock_acquired_at - queued_at) * 1000, 1)
        capture_ms = round((finished_at - lock_acquired_at) * 1000, 1)
        logger.info(
            'Hik camera timing code=%s task=%s queue_ms=%.1f capture_ms=%.1f',
            camera_code,
            task_type,
            queue_ms,
            capture_ms,
        )
        return result

    def _capture_locked(self, camera_code, task_type):
        """Trigger capture and return image path plus metadata."""
        hik_settings = getattr(settings, 'AUTOMATIC_ORDER', {}).get('HIK_CAMERA', {})
        output_dir = Path(hik_settings.get('OUTPUT_DIR', settings.MEDIA_ROOT / 'hik_captures')).resolve()
        camera_ip = hik_settings.get('CAMERA_IP') or None
        pc_ip = hik_settings.get('PC_IP') or None
        camera_serial = hik_settings.get('SERIAL_NUMBER') or None
        feature_file_value = hik_settings.get('FEATURE_FILE') or None
        feature_file = None
        if feature_file_value:
            feature_file = Path(feature_file_value)
            if not feature_file.is_absolute():
                candidate = Path(getattr(settings, 'DATA_DIR', settings.BASE_DIR)) / feature_file
                feature_file = candidate if candidate.is_file() else (Path(settings.BASE_DIR) / feature_file)
            feature_file = feature_file.resolve()
            if feature_file.suffix.lower() != '.mfs':
                raise RuntimeError(f'HIK_CAMERA FEATURE_FILE must be an .mfs file: {feature_file}')
            if not feature_file.is_file():
                raise RuntimeError(f'HIK_CAMERA FEATURE_FILE does not exist: {feature_file}')
        image_format = hik_settings.get('FORMAT', 'PNG')
        quality = hik_settings.get('QUALITY', 5)
        sdk_lib_dir = hik_settings.get('SDK_LIB_DIR')
        run_in_subprocess = hik_settings.get('RUN_IN_SUBPROCESS', True)
        max_retries = hik_settings.get('MAX_RETRIES', 2)  # 添加重试次数配置
        retry_delay = hik_settings.get('RETRY_DELAY', 1)  # 重试延迟（秒）

        if not run_in_subprocess and bool(camera_ip) != bool(pc_ip):
            raise RuntimeError('HIK_CAMERA CAMERA_IP and PC_IP must be configured together.')

        self._prepare_runtime(sdk_lib_dir)
        
        # 确保输出目录存在且具有写入权限
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
            # 测试写入权限
            test_file = output_dir / '.write_test'
            test_file.touch()
            test_file.unlink()
        except PermissionError as exc:
            raise RuntimeError(
                f'Hik camera output directory permission denied for {camera_code} ({task_type}): '
                f'{output_dir} - 请检查目录权限'
            ) from exc
        except OSError as exc:
            raise RuntimeError(
                f'Hik camera output directory OS error for {camera_code} ({task_type}): '
                f'{output_dir} - {exc}'
            ) from exc
        except Exception as exc:
            raise RuntimeError(
                f'Hik camera output directory error for {camera_code} ({task_type}): '
                f'无法创建或写入目录 {output_dir}, 错误: {exc}'
            ) from exc

        # 重试机制（指数退避）
        import time as _time
        last_error = None
        for attempt in range(max_retries):
            try:
                # .mfs loading is implemented with Hikrobot's official MVS
                # wrapper in the isolated worker, so it must use that path.
                if run_in_subprocess or feature_file:
                    image_path = self._capture_with_worker(
                        output_dir,
                        camera_ip,
                        pc_ip,
                        camera_serial,
                        feature_file,
                        image_format,
                        quality,
                        sdk_lib_dir,
                        camera_code,
                        task_type,
                    )
                else:
                    image_path = self._capture_direct(
                        output_dir,
                        camera_ip,
                        pc_ip,
                        image_format,
                        quality,
                        camera_code,
                        task_type,
                    )

                # Only prune the dedicated temporary acquisition directory.
                cache_roots = {(Path(settings.BASE_DIR) / '2d_SDK' / 'pic' / '.camera_cache').resolve()}
                runtime_dir = getattr(settings, 'RUNTIME_DATA_DIR', None)
                if runtime_dir is not None:
                    cache_roots.add((Path(runtime_dir) / 'hik_cache').resolve())
                if output_dir in cache_roots:
                    from apps.vision.foam_archive import prune
                    prune(output_dir, keep=3)

                return {
                    'success': True,
                    'image_path': image_path,
                    'camera_code': camera_code,
                    'task_type': task_type,
                }
            except RuntimeError as exc:
                last_error = exc
                error_msg = str(exc)

                if _is_camera_busy_error(error_msg):
                    if attempt < max_retries - 1:
                        # 指数退避：1s, 2s, 4s ...
                        wait = retry_delay * (2 ** attempt)
                        sys.stderr.write(
                            f'Warning: Camera busy [{camera_code}] '
                            f'(attempt {attempt + 1}/{max_retries}), '
                            f'retrying in {wait}s... error={error_msg}\n'
                        )
                        _time.sleep(wait)
                        continue
                    else:
                        # 所有重试耗尽，给出清晰的中文提示
                        raise RuntimeError(
                            f'相机被占用，无法访问 ({camera_code})\n\n'
                            '可能原因：\n'
                            '• MVS 客户端软件正在使用相机\n'
                            '• 其他程序正在访问相机\n'
                            '• 上次使用未正常释放\n\n'
                            '解决方法：\n'
                            '1. 关闭 MVS 软件后重试\n'
                            '2. 刷新页面重试\n'
                            '3. 重启开发服务器\n\n'
                            f'原始错误: {error_msg}'
                        ) from exc
                else:
                    # 非占用类错误，直接抛出不重试
                    raise

        # 所有重试都失败
        if last_error:
            raise last_error

        raise RuntimeError(f'Hik camera capture failed for {camera_code} ({task_type}): Unknown error')


atexit.register(CameraAdapter.close_worker)
