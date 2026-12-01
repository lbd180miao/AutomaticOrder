from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.db.models.deletion import ProtectedError
from .models import VisionTask, VisionArchiveJob

@receiver(pre_delete, sender=VisionTask)
def protect_archive(sender, instance, **kwargs):
    if VisionArchiveJob.objects.filter(task_id=instance.pk).exclude(status='DONE').exists():
        raise ProtectedError('历史归档尚未完成，请先处理归档任务再删除视觉记录', [instance])
