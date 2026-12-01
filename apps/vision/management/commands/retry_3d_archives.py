from django.core.management.base import BaseCommand
from apps.vision.models import VisionArchiveJob
from apps.vision.archive_queue import run_one

class Command(BaseCommand):
    help = '重试失败3D归档，默认仅列出；--apply 重置并处理当前可执行任务'
    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')
    def handle(self, *args, **options):
        jobs = VisionArchiveJob.objects.filter(status='FAILED')
        for job in jobs:
            self.stdout.write(f'{job.task_id}: {job.error_message}')
        if options['apply']:
            jobs.update(status='PENDING', attempts=0, next_attempt_at=None)
            while run_one():
                pass
