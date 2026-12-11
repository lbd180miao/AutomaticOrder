"""PyRVC 相机控制器（在独立相机服务进程内使用，Django 进程禁止导入本模块）。

封装 RVC X1/X2 相机的发现、连接、模式/曝光设置与采集，所有硬件操作由一把
进程内锁串行化（PyRVC 非线程安全，相机同一时刻只允许一个采集动作）。

实测 API（基于官方 SDK 示例 QuickCaptureX1/X2、CaptureOptionsX1/X2）：
    RVC.SystemInit() -> bool
    ret, devices = RVC.SystemListDevices(RVC.SystemListDeviceTypeEnum.All)
      # devices 是列表，len(devices) 即设备数量
    ret, info = device.GetDeviceInfo()
      # info.sn / info.name / info.support_x1 / info.support_x2 / info.support_extra
    device.IsFirmwareMatch() -> bool       # 固件版本检查，不匹配时拒绝连接
    cam = RVC.X1.Create(device, RVC.CameraID_Left)
    cam = RVC.X2.Create(device)            # X2 不传 CameraID
    cam.Open() -> bool
    cam.IsOpen() -> bool
    cam.Capture() -> bool                  # 推荐：直接使用相机内部参数（Method 3）
    cam.Capture(options) -> bool           # 可选：传入 X1/X2_CaptureOptions
    ret, options = cam.LoadCaptureOptionParameters()  # 读取相机当前参数
    cam.GetPointMap() -> PointMap
      pm_np = np.array(pm, copy=False).reshape(-1, 3)  # 展平为 N×3
    cam.GetImage(camera_id) -> Image       # X2 需传 camera_id
    cam.Close() / cam.Destroy() (静态方法 RVC.X1.Destroy / RVC.X2.Destroy)
    RVC.GetLastErrorMessage() -> str       # 获取最近一次错误信息
"""
from __future__ import annotations

import json
import logging
import sys
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np

logger = logging.getLogger("rvc_service")

try:
    import PyRVC as RVC
except ImportError as exc:  # pragma: no cover - 仅在未装 PyRVC 的开发机出现
    raise ImportError(
        "未安装 PyRVC，请在项目虚拟环境执行: pip install PyRVC requests"
    ) from exc


# ── 采集模式：业务别名 -> PyRVC 原生枚举 ──────────────────────────────────
# 现场常用名（HighPrecision / AntiMultiReflex ...）与 RVCManager 中文名都做了别名。
MODE_ALIASES: Dict[str, str] = {
    "FAST": "Fast",
    "快速": "Fast",
    "NORMAL": "Normal",
    "标准": "Normal",
    "HIGHPRECISION": "Normal",   # Robust 已废弃，映射 Normal
    "高精度": "Normal",
    "ROBUST": "Normal",         # Robust 已废弃
    "ULTRA": "Ultra",
    "超精细": "Ultra",
    "ANTIMULTIREFLEX": "AntiInterReflection",
    "ANTIINTERREFLECTION": "AntiInterReflection",
    "抗多次反射": "AntiInterReflection",
    "抗反光": "AntiInterReflection",
    "SWINGLINESCAN": "SwingLineScan",
    "摆动线扫": "SwingLineScan",
    "FIXEDLINESCAN": "FixedLineScan",
    "固定线扫": "FixedLineScan",
    "LINEARRAYSHIFT": "LineArrayShift",
}

# 原生模式名 -> 枚举属性
_MODE_ENUM_ATTR = {
    "Fast": "CaptureMode_Fast",
    "Normal": "CaptureMode_Normal",
    "Robust": "CaptureMode_Normal",  # Robust 已废弃 -> Normal
    "Ultra": "CaptureMode_Ultra",
    "AntiInterReflection": "CaptureMode_AntiInterReflection",
    "SwingLineScan": "CaptureMode_SwingLineScan",
    "FixedLineScan": "CaptureMode_FixedLineScan",
    "LineArrayShift": "CaptureMode_LineArrayShift",
}

# 线扫模式需要工件/相机运动，普通 Capture 不适用（X2 固定线扫走 StartFixedLineScan）
LINE_SCAN_MODES = {"SwingLineScan", "FixedLineScan", "LineArrayShift"}

