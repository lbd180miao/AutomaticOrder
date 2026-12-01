from django.apps import AppConfig


class VisionConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.vision'
    verbose_name = '视觉检测'

    def ready(self):
        from . import archive_signals  # noqa: F401
