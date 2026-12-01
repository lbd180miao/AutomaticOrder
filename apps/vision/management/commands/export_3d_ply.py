import os
from pathlib import Path
import numpy as np
from django.core.management.base import BaseCommand, CommandError
from apps.vision.models import VisionArchiveJob
from apps.vision.offline_data_service import OfflineDataPackageService
from apps.vision.history_cycle import locked_state

class Command(BaseCommand):
    help = '按需为已归档任务生成PLY，自动定位不生成PLY'
    def add_arguments(self, parser):
        parser.add_argument('task_id', type=int)
    def handle(self, *args, **options):
        job = VisionArchiveJob.objects.filter(task_id=options['task_id'],status='DONE').first()
        if not job:
            raise CommandError('任务尚未完成归档')
        root = Path(job.package_path)
        with locked_state():
            if not (root / 'pointcloud.npy').is_file():
                raise CommandError('历史点云已过保留期或不存在')
            target = root / 'pointcloud.ply'
            if not target.exists():
                cloud = np.load(root / 'pointcloud.npy', allow_pickle=False, mmap_mode='r')
                temporary = root / 'pointcloud.ply.tmp'
                OfflineDataPackageService._write_ply(temporary, cloud)
                os.replace(temporary, target)
            self.stdout.write(str(target))
