"""3D 料架定位离线数据包的文件存储服务。"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import tempfile
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import numpy as np
from .pointcloud_units import load_pointcloud_mm, to_millimeters
from django.conf import settings
from django.urls import reverse
from django.utils import timezone

logger = logging.getLogger(__name__)


class OfflineDataPackageError(ValueError):
    """数据包不存在、损坏或格式不合法。"""


class OfflineDataPackageService:
    """保存、加载、列出、重新定位和删除离线数据包。"""

    REQUIRED_FILES = (
        "metadata.json",
        "pointcloud.npy",
        "hand_eye_matrix.npy",
        "robot_pose_matrix.npy",
        "roi_config.json",
    )
    PACKAGE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")

    @classmethod
    def for_library(cls, library, recipe_id=None):
        if library == 'history':
            from .recipe_paths import resolve_history_3d_dir

            recipe = None
            resolved_recipe_id = None
            if recipe_id not in (None, ''):
                if isinstance(recipe_id, bool) or not str(recipe_id).isdigit():
                    raise OfflineDataPackageError('无效的配方编号')
                from .models import RackLocationRecipe
                recipe = RackLocationRecipe.objects.filter(pk=int(recipe_id)).first()
                if recipe is None:
                    raise OfflineDataPackageError('配方不存在')
                resolved_recipe_id = recipe.pk
            try:
                history_dir = resolve_history_3d_dir(recipe)
            except ValueError as exc:
                raise OfflineDataPackageError(str(exc)) from exc
            return cls(history_dir, history=True, recipe_id=resolved_recipe_id)
        return cls()

    def _preview_url(self, route, name):
        url = reverse('vision:' + route, args=[name])
        if not self.history:
            return url
        if self.recipe_id is not None:
            return f'{url}?library=history&recipe_id={self.recipe_id}'
        return f'{url}?library=history'

    def __init__(self, base_dir: Optional[str] = None, *, history=False, recipe_id=None):
        self.history = history
        self.recipe_id = recipe_id
        configured = getattr(settings, "OFFLINE_DATA_PACKAGE_DIR", None)
        self.base_dir = Path(base_dir or configured or (Path(settings.BASE_DIR) / "3d_SDK" / "pic"))
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.base_dir / "index.json"

    def create_package(
        self,
        pointcloud: np.ndarray,
        hand_eye_matrix: np.ndarray,
        robot_pose_matrix: np.ndarray,
        roi_config: Dict[str, Any],
        recipe,
        layer_no: int,
        camera_info: Dict[str, Any],
        result: Optional[Dict[str, Any]] = None,
        description: str = "",
        image_2d_path: Optional[Path] = None,
        history_task=None,
        pointcloud_path=None,
        include_ply=True,
        preview_path=None,
    ) -> Dict[str, Any]:
        cloud = self._validate_pointcloud(pointcloud)
        hand_eye = self._validate_matrix(hand_eye_matrix, "手眼标定矩阵")
        robot_pose = self._validate_matrix(robot_pose_matrix, "机器人位姿矩阵")
        created_at = timezone.now()
        if history_task is None:
            package_name = self._unique_package_name(recipe.position_no, layer_no, created_at)
        else:
            created_at = history_task.started_at or history_task.created_at
            stamp = timezone.localtime(created_at).strftime("%Y-%m-%d_%H-%M-%S_%f")
            package_name = f"{stamp}_{history_task.pk}"
        package_dir = self.base_dir / package_name
        staging_parent = self.base_dir
        if history_task is not None and self.base_dir.parent != self.base_dir.parent.parent:
            staging_parent = self.base_dir.parent
        try:
            temp_dir = Path(tempfile.mkdtemp(prefix=f".{package_name}-", dir=staging_parent))
        except PermissionError:
            temp_dir = Path(tempfile.mkdtemp(prefix=f".{package_name}-", dir=self.base_dir))

        metadata = {
            "package_name": package_name,
            "created_at": created_at.isoformat(),
            "source": camera_info.get("source", "workbench"),
            "description": str(description or ""),
            "recipe": self._recipe_metadata(recipe),
            "layer": {"layer_no": int(layer_no or 1)},
            "camera": {
                **self._json_safe(camera_info),
                "pointcloud_unit": "mm",
                "width": int(camera_info.get("width") or self._cloud_width(cloud)),
                "height": int(camera_info.get("height") or self._cloud_height(cloud)),
            },
            "robot": self._json_safe(getattr(recipe, "capture_pose", {}) or {}),
            "point_count": int(cloud.reshape(-1, 3).shape[0]),
            "has_result": bool(result),
        }

        try:
            self._write_json(temp_dir / "metadata.json", metadata)
            from .rack_cloud_roi import cloud_config
            self._write_json(temp_dir / "roi_config.json", cloud_config(roi_config))
            if pointcloud_path:
                # Immutable source: a hard link avoids a second NPY write. Copy
                # on another volume; either owns data independently of cleanup.
                try:
                    os.link(pointcloud_path, temp_dir / 'pointcloud.npy')
                except OSError:
                    shutil.copyfile(pointcloud_path, temp_dir / 'pointcloud.npy')
            else:
                np.save(temp_dir / "pointcloud.npy", cloud, allow_pickle=False)
            if include_ply:
                self._write_ply(temp_dir / "pointcloud.ply", cloud)
            np.save(temp_dir / "hand_eye_matrix.npy", hand_eye, allow_pickle=False)
            np.save(temp_dir / "robot_pose_matrix.npy", robot_pose, allow_pickle=False)
            if result:
                self._write_json(temp_dir / "result.json", result)
            if preview_path:
                from PIL import Image
                with Image.open(preview_path) as preview:
                    preview.save(temp_dir / 'preview.png')
            else:
                self._write_preview(temp_dir / "preview.png", cloud)
            if image_2d_path is not None:
                from PIL import Image
                with Image.open(image_2d_path) as image:
                    if image.size != (self._cloud_width(cloud), self._cloud_height(cloud)):
                        raise OfflineDataPackageError('2D原图尺寸与点云不一致，无法保存像素对应关系')
                    if image.format == 'PNG':
                        shutil.copyfile(image_2d_path, temp_dir / 'image2d.png')
                    else:
                        image.save(temp_dir / 'image2d.png', format='PNG')
            if history_task is not None:
                from .history_cycle import publish
                publish(temp_dir, package_dir)
            else:
                os.replace(temp_dir, package_dir)
                self._rebuild_index()
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise

        return {**self._summary(metadata), "package_path": str(package_dir)}

    def load_package(self, package_name: str) -> Dict[str, Any]:
        """加载标准数据包（包含所有必需文件）"""
        package_dir = self._package_dir(package_name)
        
        # 检查必需文件，但给出更友好的错误提示
        missing = [name for name in self.REQUIRED_FILES if not (package_dir / name).is_file()]
        if missing:
            # 如果是原始数据包，提供友好的提示
            if self._is_raw_package(package_dir):
                raise OfflineDataPackageError(
                    f"这是一个原始数据包（包含 PointCloud.ply），"
                    f"请使用'加载'功能直接加载，或使用 load_raw_package() 方法加载。"
                )
            else:
                raise OfflineDataPackageError(f"数据包文件缺失: {', '.join(missing)}")
        
        try:
            metadata = self._read_json(package_dir / "metadata.json")
            roi_config = self._read_json(package_dir / "roi_config.json")
            pointcloud = self._validate_pointcloud(np.load(package_dir / "pointcloud.npy", allow_pickle=False))
            pointcloud = to_millimeters(pointcloud, metadata.get('camera', {}).get('pointcloud_unit', 'mm'))
            hand_eye = self._validate_matrix(
                np.load(package_dir / "hand_eye_matrix.npy", allow_pickle=False), "手眼标定矩阵"
            )
            robot_pose = self._validate_matrix(
                np.load(package_dir / "robot_pose_matrix.npy", allow_pickle=False), "机器人位姿矩阵"
            )
            result_path = package_dir / "result.json"
            result = self._read_json(result_path) if result_path.is_file() else None
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise OfflineDataPackageError(f"数据包损坏: {package_name}") from exc
        return {
            "metadata": metadata,
            "roi_config": roi_config,
            "pointcloud": pointcloud,
            "hand_eye_matrix": hand_eye,
            "robot_pose_matrix": robot_pose,
            "result": result,
            "package_path": str(package_dir),
        }

    @staticmethod
    def _pointcloud_shape(package_dir: Path, raw: bool = False) -> tuple:
        """Read array dimensions / PLY header without decoding point coordinates."""
        ply_path = package_dir / "PointCloud.ply"
        if raw and ply_path.is_file():
            with ply_path.open("rb") as stream:
                if stream.readline(256).strip() != b"ply":
                    raise OfflineDataPackageError("Invalid PLY header")
                count = None
                for _ in range(4096):
                    fields = stream.readline(4096).split()
                    if fields[:2] == [b"element", b"vertex"]:
                        count = int(fields[2])
                    if fields == [b"end_header"]:
                        if count is not None and count >= 0:
                            return (count, 3)
                        break
            raise OfflineDataPackageError("Invalid PLY vertex count")
        cloud = np.load(package_dir / "pointcloud.npy", mmap_mode="r", allow_pickle=False)
        try:
            return tuple(cloud.shape)
        finally:
            cloud._mmap.close()

    def package_detail(self, package_name: str) -> Dict[str, Any]:
        """Inspect metadata only; validate and decode coordinates when loading."""
        package_dir = self._package_dir(package_name)
        is_raw = self._is_raw_package(package_dir) and not (package_dir / "metadata.json").is_file()
        try:
            shape = self._pointcloud_shape(package_dir, raw=is_raw)
            if is_raw:
                summary = self._raw_package_summary(package_dir)
                if len(shape) == 2:
                    from PIL import Image
                    with Image.open(self.get_raw_preview(package_name)) as preview:
                        width, height = preview.size
                    if width * height != shape[0]:
                        raise OfflineDataPackageError("点云数量与预览图不一致")
                    shape = (height, width, 3)
                metadata = {**summary, "camera": {"width": shape[1], "height": shape[0]}}
                roi_config, result = {}, None
            else:
                missing = [name for name in self.REQUIRED_FILES if not (package_dir / name).is_file()]
                if missing:
                    raise OfflineDataPackageError(f"数据包文件缺失: {', '.join(missing)}")
                metadata = self._read_json(package_dir / "metadata.json")
                summary = self._summary(metadata)
                roi_config = self._read_json(package_dir / "roi_config.json")
                result_path = package_dir / "result.json"
                result = self._read_json(result_path) if result_path.is_file() else None
            return {**summary, "metadata": metadata, "roi_config": roi_config,
                    "result": result, "pointcloud_shape": list(shape), "is_raw": is_raw,
                    "has_npy": (package_dir / "pointcloud.npy").is_file(),
                    "has_ply": (package_dir / "pointcloud.ply").is_file() or (package_dir / "PointCloud.ply").is_file()}
        except (OSError, ValueError, KeyError, IndexError) as exc:
            raise OfflineDataPackageError(f"数据包详情读取失败: {package_name}: {exc}") from exc

    def list_packages(self, limit: Optional[int] = 100, include_raw: bool = False) -> List[Dict[str, Any]]:
        summaries: List[Dict[str, Any]] = []
        for child in self.base_dir.iterdir():
            if not child.is_dir() or child.name.startswith("."):
                continue
            try:
                metadata = self._read_json(child / "metadata.json")
                summaries.append(self._summary(metadata))
            except (OSError, json.JSONDecodeError, KeyError, TypeError):
                # 如果没有metadata.json，尝试识别为原始数据包（包含PointCloud.ply的文件夹）
                if include_raw and self._is_raw_package(child):
                    summaries.append(self._raw_package_summary(child))
                continue
        summaries.sort(key=lambda item: item.get("created_at", ""), reverse=True)
        return summaries if limit is None else summaries[: max(0, int(limit))]

    def create_workbench_copy(self, package_name: str, recipe_id: Optional[Any] = None) -> Dict[str, Any]:
        package = self.load_package(package_name)
        self.get_2d_image(package_name)
        
        cloud = package["pointcloud"]
        if cloud.ndim == 2 and cloud.shape[1] == 3:
            camera_meta = package.get("metadata", {}).get("camera", {})
            w, h = camera_meta.get("width"), camera_meta.get("height")
            if w and h and w * h == cloud.shape[0]:
                cloud = cloud.reshape((int(h), int(w), 3))
        
        from apps.vision.rack_location import RackLocationService

        workbench_service = RackLocationService()
        token, preview_url, width, height = workbench_service._persist_workbench_frame(
            cloud, capture_metadata={'source': f'offline_package:{package_name}'},
            generate_preview=False
        )
        preview_url = self._preview_url('offline_raw_preview', package_name) + ('&' if self.history else '?') + 'image=2d'
        payload = {
            "pointcloud_token": token,
            "preview_image_url": preview_url,
            "image_width": width,
            "image_height": height,
            "source": f"offline_package:{package_name}",
            "roi_config": package["roi_config"],
            "result": package["result"],
            "metadata": package["metadata"],
        }

        current_recipe = None
        if recipe_id:
            from apps.vision.models import RackLocationRecipe
            current_recipe = RackLocationRecipe.objects.filter(pk=recipe_id).first()

        projection_config = dict(current_recipe.roi_config or {}) if current_recipe else dict(package["roi_config"] or {})

        try:
            projection_recipe = SimpleNamespace(
                roi_config=projection_config,
                hand_eye_config={},
                capture_pose={},
            )
            payload["recipe_pixel_roi"] = workbench_service.project_recipe_roi_to_pixels(
                cloud, projection_recipe,
            )
        except (TypeError, ValueError, np.linalg.LinAlgError, KeyError) as exc:
            payload["roi_projection_error"] = str(exc)
        return payload

    def reprocess_package(
        self,
        package_name: str,
        recipe_id: int,
        layer_no: int,
        modified_roi: Optional[Dict[str, Any]] = None,
        algorithm: str = 'cloud_center',
    ) -> Dict[str, Any]:
        """重新处理数据包，支持标准数据包和原始数据包"""
        package_dir = self._package_dir(package_name)
        
        # 检查是否为原始数据包
        is_raw = self._is_raw_package(package_dir) and not (package_dir / "metadata.json").is_file()
        
        if is_raw:
            # 对于原始数据包，使用 load_raw_package
            package = self.load_raw_package(package_name)
        else:
            # 标准数据包
            package = self.load_package(package_name)
        from apps.vision.models import RackLocationRecipe
        from .rack_cloud_service import evaluate_cloud
        recipe = RackLocationRecipe.objects.get(pk=recipe_id, enabled=True)
        metadata = {**package['metadata'], 'camera': {**package['metadata'].get('camera', {}), 'pointcloud_unit': 'mm'}}
        from .rack_dual_point_views import _read_image
        image_path = self.get_2d_image(package_name)
        image = _read_image(image_path) if image_path else None
        result = evaluate_cloud(recipe, package['pointcloud'], metadata, layer_no=int(layer_no), algorithm=algorithm, camera_image=image)
        package_dir = self._package_dir(package_name)
        self._write_json(package_dir / "result.json", result)
        metadata = package["metadata"]
        metadata["has_result"] = True
        metadata["last_reprocessed_at"] = timezone.now().isoformat()
        self._write_json(package_dir / "metadata.json", metadata)
        self._rebuild_index()
        return result

    def delete_package(self, package_name: str) -> bool:
        """删除数据包（支持标准数据包和原始数据包）"""
        package_dir = self._package_dir(package_name)
        
        # 无论是标准数据包还是原始数据包，都可以直接删除文件夹
        shutil.rmtree(package_dir)
        self._rebuild_index()
        return True

    def preview_path(self, package_name: str) -> Path:
        preview = self._package_dir(package_name) / "preview.png"
        if not preview.is_file():
            raise OfflineDataPackageError("数据包预览图不存在")
        return preview

    def _package_dir(self, package_name: str) -> Path:
        if not package_name or not self.PACKAGE_NAME_RE.fullmatch(str(package_name)):
            raise OfflineDataPackageError("数据包名称不合法")
        package_dir = (self.base_dir / package_name).resolve()
        if package_dir.parent != self.base_dir.resolve() or not package_dir.is_dir():
            raise OfflineDataPackageError(f"数据包不存在: {package_name}")
        return package_dir

    def _summary(self, metadata: Dict[str, Any]) -> Dict[str, Any]:
        recipe = metadata.get("recipe") or {}
        layer = metadata.get("layer") or {}
        package_name = metadata["package_name"]
        return {
            "package_name": package_name,
            "created_at": metadata.get("created_at", ""),
            "recipe_name": recipe.get("recipe_name") or "未关联配方",
            "recipe_id": recipe.get("recipe_id"),
            "position_no": recipe.get("position_no"),
            "layer_no": layer.get("layer_no"),
            "source": metadata.get("source", ""),
            "point_count": metadata.get("point_count", 0),
            "has_result": bool(metadata.get("has_result")),
            "preview_url": self._preview_url("offline_package_preview", package_name),
        }

    def _rebuild_index(self) -> None:
        payload = {"updated_at": timezone.now().isoformat(), "packages": self.list_packages(100000)}
        temp_path = self.index_path.with_suffix(".json.tmp")
        self._write_json(temp_path, payload)
        os.replace(temp_path, self.index_path)

    def _unique_package_name(self, position_no: int, layer_no: int, created_at: datetime) -> str:
        stem = created_at.strftime(f"%Y-%m-%d_POS{int(position_no)}_L{int(layer_no)}_%H%M%S")
        candidate = stem
        counter = 1
        while (self.base_dir / candidate).exists():
            counter += 1
            candidate = f"{stem}_{counter}"
        return candidate

    @staticmethod
    def _write_ply(path: Path, cloud: np.ndarray) -> None:
        points = cloud.reshape(-1, 3)
        valid = np.isfinite(points).all(axis=1) & np.any(points != 0, axis=1)
        single_precision = points.dtype.kind == "f" and points.dtype.itemsize <= 4
        scalar = "float" if single_precision else "double"
        header = (
            "ply\nformat binary_little_endian 1.0\ncomment unit mm\n"
            f"element vertex {int(valid.sum())}\n"
            f"property {scalar} x\nproperty {scalar} y\nproperty {scalar} z\nend_header\n"
        )
        with path.open("wb") as stream:
            stream.write(header.encode("ascii"))
            points[valid].astype("<f4" if single_precision else "<f8", copy=False).tofile(stream)

    @classmethod
    def convert_npy_to_ply(
        cls,
        npy_path: Path,
        ply_path: Optional[Path] = None,
        *,
        overwrite: bool = False,
    ) -> Dict[str, Any]:
        """Convert a pointcloud .npy file to binary .ply while preserving the .npy file."""
        source = Path(npy_path)
        if not source.is_file():
            raise OfflineDataPackageError(f"点云 NPY 文件不存在: {source}")
        target = Path(ply_path) if ply_path is not None else source.with_suffix(".ply")
        created = False
        if overwrite or not target.is_file():
            cloud = cls._validate_pointcloud(np.load(source, allow_pickle=False))
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
            os.close(fd)
            temp_path = Path(temp_name)
            try:
                cls._write_ply(temp_path, cloud)
                os.replace(temp_path, target)
            except Exception:
                temp_path.unlink(missing_ok=True)
                raise
            created = True
        return {
            "npy_path": str(source),
            "ply_path": str(target),
            "created": created,
            "file_size_bytes": target.stat().st_size,
        }

    def ensure_package_ply(self, package_name: str, *, overwrite: bool = False) -> Dict[str, Any]:
        """Ensure a saved package or history record has both pointcloud.npy and pointcloud.ply."""
        package_dir = self._package_dir(package_name)
        npy_path = package_dir / "pointcloud.npy"
        if not npy_path.is_file():
            raise OfflineDataPackageError(f"数据包缺少 pointcloud.npy: {package_name}")
        return self.convert_npy_to_ply(npy_path, package_dir / "pointcloud.ply", overwrite=overwrite)

    @staticmethod
    def _validate_pointcloud(value: np.ndarray) -> np.ndarray:
        cloud = np.asarray(value)
        valid = (cloud.ndim == 3 and cloud.shape[2] == 3) or (cloud.ndim == 2 and cloud.shape[1] == 3)
        if not valid or cloud.size == 0:
            raise OfflineDataPackageError(f"点云格式错误: {cloud.shape}")
        return cloud

    @staticmethod
    def _validate_matrix(value: np.ndarray, label: str) -> np.ndarray:
        matrix = np.asarray(value, dtype=np.float64)
        if matrix.shape != (4, 4) or not np.isfinite(matrix).all():
            raise OfflineDataPackageError(f"{label}必须为有效的 4x4 矩阵")
        return matrix

    @staticmethod
    def _recipe_metadata(recipe) -> Dict[str, Any]:
        fields = (
            "capture_pose_slot", "recipe_name", "position_no", "rack_side", "standard_x", "standard_y", "standard_z",
            "max_offset_x", "max_offset_y", "max_offset_z", "confidence_threshold",
        )
        data = {"recipe_id": getattr(recipe, "id", None)}
        data.update({field: getattr(recipe, field, None) for field in fields})
        return OfflineDataPackageService._json_safe(data)

    @staticmethod
    def _json_safe(value: Any) -> Any:
        if isinstance(value, dict):
            return {str(key): OfflineDataPackageService._json_safe(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [OfflineDataPackageService._json_safe(item) for item in value]
        if isinstance(value, (Decimal, np.integer, np.floating)):
            return float(value)
        if isinstance(value, np.ndarray):
            return value.tolist()
        if isinstance(value, (datetime, Path)):
            return str(value)
        return value

    @classmethod
    def _write_json(cls, path: Path, payload: Any) -> None:
        with path.open("w", encoding="utf-8") as handle:
            json.dump(cls._json_safe(payload), handle, ensure_ascii=False, indent=2)

    @staticmethod
    def _read_json(path: Path) -> Dict[str, Any]:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)

    @staticmethod
    def _cloud_width(cloud: np.ndarray) -> int:
        return int(cloud.shape[1]) if cloud.ndim == 3 else int(cloud.shape[0])

    @staticmethod
    def _cloud_height(cloud: np.ndarray) -> int:
        return int(cloud.shape[0]) if cloud.ndim == 3 else 1

    @staticmethod
    def _write_preview(path: Path, cloud: np.ndarray) -> None:
        from PIL import Image
        from apps.vision.algorithms import image_io

        preview = image_io.pointcloud_to_preview(cloud)
        Image.fromarray(np.asarray(preview, dtype=np.uint8)).save(path, format="PNG")

    @staticmethod
    def _is_raw_package(package_dir: Path) -> bool:
        """检查文件夹是否包含原始点云数据（PointCloud.ply 或 PointCloud.npy）"""
        return (package_dir / "PointCloud.ply").is_file() or (package_dir / "pointcloud.npy").is_file()

    def _raw_package_summary(self, package_dir: Path) -> Dict[str, Any]:
        """为原始数据包生成摘要信息"""
        package_name = package_dir.name
        
        # 尝试从文件夹修改时间获取创建时间
        try:
            stat = package_dir.stat()
            created_at = datetime.fromtimestamp(stat.st_mtime).isoformat()
        except Exception:
            created_at = ""
        
        # Count from headers only, including ASCII PLY files.
        point_count = 0
        try:
            shape = self._pointcloud_shape(package_dir, raw=True)
            point_count = int(np.prod(shape[:-1]))
        except (OSError, ValueError, IndexError):
            pass

        # 检查是否有预览图
        preview_files = ["image2d.png", "Image.png", "image.png", "preview.png"]
        preview_url = None
        for preview_file in preview_files:
            if (package_dir / preview_file).is_file():
                # 为原始数据包生成预览URL
                preview_url = self._preview_url("offline_raw_preview", package_name)
                break
        
        return {
            "package_name": package_name,
            "created_at": created_at,
            "recipe_name": f"原始数据-{package_name}",
            "recipe_id": None,
            "position_no": "—",
            "layer_no": "—",
            "source": "raw_folder",
            "point_count": point_count,
            "has_result": False,
            "preview_url": preview_url or "",
            "is_raw": True,  # 标记为原始数据包
        }

    def load_raw_package(self, package_name: str) -> Dict[str, Any]:
        """加载原始数据包（从3d_SDK/pic文件夹）"""
        package_dir = self._package_dir(package_name)
        
        # 查找点云文件
        ply_path = package_dir / "PointCloud.ply"
        npy_path = package_dir / "pointcloud.npy"
        
        if ply_path.is_file():
            # 加载PLY点云
            pointcloud = self._load_ply_pointcloud(ply_path)
        elif npy_path.is_file():
            # 加载NPY点云
            pointcloud = load_pointcloud_mm(npy_path)
        else:
            raise OfflineDataPackageError(f"数据包中未找到点云文件: {package_name}")

        pointcloud = self._organize_raw_pointcloud(package_name, pointcloud)
        image_height, image_width = pointcloud.shape[:2]
        
        # 使用默认的手眼标定和机器人位姿矩阵
        hand_eye_matrix = np.eye(4, dtype=np.float64)
        robot_pose_matrix = np.eye(4, dtype=np.float64)
        
        # 创建基本的metadata
        metadata = {
            "package_name": package_name,
            "source": "raw_folder",
            "description": f"从原始文件夹导入: {package_name}",
            "recipe": {},
            "layer": {},
            "camera": {
                "width": int(image_width),
                "height": int(image_height),
            },
            "robot": {},
            "point_count": int(pointcloud.reshape(-1, 3).shape[0]),
            "has_result": False,
            "is_raw": True,
        }
        
        return {
            "metadata": metadata,
            "roi_config": {},
            "pointcloud": pointcloud,
            "hand_eye_matrix": hand_eye_matrix,
            "robot_pose_matrix": robot_pose_matrix,
            "result": None,
            "package_path": str(package_dir),
        }

    @staticmethod
    def _load_ply_pointcloud(ply_path: Path) -> np.ndarray:
        """加载PLY格式的点云文件"""
        try:
            from plyfile import PlyData
            
            plydata = PlyData.read(str(ply_path))
            vertex = plydata['vertex']
            
            # 提取XYZ坐标
            x = np.asarray(vertex['x'], dtype=np.float64)
            y = np.asarray(vertex['y'], dtype=np.float64)
            z = np.asarray(vertex['z'], dtype=np.float64)
            
            # 组合成点云数组 (N, 3)
            pointcloud = np.stack([x, y, z], axis=1)
            
            # 必须保留 PLY 的原始行数和像素顺序。无效点会在具体 ROI 裁剪时
            # 过滤；若在这里删除，会破坏 N == width*height，导致无法恢复
            # H×W×3 组织化点云，页面框选坐标也就无法对应到算法点云。
            if not np.isfinite(pointcloud).any():
                raise ValueError("点云中没有有效点")
            
            return pointcloud
            
        except ImportError:
            raise OfflineDataPackageError(
                "需要安装 plyfile 库来加载PLY文件: pip install plyfile"
            )
        except Exception as e:
            raise OfflineDataPackageError(f"加载PLY文件失败: {str(e)}")

    def _organize_raw_pointcloud(self, package_name: str, pointcloud: np.ndarray) -> np.ndarray:
        """按原始预览图尺寸恢复 H×W×3 点云，保证画布像素与点云一一对应。"""
        cloud = np.asarray(pointcloud)
        if cloud.ndim == 3 and cloud.shape[2] == 3:
            return cloud
        if cloud.ndim != 2 or cloud.shape[1] != 3:
            raise OfflineDataPackageError(
                f"原始点云格式错误，应为 H×W×3 或 N×3，实际为 {list(cloud.shape)}"
            )
        try:
            from PIL import Image
            with Image.open(self.get_raw_preview(package_name)) as preview:
                width, height = preview.size
        except Exception as exc:
            raise OfflineDataPackageError(
                f"无法读取原始预览图尺寸，不能恢复组织化点云: {package_name}"
            ) from exc
        expected = int(width) * int(height)
        if cloud.shape[0] != expected:
            raise OfflineDataPackageError(
                f"点云数量与预览图不一致：{cloud.shape[0]} != {width}×{height}，无法进行像素 ROI 计算"
            )
        return cloud.reshape(int(height), int(width), 3)

    def get_2d_image(self, package_name: str) -> Path:
        """Only select camera images, never depth or point-cloud previews."""
        package_dir = self._package_dir(package_name)
        files = {p.name.lower(): p for p in package_dir.iterdir() if p.is_file()}
        for name in ('image2d.png', 'image.png', 'rgb.png', 'color.png'):
            if name in files:
                return files[name]
        # 旧数据包可能没有2D图像，返回 None 而不是报错
        logger.warning(f'数据包缺少2D原图：{package_name}，将使用深度伪彩图代替')
        return None

    def get_raw_preview(self, package_name: str) -> Path:
        """获取原始数据包的预览图路径（不区分大小写）"""
        package_dir = self._package_dir(package_name)
        try:
            image = self.get_2d_image(package_name)
            if image is not None:
                return image
        except OfflineDataPackageError:
            pass
        
        # 查找预览图文件（不区分大小写）
        preview_files = ["Image.png", "preview.png", "image.png", "IMAGE.PNG", "PREVIEW.PNG"]
        
        # 先尝试精确匹配
        for preview_file in preview_files:
            preview_path = package_dir / preview_file
            if preview_path.is_file():
                return preview_path
        
        # 如果精确匹配失败，尝试不区分大小写查找
        try:
            for file in package_dir.iterdir():
                if file.is_file() and file.suffix.lower() == '.png':
                    lower_name = file.name.lower()
                    if 'image' in lower_name or 'preview' in lower_name:
                        return file
        except Exception:
            pass
        
        raise OfflineDataPackageError(f"数据包中未找到预览图: {package_name}")

    def create_workbench_copy_from_raw(self, package_name: str, recipe_id: Optional[Any] = None) -> Dict[str, Any]:
        """从原始数据包创建工作台副本"""
        self.get_2d_image(package_name)
        package = self.load_raw_package(package_name)
        cloud = package["pointcloud"]
        from apps.vision.rack_location import RackLocationService
        token, _generated_preview_url, width, height = (
            RackLocationService()._persist_workbench_frame(
                cloud, capture_metadata={'source': f'offline_package:{package_name}'},
                generate_preview=False)
        )

        metadata = dict(package["metadata"] or {})
        roi_config = dict(package["roi_config"] or {})
        if recipe_id:
            from apps.vision.models import RackLocationRecipe
            recipe = RackLocationRecipe.objects.filter(pk=recipe_id).first()
            if recipe:
                metadata["recipe"] = self._recipe_metadata(recipe)
                metadata["layer"] = {"layer_no": int(recipe.layer_no or 1)}
                roi_config = dict(recipe.roi_config or {})
        metadata["camera"] = {
            **dict(metadata.get("camera") or {}),
            "width": int(width),
            "height": int(height),
        }
        
        # 画布显示相机2D原图，点云副本仅供定位计算使用。
        preview_url = self._preview_url('offline_raw_preview', package_name) + ('&' if self.history else '?') + 'image=2d'
        
        payload = {
            "pointcloud_token": token,
            "preview_image_url": preview_url,
            "image_width": int(width),
            "image_height": int(height),
            "source": f"raw_package:{package_name}",
            "roi_config": roi_config,
            "result": package["result"],
            "metadata": metadata,
        }
        
        return payload
