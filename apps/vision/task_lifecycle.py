"""Durable fences for automatic 3D work; workers never perform PLC I/O."""
from datetime import timedelta
from django.conf import settings
from django.utils import timezone
from .models import VisionTask


class TaskExpired(RuntimeError):
    pass


def active(task):
    return VisionTask.objects.filter(pk=task.pk, status='RUNNING', deadline_at__gt=timezone.now())


def fail(task, message):
    changed = VisionTask.objects.filter(pk=task.pk, status='RUNNING').update(
        status='FAILED', error_message=str(message), finished_at=timezone.now(), updated_at=timezone.now())

    if changed:
        from apps.devices.listener_logs import event
        event('3d', str(message), '结束任务', '失败，禁止有效补偿回写', level='ERROR',
              event_code='vision.failed', task_id=task.pk, job_id=task.job_id)


def check(task):
    if not active(task).exists():
        fail(task, '3D 任务超过整体时限，已禁止迟到结果回写')
        raise TaskExpired('3D 任务已超时或中断，丢弃迟到结果')


def stage(task, name):
    check(task)
    if not active(task).update(stage=name, stage_started_at=timezone.now(), updated_at=timezone.now()):
        raise TaskExpired('3D 任务已结束')
    from apps.devices.listener_logs import event
    event('3d', '任务阶段变化', name, '执行中', event_code='vision.stage', task_id=task.pk, job_id=task.job_id)


def new_task(job_id):
    now = timezone.now()
    seconds = max(1, float(getattr(settings, 'VISION_3D_TIMEOUT_SECONDS', 120)))
    return VisionTask.objects.create(task_type='RACK_LOCATING', status='RUNNING', is_production=True,
        started_at=now, job_id=job_id, stage='QUEUED', stage_started_at=now,
        deadline_at=now + timedelta(seconds=seconds))


def expire(task):
    if task.status != 'RUNNING':
        return
    limits = getattr(settings, 'VISION_3D_STAGE_TIMEOUTS', {'QUEUED': 30, 'CAPTURING': 75, 'CALCULATING': 60})
    now = timezone.now()
    limit = limits.get(task.stage)
    if (task.deadline_at and now >= task.deadline_at) or (limit and task.stage_started_at and
            (now-task.stage_started_at).total_seconds() >= float(limit)):
        fail(task, f'3D 任务超时，阶段 {task.stage}；禁止迟到结果回写')
        task.refresh_from_db()


def plc_feedback(job_id, status, error=''):
    if job_id:
        VisionTask.objects.filter(job_id=job_id).update(plc_status=status, plc_error=error,
            plc_finished_at=None if status == 'WRITING' else timezone.now())
