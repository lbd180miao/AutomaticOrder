"""Repair only records with matching persisted interruption evidence."""
import json
from django.core.management.base import BaseCommand
from django.db import transaction
from apps.vision.models import VisionTask
from apps.devices.models import PLCListenerLog

class Command(BaseCommand):
    help = '按同一 job_id 的中断日志修复遗留3D任务；默认只预览'
    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')
    def handle(self, *args, **options):
        for log in PLCListenerLog.objects.filter(event_code='vision.capture_started').order_by('id').iterator():
            ctx = log.context or {}
            task_id, job_id = ctx.get('task_id'), ctx.get('job_id')
            if not task_id or not job_id:
                continue
            task = VisionTask.objects.filter(pk=task_id, task_type='RACK_LOCATING', status='RUNNING').first()
            if not task:
                continue
            evidence = None
            for item in PLCListenerLog.objects.filter(category='3d', created_at__gte=log.created_at,
                    cause='后台 3D 任务已中断，请重新触发').order_by('created_at'):
                if (item.context or {}).get('job_id') == job_id:
                    evidence = item
                    break
            if not evidence:
                continue
            message = f'后台3D任务中断；依据监听日志 #{evidence.pk}，job_id={job_id}'
            self.stdout.write(f'Task #{task_id}: {message}; finished_at={evidence.created_at}; apply={options["apply"]}')
            if options['apply']:
                with transaction.atomic():
                    VisionTask.objects.filter(pk=task_id, status='RUNNING').update(status='FAILED',
                        job_id=job_id, stage='INTERRUPTED', finished_at=evidence.created_at, error_message=message)