_CAMERA_IDS = {
    0: "CameraID_Left",   # SDK示例用 CameraID_Left
    1: "CameraID_Right",
    "0": "CameraID_Left",
    "1": "CameraID_Right",
    "LEFT": "CameraID_Left",
    "RIGHT": "CameraID_Right",
    "EXTRA": "CameraID_Extra",
    "BOTH": "CameraID_Both",
}


class RvcControllerError(RuntimeError):
    """相机硬件/SDK 错误（连接失败、采集失败等），属于可重试/可回退类错误。"""


class RvcConfigError(ValueError):
    """相机参数配置错误（如不支持的模式名），调用方不得回退到模拟数据。"""


@dataclass
class CaptureState:
    """当前生效/待生效的采集参数（每次 Capture 时写入 options）。"""

    mode: str = "Normal"
    exposure_2d: int = 10             # RVC-M2600-V2 有效范围: 3-100
    exposure_3d: int = 50             # RVC-M2600-V2 有效范围: 3-100
    gain_2d: float = 1.0
    gain_3d: float = 1.0
    projector_brightness: int = 240  # 0-255
    save_2d: bool = True
    pointcloud_scale: float = 1000.0  # RVC SDK PointMap: m -> mm
    
    @classmethod
    def from_json_config(cls, json_path: Path, config=None) -> "CaptureState":
        """从 RVC JSON 配置文件加载参数（RVCManager 导出格式）。"""
        import json
        
        
        if config is None:
            with open(json_path, 'r', encoding='utf-8-sig') as f:
                config = json.load(f)
        
        mode_map = {int(getattr(RVC, attr)): name for name, attr in _MODE_ENUM_ATTR.items() if name != "Robust" and hasattr(RVC, attr)}
        mode_value = config.get("capture_mode", 2)
        if mode_value not in mode_map:
            raise RvcConfigError(f"不支持的 capture_mode: {mode_value}")
        return cls(
            mode=mode_map[mode_value],
            exposure_2d=int(config.get("exposure_time_2d", 10)),
            exposure_3d=int(config.get("exposure_time_3d", 50)),
            gain_2d=float(config.get("gain_2d", 1.0)),
            gain_3d=float(config.get("gain_3d", 1.0)),
            projector_brightness=int(config.get("projector_brightness", 240)),
            save_2d=bool(config.get("enable_2d_in_capture", True)),
        )


@dataclass
class _Device:
    device: Any
    info: Any
    ip: str
    family: str                      # 'X1' / 'X2'
    camera: Any = None               # 已 Create 的 X1/X2 对象
    opened: bool = False


