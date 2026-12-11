"""Durable, bounded archive outbox. One cross-process worker, no cloud arrays queued."""
import os
import shutil
import logging
import sqlite3
import threading
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace
from django.conf import settings
from django.db import transaction, close_old_connections
from django.db.models import Q
from django.utils import timezone
from .models import VisionArchiveJob, VisionTask

logger = logging.getLogger(__name__)
_guard = threading.Lock()
_worker = None
_wake = threading.Event()
_stop = threading.Event()


def reserve(task):
    with transaction.atomic():
        # Acquire SQLite write ownership before counting slots.
        VisionTask.objects.filter(pk=task.pk).update(updated_at=timezone.now())
        limit = max(1, int(getattr(settings, 'VISION_ARCHIVE_QUEUE_LIMIT', 20)))
        if VisionArchiveJob.objects.exclude(status='DONE').count() >= limit:
            raise ValueError('3D历史归档队列已满，请处理归档故障后重新触发')
        return VisionArchiveJob.objects.create(task=task)


def prepare(task, recipe, captured, metadata):
    from .offline_data_service import OfflineDataPackageService as Service
    from .recipe_paths import default_history_3d_dir, resolve_history_3d_dir
    root = Path(settings.MEDIA_ROOT).resolve()
    source = (root / captured['pointcloud_token']).resolve()
    if not source.is_relative_to(root) or not source.is_file():
        raise ValueError('归档源点云不存在或超出数据目录')
    snapshot = Service._recipe_metadata(recipe)
    recipe_pk = getattr(recipe, 'pk', None)
    raw_roi = getattr(recipe, 'roi_config', None)
    roi_config = raw_roi if isinstance(raw_roi, dict) else {}
    snapshot.update(id=recipe_pk, pk=recipe_pk, roi_config=roi_config)
    image = source.with_name(source.stem + '_image2d.png')
    try:
        history_dir = resolve_history_3d_dir(recipe, create=True)
    except ValueError:
        history_dir = default_history_3d_dir()
        history_dir.mkdir(parents=True, exist_ok=True)
    from .rack_robot_points import workspace_context
    from .offline_data_views import _hand_eye_matrix, _robot_pose_matrix
    try:
        context = workspace_context(recipe)
        hand_eye = context['T_flange_camera']
        robot_pose = context['T_base_flange']
    except Exception:
        hand_eye = _hand_eye_matrix(recipe).tolist()
        robot_pose = _robot_pose_matrix(recipe).tolist()
    raw_layer = getattr(recipe, 'layer_no', None)
    layer = int(raw_layer) if isinstance(raw_layer, int) and not isinstance(raw_layer, bool) and raw_layer >= 1 else 1
    payload = Service._json_safe(dict(source=str(source), image=str(image) if image.is_file() else None,
        preview=None, recipe=snapshot, directory=str(history_dir),
        hand_eye=hand_eye, robot_pose=robot_pose,
        layer=layer, metadata=metadata or {}, result={}))
    # Persist canonical references first; a crash while pinning is recoverable.
    VisionArchiveJob.objects.filter(task=task, status='WAITING').update(payload=payload)
    import param_storage
    spool = param_storage.runtime_data_dir(settings.DATA_DIR) / '.3d-archive-spool' / str(task.pk)
    spool.mkdir(parents=True, exist_ok=True)
    def pin(path, name):
        target = spool / name
        if not target.exists():
            try:
                os.link(path, target)
            except OSError:
                temporary = spool / (name + '.tmp')
                shutil.copyfile(path, temporary)
                os.replace(temporary, target)
        return str(target)
    payload['source'] = pin(source, 'pointcloud.npy')
    payload['image'] = pin(image, 'image2d.png') if image.is_file() else None
    from urllib.parse import urlsplit, unquote
    prefix = urlsplit(settings.MEDIA_URL).path
    parsed = urlsplit(captured.get('pointcloud_preview_url', ''))
    preview = (root / unquote(parsed.path[len(prefix):])).resolve() if parsed.path.startswith(prefix) else None
    if preview and preview.is_relative_to(root) and preview.is_file() and not parsed.netloc:
        payload['preview'] = pin(preview, 'preview.jpg')
    VisionArchiveJob.objects.filter(task=task, status='WAITING').update(payload=payload)


def enqueue(task, result):
    from .offline_data_service import OfflineDataPackageService as Service
    with transaction.atomic():
        job = VisionArchiveJob.objects.get(task=task)
        if job.status != 'WAITING':
            return
        job.payload = {**job.payload, 'result': Service._json_safe(result)}
        context = (result.get('robot_result') or {}).get('context')
        if context:
            job.payload.update(hand_eye=context['T_flange_camera'], robot_pose=context['T_base_flange'])
        job.status = 'PENDING'
        job.save(update_fields=['payload', 'status', 'updated_at'])
        transaction.on_commit(start_worker)


def abandon_empty(task):
    VisionArchiveJob.objects.filter(task=task, status='WAITING', payload={}).delete()


