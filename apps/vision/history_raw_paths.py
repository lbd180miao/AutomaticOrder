"""Resolve local raw-data filesystem paths for vision history detail views."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from django.conf import settings
from django.utils import timezone

from .models import VisionArchiveJob
from .recipe_paths import (
    configured_history_3d_dirs,
    configured_video_2d_dirs,
    resolve_history_3d_dir,
)


def _normalize_key(path: Path) -> str:
    text = str(path)
    return text.lower() if os.name == 'nt' else text


def _safe_resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


def _resolve_media_or_abs(raw_value: str) -> Path | None:
    text = str(raw_value or '').strip()
    if not text:
        return None
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = Path(settings.MEDIA_ROOT) / candidate
    return _safe_resolve(candidate)


def _candidate_3d_history_dirs(rack_result) -> list[Path]:
    dirs: list[Path] = []
    if rack_result is not None and getattr(rack_result, 'recipe_id', None):
        try:
            recipe = rack_result.recipe
        except Exception:
            recipe = None
        if recipe is not None:
            try:
                dirs.append(resolve_history_3d_dir(recipe, create=False))
            except ValueError:
                pass
    dirs.extend(configured_history_3d_dirs())
    offline_dir = getattr(settings, 'OFFLINE_DATA_PACKAGE_DIR', None) or (Path(settings.BASE_DIR) / '3d_SDK' / 'pic')
    dirs.append(Path(offline_dir))

    deduped: list[Path] = []
    seen: set[str] = set()
    for folder in dirs:
        resolved = _safe_resolve(folder)
        key = _normalize_key(resolved)
        if key not in seen:
            seen.add(key)
            deduped.append(resolved)
    return deduped


def _find_3d_history_package_dir(task, rack_result, archive_job) -> tuple[Path | None, bool]:
    """Return (package_dir, recorded_explicitly) for a 3D vision task."""
    if archive_job is not None and archive_job.package_path:
        return _safe_resolve(Path(archive_job.package_path)), True

    result_data = (rack_result.result_data if rack_result and isinstance(rack_result.result_data, dict) else {})
    for key in ('archive_package_path', 'package_path'):
        recorded = str(result_data.get(key) or '').strip()
        if recorded:
            return _safe_resolve(Path(recorded)), True

    if not getattr(task, 'pk', None):
        return None, False

    stamps: list[str] = []
    for dt in (getattr(task, 'started_at', None), getattr(task, 'created_at', None)):
        if dt is None:
            continue
        stamp = timezone.localtime(dt).strftime('%Y-%m-%d_%H-%M-%S_%f')
        if stamp not in stamps:
            stamps.append(stamp)

    if not stamps:
        return None, False

    for folder in _candidate_3d_history_dirs(rack_result):
        if not folder.is_dir():
            continue
        for stamp in stamps:
            candidate = folder / f'{stamp}_{task.pk}'
            if candidate.is_dir():
                return _safe_resolve(candidate), False
    return None, False


def _image_field_path(vision_image) -> Path | None:
    if not vision_image or not getattr(vision_image, 'file', None) or not vision_image.file.name:
        return None
    try:
        return _safe_resolve(Path(vision_image.file.path))
    except Exception:
        return _resolve_media_or_abs(vision_image.file.name)


def collect_task_raw_data_paths(
    task,
    *,
    rack_result=None,
    foam_result=None,
    original=None,
    depth_img=None,
    result_img=None,
) -> list[dict[str, Any]]:
    """Collect deduplicated local raw-data paths for a VisionTask detail page."""
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add_entry(label: str, path: Path | None, *, is_dir: bool = False, note: str = '') -> None:
        if path is None:
            return
        resolved = _safe_resolve(path)
        key = _normalize_key(resolved)
        if key in seen:
            return
        seen.add(key)
        exists = resolved.is_dir() if is_dir else resolved.is_file()
        entries.append({
            'label': label,
            'path': str(resolved),
            'exists': exists,
            'is_dir': is_dir,
            'note': note,
        })

    try:
        archive_job = task.archive_job
    except VisionArchiveJob.DoesNotExist:
        archive_job = None

    # 1. 3D 历史数据包目录及内部原始点云 / 原图
    if task.task_type == 'RACK_LOCATING' or rack_result is not None or archive_job is not None:
        package_dir, recorded = _find_3d_history_package_dir(task, rack_result, archive_job)
        if package_dir is not None:
            dir_exists = package_dir.is_dir()
            add_entry(
                '3D 原始数据包目录',
                package_dir,
                is_dir=True,
                note='包含点云、同步 2D 原图与标定元数据' if dir_exists else ('归档目录已被清理或移动' if recorded else ''),
            )
            if dir_exists:
                for filename, label in (
                    ('pointcloud.npy', '原始点云 (.npy)'),
                    ('pointcloud.ply', '原始点云 (.ply)'),
                    ('image2d.png', '同步 2D 原图（数据包）'),
                ):
                    file_path = package_dir / filename
                    if file_path.is_file():
                        add_entry(label, file_path, is_dir=False)
        elif archive_job is not None:
            payload = archive_job.payload if isinstance(archive_job.payload, dict) else {}
            status_note = f'归档状态：{archive_job.status_label}'
            if payload.get('directory'):
                add_entry('3D 归档目标目录', Path(payload['directory']), is_dir=True, note=status_note)
            if payload.get('source'):
                add_entry('待归档原始点云', Path(payload['source']), is_dir=False, note=status_note)

        # 采集阶段原始点云路径（通常位于 media/vision/rack_workbench/...）
        raw_ref = ''
        if rack_result is not None:
            result_data = rack_result.result_data if isinstance(rack_result.result_data, dict) else {}
            raw_ref = (
                rack_result.raw_data_path
                or result_data.get('raw_data_path')
                or result_data.get('pointcloud_token')
                or ''
            )
        raw_cloud_path = _resolve_media_or_abs(raw_ref)
        if raw_cloud_path is not None:
            add_entry(
                '采集原始点云',
                raw_cloud_path,
                is_dir=False,
                note='' if raw_cloud_path.is_file() else '采集缓存文件已清理',
            )

    # 2. 2D 泡棉图片归档目录及原始文件
    if foam_result is not None:
        folder, is_dedicated_dir = _find_2d_foam_result_dir(foam_result)
        if is_dedicated_dir and folder is not None:
            add_entry('2D 原始数据目录', folder, is_dir=True, note='包含原始图片、结果图与记录 JSON')
        if folder is not None and folder.is_dir():
            for filename, label in (
                (f'{foam_result.pk}_original.png', '2D 原始图像'),
                (f'{foam_result.pk}_result.png', '2D 结果图像'),
                (f'{foam_result.pk}.json', '2D 检测数据 (.json)'),
            ):
                candidate = folder / filename
                if candidate.is_file():
                    add_entry(label, candidate, is_dir=False)

    # 3. 任务关联的本地媒体图像文件
    for img, label in (
        (original, '相机原始 2D 图'),
        (depth_img, '深度预览图'),
        (result_img, '结果标注图'),
    ):
        img_path = _image_field_path(img)
        if img_path is not None:
            add_entry(label, img_path, is_dir=False, note='' if img_path.is_file() else '图像文件不存在')

    if rack_result is not None and rack_result.result_image_path:
        res_img_path = _resolve_media_or_abs(rack_result.result_image_path)
        if res_img_path is not None:
            add_entry('结果标注图', res_img_path, is_dir=False, note='' if res_img_path.is_file() else '图像文件不存在')

    return entries


def _find_2d_foam_result_dir(foam_result) -> tuple[Path | None, bool]:
    foam_root_cfg = getattr(settings, 'FOAM_HISTORY_PACKAGE_DIR', None)
    foam_root = _safe_resolve(Path(foam_root_cfg)) if foam_root_cfg else None
    if foam_root is not None and foam_root.is_dir():
        from .foam_archive import record_directory
        folder = record_directory(foam_result.pk, foam_result.created_at)
        if folder.is_dir() and folder.is_relative_to(foam_root):
            return _safe_resolve(folder), True
        if foam_result.created_at is not None:
            stamp = timezone.localtime(foam_result.created_at).strftime('%Y-%m-%d_%H-%M-%S_%f')
            candidate_dir = foam_root / f'{stamp}_{int(foam_result.pk)}'
            if candidate_dir.is_dir():
                return _safe_resolve(candidate_dir), True
        matched = next((p for p in foam_root.glob(f'*_{int(foam_result.pk)}') if p.is_dir()), None)
        if matched is not None:
            return _safe_resolve(matched), True
    for candidate_root in [*configured_video_2d_dirs(), Path(settings.BASE_DIR) / '2d_SDK' / 'pic']:
        resolved_root = _safe_resolve(candidate_root)
        if not resolved_root.is_dir():
            continue
        if any(
            (resolved_root / name).is_file()
            for name in (f'{foam_result.pk}_original.png', f'{foam_result.pk}_result.png', f'{foam_result.pk}.json')
        ):
            return resolved_root, False
    return _safe_resolve(Path(settings.BASE_DIR) / '2d_SDK' / 'pic'), False


def resolve_task_primary_storage_path(task, *, rack_result=None, foam_result=None) -> str:
    """Return the primary local filesystem path for a VisionTask row in the history list."""
    try:
        archive_job = task.archive_job
    except VisionArchiveJob.DoesNotExist:
        archive_job = None

    if task.task_type == 'RACK_LOCATING' or rack_result is not None or archive_job is not None:
        package_dir, _ = _find_3d_history_package_dir(task, rack_result, archive_job)
        if package_dir is not None:
            return str(package_dir)
        if archive_job is not None and isinstance(archive_job.payload, dict) and archive_job.payload.get('directory'):
            return str(_safe_resolve(Path(archive_job.payload['directory'])))
        return ''

    if foam_result is not None:
        folder, is_dedicated = _find_2d_foam_result_dir(foam_result)
        if folder is not None and (is_dedicated or any(
            (folder / name).is_file()
            for name in (f'{foam_result.pk}_original.png', f'{foam_result.pk}_result.png', f'{foam_result.pk}.json')
        )):
            return str(folder)
    return ''


def collect_video_raw_data_paths(video_path: Path, meta_path: Path) -> list[dict[str, Any]]:
    """Collect local raw-data paths for a 2D recorded video detail page."""
    resolved_video = _safe_resolve(video_path)
    resolved_meta = _safe_resolve(meta_path)
    resolved_dir = _safe_resolve(resolved_video.parent)
    video_exists = resolved_video.is_file() and not resolved_video.is_symlink()
    meta_exists = resolved_meta.is_file() and not resolved_meta.is_symlink()

    entries = [
        {
            'label': '原始视频目录',
            'path': str(resolved_dir),
            'exists': resolved_dir.is_dir(),
            'is_dir': True,
            'note': '存放 2D 触发录像与元数据文件',
        },
        {
            'label': '原始视频文件',
            'path': str(resolved_video),
            'exists': video_exists,
            'is_dir': False,
            'note': '' if video_exists else '视频文件未生成或已超过 48 小时自动清理',
        },
    ]
    if meta_exists:
        entries.append({
            'label': '记录元数据 (.json)',
            'path': str(resolved_meta),
            'exists': True,
            'is_dir': False,
            'note': '',
        })
    return entries