class RvcCameraController:
    """单相机控制器：同一进程只维护一个相机实例。"""

    def __init__(self, config_path: Optional[Path] = None) -> None:
        self._lock = threading.RLock()
        self._capturing = threading.Event()
        self._status_snapshot: Optional[Dict[str, Any]] = None
        self._inited = False
        self._discovery_cache = None
        self._discovery_checked = 0.0
        self._dev: Optional[_Device] = None
        self._connection_target = None
        self._monitor_stop = threading.Event()
        self._monitor_thread = None
        
        root = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]
        if config_path is not None:
            self.config_path = Path(config_path)
        else:
            import param_storage
            fallback_root = root
            if getattr(sys, "frozen", False) and not (root / "3d_SDK" / "rvc.json").exists():
                fallback_root = Path(getattr(sys, "_MEIPASS", root))
            self.config_path = param_storage.resolve_rvc_config_path(base_dir=fallback_root)
        self.unsupported_config_fields = []
        self._reload_config()

        self.capture_count = 0
        self.last_error: str = ""

    def _reload_config(self):
        try:
            config = json.loads(self.config_path.read_text(encoding="utf-8-sig"))
            if not isinstance(config, dict):
                raise ValueError("配置必须是 JSON 对象")
            state = CaptureState.from_json_config(self.config_path, config)
        except (OSError, ValueError, TypeError) as exc:
            raise RvcConfigError(f"无法加载相机参数 {self.config_path}: {exc}") from exc
        self.json_config = config
        self.state = state

    def _save_config(self, updates):
        self._reload_config()
        data = dict(self.json_config, **updates)
        temp = self.config_path.with_suffix(".json.tmp")
        try:
            temp.write_text(json.dumps(data, ensure_ascii=False, indent=4) + "\n", encoding="utf-8")
            temp.replace(self.config_path)
        except OSError as exc:
            raise RvcConfigError(f"无法保存相机参数: {exc}") from exc
        self._reload_config()

    def _apply_json_options(self, options):
        unsupported = []
        for key, value in self.json_config.items():
            try:
                if key == "capture_mode":
                    continue
                if key.startswith("roi_") and key[4:] in {"x", "y", "width", "height"}:
                    setattr(options.roi, key[4:], int(value))
                    continue
                hdr = re.fullmatch(r"hdr_(exposuretime|gain_3d|projector_brightness|scan_times)_content_([123])", key)
                if hdr is None:
                    hdr = re.fullmatch(r"hdr_(gain_3d|projector_brightness|scan_times)_([123])", key)
                if hdr:
                    method = {"exposuretime": "SetHDRExposureTimeContent", "gain_3d": "SetHDRGainContent", "projector_brightness": "SetHDRProjectorBrightnessContent", "scan_times": "SetHDRScanTimesContent"}[hdr[1]]
                    if not getattr(options, method)(int(hdr[2])-1, value):
                        raise ValueError("SDK 拒绝 HDR 参数")
                    continue
                if hasattr(options, key) and not callable(getattr(options, key)):
                    current = getattr(options, key)
                    setattr(options, key, type(current)(value))
                else:
                    unsupported.append(key)
            except (TypeError, ValueError, AttributeError, RuntimeError) as exc:
                raise RvcConfigError(f"相机参数 {key}={value!r} 无法应用: {exc}") from exc
        self.unsupported_config_fields = unsupported
        if unsupported:
            logging.getLogger("rvc_service").warning("SDK CaptureOptions 未应用字段: %s", ", ".join(unsupported))

    # ── 系统生命周期 ────────────────────────────────────────────────────
    def system_init(self) -> None:
        with self._lock:
            if self._inited and RVC.SystemIsInited():
                return
            ok = bool(RVC.SystemInit())
            if not ok:
                raise RvcControllerError(
                    f"PyRVC SystemInit 失败: {RVC.GetLastErrorMessage()}"
                )
            self._inited = True
            self._discovery_cache = None

    def system_shutdown(self) -> None:
        self._monitor_stop.set()
        with self._lock:
            self._connection_target = None
            self._close_locked()
            if self._inited:
                try:
                    RVC.SystemShutdown()
                finally:
                    self._inited = False

    # ── 设备发现 ────────────────────────────────────────────────────────
    @staticmethod
    def _decode_ip_bytes(value: Any) -> str:
        """把 SDK 返回的 bytes/str 解析为 IPv4 字符串。"""
        if isinstance(value, bytes):
            for encoding in ("utf-8", "gbk", "ascii"):
                try:
                    value = value.decode(encoding).strip("\x00").strip()
                    break
                except UnicodeDecodeError:
                    continue
        if isinstance(value, str) and value.count(".") == 3:
            parts = value.split(".")
            if len(parts) == 4 and all(p.isdigit() for p in parts):
                return value
        return ""

    @classmethod
    def _device_ip(cls, device: Any, camera_id: Any = None) -> str:
        """读取相机网口 IP。

        PyRVC 1.15 的 GetNetworkConfig 是实例方法，需指定网口
        （NetworkDevice_LeftCamera / RightCamera / ExtraCamera），
        返回 (网络类型, IP, 子网掩码, 网关(bytes), 端口(int))。
        """
        # GigE discovery reports the reachable device address in info.port.
        # GetNetworkConfig may instead contain a saved/internal camera address.
        result = device.GetDeviceInfo()
        info = result[1] if isinstance(result, tuple) else result
        discovered_ip = cls._decode_ip_bytes(getattr(info, "port", ""))
        if discovered_ip:
            return discovered_ip
        targets = []
        if camera_id is not None:
            targets.append(camera_id)
        targets += [
            RVC.NetworkDevice_LeftCamera,
            RVC.NetworkDevice_RightCamera,
            RVC.NetworkDevice_ExtraCamera,
        ]
        for target in targets:
            try:
                result = device.GetNetworkConfig(target)
            except Exception:
                continue
            if not isinstance(result, tuple):
                continue
            if len(result) > 1:
                ip = cls._decode_ip_bytes(result[1])
                if ip:
                    return ip
        return ""

    @staticmethod
    def _info_dict(device: Any, ip: str) -> Dict[str, Any]:
        # SDK 示例：ret, info = device.GetDeviceInfo()
        result = device.GetDeviceInfo()
        info = result[1] if isinstance(result, tuple) else result
        return {
            "sn": getattr(info, "sn", ""),
            "name": getattr(info, "name", ""),
            "type": str(getattr(info, "type", "")),
            "ip": ip,
            "port": str(getattr(info, "port", "")),
            "support_x1": bool(getattr(info, "support_x1", False)),
            "support_x2": bool(getattr(info, "support_x2", False)),
            "support_color": bool(getattr(info, "support_color", False)),
            "support_extra": bool(getattr(info, "support_extra", False)),
            "workingdist_near_mm": getattr(info, "workingdist_near_mm", None),
            "workingdist_far_mm": getattr(info, "workingdist_far_mm", None),
        }

    def list_devices(self, *, max_age: float = 0) -> List[Dict[str, Any]]:
        """枚举所有 GigE/USB 设备（只读，不打开相机）。"""
        if (max_age > 0 and self._capturing.is_set()
                and self._discovery_cache is not None):
            return [dict(item) for item in self._discovery_cache]
        self.system_init()
        with self._lock:
            if (max_age > 0 and self._discovery_cache is not None
                    and time.monotonic() - self._discovery_checked < min(max_age, 5)):
                return [dict(item) for item in self._discovery_cache]
            # SDK 示例：ret, devices = RVC.SystemListDevices(opt)
            # devices 是 list，len(devices) 即实际设备数
            scan_result = RVC.SystemListDevices(RVC.SystemListDeviceTypeEnum.All)
            devices = scan_result[1] if isinstance(scan_result, tuple) else scan_result
            result: List[Dict[str, Any]] = []
            for dev in devices:
                ip = self._device_ip(dev)
                result.append(self._info_dict(dev, ip))
            self._discovery_cache = [dict(item) for item in result]
            self._discovery_checked = time.monotonic()
            return result


    def _find_device_locked(
        self, sn: Optional[str] = None, ip: Optional[str] = None
    ) -> Any:
        # SDK 示例：ret, devices = RVC.SystemListDevices(opt)，len(devices) 即设备数
        scan_result = RVC.SystemListDevices(RVC.SystemListDeviceTypeEnum.All)
        devices = scan_result[1] if isinstance(scan_result, tuple) else scan_result
        if len(devices) == 0:
            try:
                from camera_network import DEFAULTS as _camera_defaults
                fallback_ip = _camera_defaults['rvc_ip']
            except Exception:
                fallback_ip = '192.168.192.160'
            target_ip = ip or fallback_ip
            raise RvcControllerError(
                "未发现任何 RVC 设备：请检查相机电源、网线/网卡网段"
                f"（相机 {target_ip}，网卡需同网段），并关闭 RVCManager"
            )
        resolved: List[tuple] = []
        for dev in devices:
            # SDK 示例：ret, info = device.GetDeviceInfo()
            info_result = dev.GetDeviceInfo()
            info = info_result[1] if isinstance(info_result, tuple) else info_result
            dev_ip = self._device_ip(dev)
            resolved.append((dev, info, dev_ip))

        def _match(candidate: tuple) -> bool:
            _, info_obj, dev_ip = candidate
            if sn and getattr(info_obj, "sn", "") == sn:
                return True
            if ip and dev_ip == ip:
                return True
            return False

        if sn or ip:
            for candidate in resolved:
                if _match(candidate):
                    return candidate
            target = sn or ip
            available = [
                f"{getattr(i, 'sn', '')}@{dip}" for _, i, dip in resolved
            ]
            raise RvcControllerError(
                f"未找到目标 RVC 设备 {target}，当前在线设备: {available}"
            )
        return resolved[0]

    # ── 连接 / 断开 ─────────────────────────────────────────────────────
    def connect(
        self,
        sn: Optional[str] = None,
        ip: Optional[str] = None,
        camera_id: Any = 0,
    ) -> Dict[str, Any]:
        with self._lock:
            self._connection_target = dict(sn=sn, ip=ip, camera_id=camera_id)
            self.system_init()
            # opened records a previous Open(), not current network connectivity.
            # After a NIC reset an old handle must be destroyed before enumeration.
            if self._dev:
                same_device = (not sn or self._dev.info.sn == sn) and (
                    not ip or self._dev.ip == ip)
                try:
                    live = self._dev.opened and self._dev.camera.IsOpen()
                except Exception:
                    live = False
                if same_device and live:
                    return self.status()
                self._close_locked()

            device, info, dev_ip = self._find_device_locked(sn=sn, ip=ip)

            # SDK 示例：固件不匹配时应提示升级（IsFirmwareMatch）
            try:
                if not device.IsFirmwareMatch():
                    logger.warning(
                        "RVC 相机固件版本不匹配（SN=%s），建议用 RVCManager 升级固件",
                        getattr(info, "sn", ""),
                    )
            except Exception:
                pass  # 旧版 SDK 可能无此方法

            # SDK 示例 QuickCaptureX2：X2 用 RVC.X2.Create(device)，不传 CameraID
            # SDK 示例 QuickCaptureX1：X1 用 RVC.X1.Create(device, RVC.CameraID_Left)
            support_x2 = bool(getattr(info, "support_x2", False))
            family = "X2" if support_x2 else "X1"
            cam_id_enum = self._resolve_camera_id(camera_id)
            if family == "X2":
                camera = RVC.X2.Create(device)   # X2 不传 CameraID
            else:
                camera = RVC.X1.Create(device, cam_id_enum)

            opened = bool(camera.Open())
            if not opened:
                msg = RVC.GetLastErrorMessage() or "Open 返回 False"
                try:
                    if family == "X2":
                        RVC.X2.Destroy(camera)
                    else:
                        RVC.X1.Destroy(camera)
                except Exception:
                    pass
                raise RvcControllerError(
                    f"打开 RVC {family} 相机失败（SN={getattr(info, 'sn', '')} "
                    f"IP={dev_ip}）：{msg}。若提示占用，请关闭 RVCManager 后重试"
                )

            self._dev = _Device(
                device=device, info=info, ip=dev_ip, family=family,
                camera=camera, opened=True,
            )
            # Pin recovery to this physical camera, even if discovery order changes.
            self._connection_target = dict(
                sn=getattr(info, "sn", "") or sn, ip=None if getattr(info, "sn", "") else dev_ip,
                camera_id=camera_id,
            )
            self.last_error = ""
            return self.status()


    @staticmethod
    def _resolve_camera_id(camera_id: Any):
        if isinstance(camera_id, str) and camera_id.isdigit():
            camera_id = int(camera_id)
        attr = _CAMERA_IDS.get(camera_id)
        if attr is None and isinstance(camera_id, int):
            attr = _CAMERA_IDS.get(0)
        if attr is None:
            raise RvcConfigError(f"不支持的 CameraID: {camera_id}")
        return getattr(RVC, attr)

    def _close_locked(self) -> None:
        dev = self._dev
        if dev is None:
            return
        if dev.camera is not None:
            try:
                if dev.opened:
                    dev.camera.Close()
            except Exception:
                pass
            try:
                # SDK 示例：用静态方法 RVC.X1.Destroy / RVC.X2.Destroy
                if dev.family == "X2":
                    RVC.X2.Destroy(dev.camera)
                else:
                    RVC.X1.Destroy(dev.camera)
            except Exception:
                pass
        dev.opened = False
        dev.camera = None
        self._dev = None


    def disconnect(self) -> Dict[str, Any]:
        with self._lock:
            self._connection_target = None
            self._close_locked()
            return self.status()

    def start_connection_monitor(self) -> None:
        """Check idle connections every five seconds; never race SDK capture calls."""
        with self._lock:
            if self._monitor_thread is not None and self._monitor_thread.is_alive():
                return
            self._monitor_stop.clear()
            self._monitor_thread = threading.Thread(
                target=self._monitor_connections, name="rvc-reconnect", daemon=True,
            )
            self._monitor_thread.start()

    def _is_connected_locked(self) -> bool:
        try:
            return bool(self._dev and self._dev.opened and self._dev.camera.IsOpen())
        except Exception:
            return False

    def _ensure_connected_locked(self) -> None:
        if self._is_connected_locked():
            return
        if self._connection_target is None:
            raise RvcControllerError("相机未连接，请先连接相机（/connect）")
        self.recover(**self._connection_target)

    def _monitor_connections(self) -> None:
        while not self._monitor_stop.wait(5):
            with self._lock:
                if self._monitor_stop.is_set():
                    return
                if self._connection_target is None or self._is_connected_locked():
                    continue
                try:
                    self._ensure_connected_locked()
                    logger.info("3D 相机自动重连成功")
                except Exception as exc:
                    self.last_error = str(exc)
                    logger.warning("3D 相机自动重连失败，5 秒后重试: %s", exc)

    def recover(
        self, sn: Optional[str] = None, ip: Optional[str] = None, camera_id: Any = 0
    ) -> Dict[str, Any]:
        """断线恢复：释放句柄 → 重新 SystemInit → 重新枚举连接。"""
        with self._lock:
            self._close_locked()
            try:
                if RVC.SystemIsInited():
                    RVC.SystemShutdown()
            except Exception:
                pass
            self._inited = False
            return self.connect(sn=sn, ip=ip, camera_id=camera_id)

    # ── 参数设置 ────────────────────────────────────────────────────────
    @staticmethod
    def resolve_mode(mode: str) -> str:
        """把业务侧模式名解析为 RVC 原生模式名。"""
        if not mode:
            raise RvcConfigError("采集模式不能为空")
        native = MODE_ALIASES.get(str(mode).strip().upper())
        if native is None:
            native = str(mode).strip()
        if native not in _MODE_ENUM_ATTR:
            raise RvcConfigError(
                f"不支持的 RVC 采集模式: {mode}，可选: {sorted(set(MODE_ALIASES.values()))}"
            )
        return native

    def _mode_enum(self, native_mode: str):
        return getattr(RVC, _MODE_ENUM_ATTR[native_mode])

    def set_mode(self, mode: str) -> Dict[str, Any]:
        native = self.resolve_mode(mode)
        with self._lock:
            self._save_config({"capture_mode": int(self._mode_enum(native))})
            return {"mode": native}

    def set_exposure(
        self,
        exposure_2d: Optional[float] = None,
        exposure_3d: Optional[float] = None,
        gain_2d: Optional[float] = None,
        gain_3d: Optional[float] = None,
        projector_brightness: Optional[int] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            updates = {key: value for key, value in {
                "exposure_time_2d": exposure_2d, "exposure_time_3d": exposure_3d,
                "gain_2d": gain_2d, "gain_3d": gain_3d,
                "projector_brightness": projector_brightness,
            }.items() if value is not None}
            if updates:
                self._save_config(updates)
            return {
                "exposure_2d": self.state.exposure_2d,
                "exposure_3d": self.state.exposure_3d,
                "gain_2d": self.state.gain_2d,
                "gain_3d": self.state.gain_3d,
                "projector_brightness": self.state.projector_brightness,
            }

    # ── 采集 ────────────────────────────────────────────────────────────
    def _build_options(self, family: str, overrides: Dict[str, Any]):
        options = RVC.X2_CaptureOptions() if family == "X2" else RVC.X1_CaptureOptions()
        self._apply_json_options(options)
        overrides = {k: v for k, v in overrides.items() if v is not None}
        native_mode = self.resolve_mode(overrides.get("mode") or self.state.mode)
        options.capture_mode = self._mode_enum(native_mode)

        # SDK X2/X1_CaptureOptions.exposure_time_2d/3d 只接受 int，不接受 float
        options.exposure_time_2d = int(
            overrides.get("exposure_2d", self.state.exposure_2d)
        )
        options.exposure_time_3d = int(
            overrides.get("exposure_3d", self.state.exposure_3d)
        )
        if hasattr(options, "gain_2d"):
            options.gain_2d = float(overrides.get("gain_2d", self.state.gain_2d))
            options.gain_3d = float(overrides.get("gain_3d", self.state.gain_3d))
        if hasattr(options, "projector_brightness"):
            options.projector_brightness = int(
                overrides.get(
                    "projector_brightness", self.state.projector_brightness
                )
            )
        # 是否采集 2D 由 JSON 决定；点云保留算法要求的相机坐标系。
        options.enable_2d_in_capture = self.state.save_2d
        if hasattr(options, "transform_to_camera"):
            self._set_transform_camera(options, family)
        return options, native_mode

    def _set_transform_camera(self, options, family=None):
        # X1 accepts bool; X2 requires CameraID. Match the preview image channel.
        if (family or self._dev.family) == "X2":
            options.transform_to_camera = (
                RVC.CameraID_Extra if getattr(getattr(self._dev, "info", None), "support_extra", False)
                else RVC.CameraID_Left
            )
        else:
            options.transform_to_camera = True

    def capture(
        self,
        output_dir: Path,
        *,
        mode: Optional[str] = None,
        exposure_2d: Optional[float] = None,
        exposure_3d: Optional[float] = None,
        projector_brightness: Optional[int] = None,
        save_2d: bool = True,
        save_ply: bool = True,
        pointcloud_scale: Optional[float] = None,
    ) -> Dict[str, Any]:
        overrides = {
            "mode": mode,
            "exposure_2d": exposure_2d,
            "exposure_3d": exposure_3d,
            "projector_brightness": projector_brightness,
            "save_2d": save_2d,
        }
        started = time.perf_counter()
        timings = {}
        checkpoint = started

        def mark(stage):
            nonlocal checkpoint
            now = time.perf_counter()
            timings[stage] = round((now - checkpoint) * 1000, 2)
            checkpoint = now

        with self._lock:
            mark("lock_wait_ms")
            self._ensure_connected_locked()
            self._status_snapshot = self._build_status_locked()
            self._capturing.set()
            try:
                self._reload_config()
                native_mode = self.resolve_mode(mode or self.state.mode)
                if native_mode in LINE_SCAN_MODES:
                    raise RvcControllerError(
                        f"{native_mode} 为线扫模式，需要工件/相机配合运动采集，"
                        "普通拍照接口不支持，请改用线扫流程"
                    )

                output_dir = Path(output_dir)
                output_dir.mkdir(parents=True, exist_ok=True)
                stamp = time.strftime("%Y%m%d_%H%M%S")
                token = f"{stamp}_{self.capture_count + 1:06d}"

                options, native_mode = self._build_options(self._dev.family, overrides)
                mark("prepare_ms")
                # IsOpen can remain true on a stale SDK handle. Rebuild it on a
                # failed acquisition, then retry only once (before saving any output).
                for attempt in range(2):
                    try:
                        if not self._dev.camera.Capture(options):
                            raise RvcControllerError(RVC.GetLastErrorMessage() or "Capture 返回 False")
                        break
                    except Exception as exc:
                        self.last_error = str(exc)
                        self._close_locked()
                        if attempt:
                            raise RvcControllerError(f"重连后采集仍失败: {exc}") from exc
                        logger.warning("3D 采集失败，重建连接后重试一次: %s", exc)
                        self._ensure_connected_locked()
                        options, native_mode = self._build_options(self._dev.family, overrides)

                mark("sdk_capture_ms")
                scale = (
                    float(pointcloud_scale)
                    if pointcloud_scale is not None
                    else self.state.pointcloud_scale
                )

                result: Dict[str, Any] = {
                    "config_path": str(self.config_path),
                    "unsupported_config_fields": list(self.unsupported_config_fields),
                    "frame_index": self.capture_count + 1,
                    "mode": native_mode,
                    "family": self._dev.family,
                    "sn": getattr(self._dev.info, "sn", ""),
                    "name": getattr(self._dev.info, "name", ""),
                    "ip": self._dev.ip,
                }

                # ── 点云：SDK 示例 pm_np = np.array(pm, copy=False).reshape(-1, 3) ──
                point_map = self._dev.camera.GetPointMap()
                if point_map is None or not point_map.IsValid():
                    raise RvcControllerError("采集成功但点云无效，请检查曝光/模式或相机状态")
                # SDK 示例使用 copy=False；reshape(-1,3) 展平为 N×3，再按尺寸还原组织化
                pm_flat = np.array(point_map, copy=False).reshape(-1, 3).astype(np.float64)
                size = point_map.GetSize()
                width = int(getattr(size, "width", 0) or getattr(size, "cols", 0))
                height = int(getattr(size, "height", 0) or getattr(size, "rows", 0))
                if width > 0 and height > 0 and pm_flat.shape[0] == width * height:
                    cloud = pm_flat.reshape(height, width, 3)
                else:
                    # 兜底：保留展平格式
                    cloud = pm_flat
                if scale != 1.0:
                    # pm_flat already owns a float64 copy; do not allocate another
                    # full cloud, and never modify the SDK-owned PointMap buffer.
                    cloud *= scale
                result["width"] = width
                result["height"] = height
                if cloud.ndim == 3:
                    result["point_count"] = int(np.isfinite(cloud).all(axis=2).sum())
                else:
                    result["point_count"] = int(np.isfinite(cloud).all(axis=1).sum())

                mark("pointcloud_convert_ms")
                if save_ply:
                    ply_path = output_dir / f"pointcloud_{token}.ply"
                    try:
                        # SDK 示例：pm.Save(path, RVC.PointMapUnitEnum.Millimeter, True)
                        saved = bool(
                            point_map.Save(str(ply_path), RVC.PointMapUnitEnum.Millimeter, True)
                        )
                    except Exception:
                        try:
                            # 兼容旧版 SDK 不同枚举路径
                            saved = bool(
                                point_map.Save(
                                    str(ply_path), RVC.PointMapTypeEnum.PointsOnly,
                                    RVC.Millimeter, True,
                                )
                            )
                        except Exception:
                            saved = False
                    if saved:
                        result["pointcloud_ply"] = str(ply_path)

                mark("save_ply_ms")
                # ── 2D 图像：X2 需传 camera_id（SDK 示例：img = x2.GetImage(camera_id)）──
                if save_2d:
                    try:
                        if self._dev.family == "X2":
                            # 优先 Extra，否则 Left（与 SDK QuickCaptureX2 示例一致）
                            info = self._dev.info
                            cam_id_for_img = (
                                RVC.CameraID_Extra
                                if getattr(info, "support_extra", False)
                                else RVC.CameraID_Left
                            )
                            image = self._dev.camera.GetImage(cam_id_for_img)
                        else:
                            image = self._dev.camera.GetImage()
                    except Exception:
                        image = None

                    if image is not None and image.IsValid():
                        img_size = image.GetSize()
                        img_w = int(getattr(img_size, "width", 0) or getattr(img_size, "cols", 0))
                        img_h = int(getattr(img_size, "height", 0) or getattr(img_size, "rows", 0))
                        img_path = output_dir / f"image2d_{token}.png"
                        if bool(image.SaveImage(str(img_path))):
                            result["image_2d"] = str(img_path)
                            result["image_width"] = img_w
                            result["image_height"] = img_h
                        image_array = np.array(image, copy=False)
                        result["image_shape"] = list(image_array.shape)
                    else:
                        result["image_2d"] = ""

                self.capture_count += 1
                self.state.mode = native_mode
                self.last_error = ""
                self._status_snapshot = self._build_status_locked()
                mark("save_2d_ms")
            finally:
                self._capturing.clear()

        # Persist the owned numpy copy outside the camera lock so /status and
        # the next request do not block behind disk I/O.
        npy_path = output_dir / f"pointcloud_{token}.npy"
        np.save(npy_path, cloud)
        result["pointcloud_npy"] = str(npy_path)
        mark("save_npy_ms")
        timings["total_ms"] = round((time.perf_counter() - started) * 1000, 2)
        result["timings"] = timings
        logger.info("3D 采集耗时 frame=%s mode=%s timings=%s", self.capture_count, native_mode, timings)
        return result


    # ── 状态 ────────────────────────────────────────────────────────────
    def _build_status_locked(self) -> Dict[str, Any]:
        connected = False
        if self._dev is not None and self._dev.opened and self._dev.camera is not None:
            try:
                if self._dev.family == "X1":
                    connected = bool(RVC.X1.IsOpen(self._dev.camera))
                else:
                    connected = bool(RVC.X2.IsOpen(self._dev.camera))
            except Exception:
                connected = False
        data: Dict[str, Any] = {
            "connected": connected,
            "streaming": connected,   # RVC 为单次触发采集，连接即视为可采
            "sdk_version": str(RVC.GetVersion()),
            "mode": self.state.mode,
            "exposure_2d": self.state.exposure_2d,
            "exposure_3d": self.state.exposure_3d,
            "projector_brightness": self.state.projector_brightness,
            "config_path": str(self.config_path),
            "unsupported_config_fields": self.unsupported_config_fields,
            "capture_count": self.capture_count,
            "last_error": self.last_error,
        }
        if self._dev is not None and getattr(self._dev, "device", None) is not None:
            data["device"] = self._info_dict(self._dev.device, getattr(self._dev, "ip", ""))
            data["family"] = getattr(self._dev, "family", "")
        elif self._dev is not None and getattr(self._dev, "family", None):
            data["family"] = self._dev.family
        return data

    def status(self) -> Dict[str, Any]:
        if self._capturing.is_set() and self._status_snapshot is not None:
            return dict(self._status_snapshot)
        with self._lock:
            data = self._build_status_locked()
            self._status_snapshot = dict(data)
            return data