def run_one():
    # OS releases this SQLite lock if a process exits. A live slow archive is
    # never stolen by another worker, unlike a fixed-time lease.
    import param_storage
    lock_path = param_storage.runtime_data_dir(settings.DATA_DIR) / '.3d-archive-worker.sqlite3'
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(lock_path, timeout=0.1)) as lock:
        try:
            lock.execute('BEGIN IMMEDIATE')
        except sqlite3.OperationalError:
            return False
        now = timezone.now()
        jobs = VisionArchiveJob.objects.select_related('task')
        # Reconcile interrupted prepared work without losing its source reference.
        for waiting in jobs.filter(status='WAITING'):
            from .task_lifecycle import expire
            expire(waiting.task)
            if waiting.task.status == 'RUNNING':
                continue
            if not waiting.payload:
                waiting.delete()
                continue
            waiting_payload = {**waiting.payload, 'result': {'task_id': waiting.task_id, 'is_success': False,
                'error_message': waiting.task.error_message or '任务中断'}}
            VisionArchiveJob.objects.filter(pk=waiting.pk, status='WAITING').update(
                payload=waiting_payload, status='PENDING', updated_at=timezone.now())
        job = jobs.filter(status__in=['PENDING','RUNNING']).filter(
            Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now)).order_by('id').first()
        if job is None:
            return False
        job.status = 'RUNNING'
        job.attempts += 1
        job.save(update_fields=['status','attempts','updated_at'])
        started = perf_counter()
        try:
            from .offline_data_service import OfflineDataPackageService
            import numpy as np
            p = job.payload
            recipe = SimpleNamespace(**p['recipe'])
            service = OfflineDataPackageService(p['directory'], history=True, recipe_id=recipe.pk)
            stamp = timezone.localtime(job.task.started_at or job.task.created_at).strftime('%Y-%m-%d_%H-%M-%S_%f')
            destination = service.base_dir / f'{stamp}_{job.task_id}'
            # Publication may have completed just before a process crash.
            if not all((destination / name).is_file() for name in service.REQUIRED_FILES + ('result.json',)):
                cloud = np.load(p['source'], allow_pickle=False)
                service.create_package(cloud, p['hand_eye'], p['robot_pose'], recipe.roi_config, recipe,
                    p['layer'], {**p['metadata'].get('camera', {}), 'source': p['metadata'].get('source','unknown')}, result=p['result'],
                    image_2d_path=p.get('image'), history_task=job.task,
                    pointcloud_path=p['source'], preview_path=p.get('preview'), include_ply=True)
            elif not (destination / 'pointcloud.ply').is_file() and (destination / 'pointcloud.npy').is_file():
                service.convert_npy_to_ply(destination / 'pointcloud.npy', destination / 'pointcloud.ply')
            job.status, job.package_path, job.error_message = 'DONE', str(destination), ''
        except Exception as exc:
            job.error_message = str(exc)
            job.status = 'FAILED' if job.attempts >= 3 else 'PENDING'
            job.next_attempt_at = timezone.now() + timedelta(seconds=min(60, 5 * job.attempts))
            logger.exception('3D archive failed task=%s attempt=%s',job.task_id,job.attempts)
            from apps.devices.listener_logs import event
            event('3d', str(exc), '保存历史归档', '归档失败；视觉结果与PLC反馈不变',
                  level='ERROR', event_code='vision.archive_failed', task_id=job.task_id)
        job.elapsed_ms = round((perf_counter()-started)*1000, 2)
        job.save(update_fields=['status','package_path','error_message','next_attempt_at','elapsed_ms','updated_at'])
        if job.status == 'DONE':
            # Only remove owned pinned inputs after durable completion.
            import param_storage
            spool = param_storage.runtime_data_dir(settings.DATA_DIR) / '.3d-archive-spool' / str(job.task_id)
            for name in ('pointcloud.npy','image2d.png','preview.jpg'):
                (spool / name).unlink(missing_ok=True)
            if spool.is_dir():
                try:
                    spool.rmdir()
                except OSError:
                    logger.warning('Archive spool contains temporary files: %s', spool)
        from apps.devices.listener_logs import event
        event('3d', '归档工作线程完成一次处理', '记录归档耗时', job.status,
              event_code='vision.archive_timing', task_id=job.task_id, elapsed_ms=job.elapsed_ms)
        logger.info('3D archive task=%s status=%s elapsed_ms=%s', job.task_id,job.status,job.elapsed_ms)
        return True


def start_worker():
    global _worker
    if not getattr(settings, 'VISION_ARCHIVE_WORKER_ENABLED', True):
        return
    with _guard:
        _stop.clear()
        _wake.set()
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_loop, name='3d-history-archive', daemon=True)
            _worker.start()


def stop_worker(timeout=2.0):
    global _worker
    with _guard:
        _stop.set()
        _wake.set()
        worker = _worker
    if worker is not None and worker.is_alive():
        worker.join(timeout=timeout)
    with _guard:
        if _worker is worker and (worker is None or not worker.is_alive()):
            _worker = None


def _loop():
    while not _stop.is_set():
        _wake.clear()
        try:
            close_old_connections()
            if run_one():
                continue
        except Exception:
            if _stop.is_set():
                break
            logger.exception('3D archive worker failed; retrying')
        finally:
            close_old_connections()
        _wake.wait(5)
