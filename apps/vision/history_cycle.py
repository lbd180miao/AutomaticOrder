"""Publish and expire filesystem history archives and intermediate 3D caches under a shared lock."""
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import threading
import time
from contextlib import contextmanager
from contextlib import closing

from django.conf import settings

INTERVAL = 2 * 24 * 60 * 60
CACHE_SWEEP_INTERVAL = 60 * 60
DEFAULT_CACHE_RETENTION_SECONDS = INTERVAL
_WORKBENCH_FILE_RE = re.compile(
    r'^(?:rack_workbench|imported)(?:_preview)?_[0-9_]+'
    r'(?:_image2d\.png|\.units\.json|\.(?:npy|png|jpg|jpeg))$',
    re.IGNORECASE,
)
_RVC_CAPTURE_FILE_RE = re.compile(
    r'^(?:pointcloud_[0-9_]+\.(?:npy|ply)|image2d_[0-9_]+\.png)$',
    re.IGNORECASE,
)
logger = logging.getLogger(__name__)
_timer_lock = threading.Lock()
_timer_thread = None
_timer_stop = threading.Event()


def _is_reparse_point(path: Path) -> bool:
    try:
        return bool(getattr(path.lstat(), 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    except OSError:
        return True


def _cache_retention_seconds(max_age_seconds=None) -> float:
    if max_age_seconds is not None:
        return float(max_age_seconds)
    hours = getattr(settings, 'VISION_CACHE_RETENTION_HOURS', None)
    if hours is None:
        return float(DEFAULT_CACHE_RETENTION_SECONDS)
    return float(hours) * 3600.0


def _resolve_media_root(media_root=None) -> Path:
    if media_root is not None:
        return Path(media_root).resolve()
    media = Path(settings.MEDIA_ROOT).resolve()
    if os.environ.get('DJANGO_MEDIA_ROOT'):
        return media
    data = Path(settings.DATA_DIR).resolve()
    base = Path(settings.BASE_DIR).resolve()
    if data != base and media == (base / 'media').resolve():
        return (data / 'media').resolve()
    return media


def _resolve_rvc_captures_dir(media_root: Path, rvc_output_dir=None) -> Path:
    if rvc_output_dir is not None:
        return Path(rvc_output_dir).resolve()
    env_override = os.environ.get('RVC_CAMERA_OUTPUT_DIR')
    if env_override:
        return Path(env_override).resolve()
    cfg = (getattr(settings, 'AUTOMATIC_ORDER', None) or {}).get('RVC_CAMERA') or {}
    configured = cfg.get('OUTPUT_DIR')
    default_dir = (media_root / 'rvc_captures').resolve()
    if configured:
        configured_path = Path(configured).resolve()
        base_default = (Path(settings.BASE_DIR).resolve() / 'media' / 'rvc_captures').resolve()
        data_default = (Path(settings.DATA_DIR).resolve() / 'media' / 'rvc_captures').resolve()
        if configured_path not in {base_default, data_default}:
            return configured_path
    return default_dir


def _norm_key(value: str) -> str:
    return str(value or '').strip().replace('\\', '/').lstrip('/').lower()


def _family_keys(path_str: str) -> set[str]:
    norm = _norm_key(path_str)
    if not norm:
        return set()
    keys = {norm}
    base = None
    if norm.endswith('_image2d.png'):
        base = norm[:-12]
    elif norm.endswith('.units.json'):
        base = norm[:-11]
    elif norm.endswith('.npy'):
        base = norm[:-4]
    if base:
        keys.update((f'{base}.npy', f'{base}.units.json', f'{base}_image2d.png'))
    return keys


def _add_protected_path(target: set[str], raw_value, media_root: Path) -> None:
    raw = str(raw_value or '').strip()
    if not raw:
        return
    target.update(_family_keys(raw))
    try:
        candidate = Path(raw)
        if candidate.is_absolute():
            resolved = candidate.resolve()
            target.update(_family_keys(resolved.as_posix()))
            if resolved.is_relative_to(media_root):
                target.update(_family_keys(resolved.relative_to(media_root).as_posix()))
        else:
            resolved = (media_root / raw).resolve()
            if resolved.is_relative_to(media_root):
                target.update(_family_keys(resolved.as_posix()))
                target.update(_family_keys(resolved.relative_to(media_root).as_posix()))
    except (OSError, ValueError):
        pass


def _load_protected_references(media_root: Path):
    """Collect recipe/calibration and active/pending-archive path references.

    Returns ``None`` on database error so cleanup fails closed rather than
    risking deletion of referenced templates or in-flight archives.
    """
    try:
        from .models import (
            CalibrationProfile,
            RackLocationRecipe,
            RackLocationResult,
            VisionArchiveJob,
            VisionImage,
            VisionRecipe,
            VisionTask,
        )

        protected_config = json.dumps(
            [
                list(model.objects.values())
                for model in (VisionRecipe, RackLocationRecipe, CalibrationProfile)
            ],
            default=str,
            ensure_ascii=False,
        ).replace('\\\\', '/').replace('\\', '/').lower()

        protected_keys: set[str] = set()
        active_task_ids = set(
            VisionTask.objects.filter(status='RUNNING').values_list('pk', flat=True)
        )
        for job in VisionArchiveJob.objects.exclude(status='DONE').only('task_id', 'payload'):
            active_task_ids.add(job.task_id)
            payload = job.payload if isinstance(job.payload, dict) else {}
            for key in ('source', 'image', 'preview'):
                _add_protected_path(protected_keys, payload.get(key), media_root)

        if active_task_ids:
            for raw_path, img_path in RackLocationResult.objects.filter(
                vision_task_id__in=active_task_ids
            ).values_list('raw_data_path', 'result_image_path'):
                _add_protected_path(protected_keys, raw_path, media_root)
                _add_protected_path(protected_keys, img_path, media_root)
            for file_name in VisionImage.objects.filter(
                vision_task_id__in=active_task_ids
            ).values_list('file', flat=True):
                _add_protected_path(protected_keys, file_name, media_root)
        return protected_config, protected_keys
    except Exception:
        logger.warning('无法读取配方或归档引用，跳过本次 3D 中间缓存清理', exc_info=True)
        return None


def _is_protected(
    resolved: Path,
    media_root: Path,
    protected_config: str,
    protected_keys: set[str],
) -> bool:
    candidates = _family_keys(resolved.as_posix())
    if resolved.is_relative_to(media_root):
        candidates.update(_family_keys(resolved.relative_to(media_root).as_posix()))
    for key in candidates:
        if key in protected_keys or key in protected_config:
            return True
    return False


def _iter_safe_files(root: Path):
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = list(current.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_symlink() or _is_reparse_point(entry):
                continue
            try:
                if entry.is_dir():
                    stack.append(entry)
                elif entry.is_file():
                    yield entry
            except OSError:
                continue


def _prune_empty_dirs(root: Path) -> None:
    dirs = []
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = list(current.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_symlink() or _is_reparse_point(entry):
                continue
            try:
                if entry.is_dir():
                    dirs.append(entry)
                    stack.append(entry)
            except OSError:
                continue
    for folder in sorted(dirs, key=lambda item: len(item.parts), reverse=True):
        try:
            folder.rmdir()
        except OSError:
            pass


def cleanup_intermediate_caches(
    now=None,
    *,
    max_age_seconds=None,
    media_root=None,
    rvc_output_dir=None,
) -> int:
    """Expire old intermediate 3D cache files while protecting recipes and active archives."""
    retention = _cache_retention_seconds(max_age_seconds)
    if retention <= 0:
        return 0
    cutoff = (time.time() if now is None else float(now)) - retention
    resolved_media = _resolve_media_root(media_root)
    workbench_dir = (resolved_media / 'vision' / 'rack_workbench').resolve()
    rvc_dir = _resolve_rvc_captures_dir(resolved_media, rvc_output_dir)

    targets = []
    for root, pattern in (
        (workbench_dir, _WORKBENCH_FILE_RE),
        (rvc_dir, _RVC_CAPTURE_FILE_RE),
    ):
        if root.exists() and root.is_dir() and not root.is_symlink() and not _is_reparse_point(root):
            targets.append((root, pattern))
    if not targets:
        return 0

    protected = _load_protected_references(resolved_media)
    if protected is None:
        return 0
    protected_config, protected_keys = protected

    removed = 0
    for root, pattern in targets:
        for entry in _iter_safe_files(root):
            if not pattern.fullmatch(entry.name):
                continue
            try:
                resolved = entry.resolve()
                if not resolved.is_relative_to(root):
                    continue
                if entry.stat().st_mtime >= cutoff:
                    continue
            except OSError:
                continue
            if _is_protected(resolved, resolved_media, protected_config, protected_keys):
                continue
            try:
                entry.unlink()
                removed += 1
            except FileNotFoundError:
                pass
            except OSError:
                logger.debug('跳过无法删除的 3D 缓存文件：%s', entry, exc_info=True)
        _prune_empty_dirs(root)

    if removed:
        logger.info(
            '3D 中间缓存清理完成：removed=%s, retention_hours=%.1f',
            removed,
            retention / 3600.0,
        )
    return removed


@contextmanager
def locked_state():
    import param_storage
    runtime_dir = param_storage.runtime_data_dir(settings.DATA_DIR)
    runtime_dir.mkdir(parents=True, exist_ok=True)
    path = runtime_dir / '.vision-history-cycle.sqlite3'
    with closing(sqlite3.connect(path, timeout=120)) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA busy_timeout=120000')
        with db:
            db.execute('BEGIN IMMEDIATE')
            yield db


def publish(staging, destination):
    with locked_state():
        os.replace(staging, destination)


def clean_if_due(now=None):
    now = time.time() if now is None else now
    cache_sweep_due = False
    with locked_state() as db:
        db.execute('CREATE TABLE IF NOT EXISTS cycle (id INTEGER PRIMARY KEY, started REAL NOT NULL)')
        row = db.execute('SELECT started FROM cycle WHERE id=1').fetchone()
        cache_row = db.execute('SELECT started FROM cycle WHERE id=2').fetchone()
        if cache_row is None or now >= cache_row[0] + CACHE_SWEEP_INTERVAL:
            cache_sweep_due = True
            db.execute('INSERT OR REPLACE INTO cycle VALUES (2, ?)', (now,))
        if row and now < row[0] + INTERVAL:
            remaining = row[0] + INTERVAL - now
        else:
            if row:
                for sdk, path in (('2d_SDK', settings.FOAM_HISTORY_PACKAGE_DIR),
                                  ('3d_SDK', Path(settings.DATA_DIR) / '3d_SDK' / 'pic1')):
                    root = Path(path)
                    if root.resolve() != Path(settings.DATA_DIR).resolve() / sdk / 'pic1':
                        raise ValueError(f'无效历史目录：{root}')
                    if not root.exists():
                        continue
                    for entry in root.iterdir():
                        try:
                            if entry.is_symlink():
                                entry.unlink()
                            elif entry.is_dir() and (getattr(entry.lstat(), 'st_file_attributes', 0)
                                                     & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                                entry.rmdir()
                            elif entry.is_dir():
                                shutil.rmtree(entry)
                            else:
                                entry.unlink()
                        except OSError:
                            pass
                from .recipe_paths import HISTORY_PACKAGE_NAME_RE, configured_history_3d_dirs
                for custom_root in configured_history_3d_dirs():
                    try:
                        if not custom_root.is_dir():
                            continue
                        for entry in custom_root.iterdir():
                            if entry.is_symlink() or not entry.is_dir():
                                continue
                            if getattr(entry.lstat(), 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                                continue
                            if HISTORY_PACKAGE_NAME_RE.fullmatch(entry.name) and (entry / 'metadata.json').is_file():
                                shutil.rmtree(entry)
                    except OSError:
                        logger.warning('自定义 3D 历史记录目录清理失败：%s', custom_root, exc_info=True)
            db.execute('INSERT OR REPLACE INTO cycle VALUES (1, ?)', (now,))
            remaining = INTERVAL
    if cache_sweep_due:
        try:
            cleanup_intermediate_caches(now=now)
        except Exception:
            logger.warning('3D 中间缓存清理失败', exc_info=True)
    return remaining


def start_history_timer():
    global _timer_thread, _timer_stop
    with _timer_lock:
        if _timer_thread is not None and _timer_thread.is_alive():
            return
        _timer_stop = threading.Event()
        stop = _timer_stop
        _timer_thread = threading.Thread(target=_history_loop, args=(stop,),
                                         name='vision-history-cleanup', daemon=True)
        _timer_thread.start()


def _history_loop(stop):
    from django.db import close_old_connections
    while not stop.is_set():
        try:
            close_old_connections()
            delay = clean_if_due()
        except Exception:
            logger.exception('视觉历史文件清理失败，稍后重试')
            delay = 60
        finally:
            close_old_connections()
        stop.wait(max(1, min(3600, delay)))


def stop_history_timer():
    with _timer_lock:
        _timer_stop.set()
        thread = _timer_thread
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=5)
