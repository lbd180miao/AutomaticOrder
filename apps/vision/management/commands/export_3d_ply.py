from pathlib import Path
from django.core.management.base import BaseCommand, CommandError
from apps.vision.models import VisionArchiveJob
from apps.vision.offline_data_service import OfflineDataPackageError, OfflineDataPackageService
from apps.vision.history_cycle import locked_state


class Command(BaseCommand):
    help = '将 3D 历史记录或数据包中的 pointcloud.npy 转为 pointcloud.ply（保留 NPY 与 PLY 两种格式）'

    def add_arguments(self, parser):
        parser.add_argument('task_id', nargs='?', type=int, help='已归档的 3D 视觉任务 ID')
        parser.add_argument('--path', type=str, help='点云 NPY 文件、单个数据包目录或包含多个数据包的根目录')
        parser.add_argument('--overwrite', action='store_true', help='覆盖已存在的 pointcloud.ply')

    def handle(self, *args, **options):
        task_id = options.get('task_id')
        target_path = options.get('path')
        overwrite = bool(options.get('overwrite'))
        if task_id is None and not target_path:
            raise CommandError('请提供 task_id 或 --path 参数')

        if target_path:
            source = Path(target_path)
            if not source.exists():
                raise CommandError(f'路径不存在: {source}')
            npy_files = []
            if source.is_file():
                npy_files = [source]
            elif (source / 'pointcloud.npy').is_file():
                npy_files = [source / 'pointcloud.npy']
            else:
                npy_files = sorted(
                    child / 'pointcloud.npy'
                    for child in source.iterdir()
                    if child.is_dir() and (child / 'pointcloud.npy').is_file()
                )
            if not npy_files:
                raise CommandError(f'未在目录中找到 pointcloud.npy: {source}')
            for npy_file in npy_files:
                try:
                    info = OfflineDataPackageService.convert_npy_to_ply(npy_file, overwrite=overwrite)
                except (OfflineDataPackageError, OSError, ValueError) as exc:
                    raise CommandError(f'转换失败 ({npy_file}): {exc}') from exc
                self.stdout.write(info['ply_path'])
            return

        job = VisionArchiveJob.objects.filter(task_id=task_id, status='DONE').first()
        if not job:
            raise CommandError('任务尚未完成归档')
        root = Path(job.package_path)
        with locked_state():
            npy_file = root / 'pointcloud.npy'
            if not npy_file.is_file():
                raise CommandError('历史点云已过保留期或不存在')
            try:
                info = OfflineDataPackageService.convert_npy_to_ply(
                    npy_file, root / 'pointcloud.ply', overwrite=overwrite,
                )
            except (OfflineDataPackageError, OSError, ValueError) as exc:
                raise CommandError(f'转换失败: {exc}') from exc
            self.stdout.write(info['ply_path'])
