from django.apps import AppConfig


def _configure_sqlite_connection(sender, connection, **kwargs):
    if connection.vendor != 'sqlite':
        return
    name = str(connection.settings_dict.get('NAME') or '')
    if name == ':memory:' or name.startswith('file:memorydb'):
        return
    try:
        with connection.cursor() as cursor:
            cursor.execute('PRAGMA journal_mode=WAL;')
            cursor.execute('PRAGMA synchronous=NORMAL;')
            cursor.execute('PRAGMA busy_timeout=30000;')
    except Exception:
        pass


class CoreConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.core'
    verbose_name = '核心基础'

    def ready(self):
        from django.db.backends.signals import connection_created
        connection_created.connect(_configure_sqlite_connection, dispatch_uid='automatic_order_sqlite_wal')
