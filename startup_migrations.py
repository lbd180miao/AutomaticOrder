"""Apply pending Django migrations before the web server starts.

Field upgrades start a new build against an existing data directory
(使用原数据启动.cmd). Without this step the new code queries columns the old
database lacks (e.g. ``no such column: vision_visiontask.plc_status``).
"""
import logging
import sqlite3
from datetime import datetime
from pathlib import Path

logger = logging.getLogger('startup_migrations')


def pending_migrations(connection=None):
    from django.db import connection as default_connection
    from django.db.migrations.executor import MigrationExecutor
    executor = MigrationExecutor(connection or default_connection)
    targets = executor.loader.graph.leaf_nodes()
    return [migration for migration, _ in executor.migration_plan(targets)]


def _backup_sqlite(database_path):
    source_path = Path(database_path)
    if not source_path.is_file() or source_path.stat().st_size == 0:
        return None
    backup_dir = source_path.parent / 'backups'
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    target = backup_dir / f'before-auto-migrate-{stamp}.sqlite3'
    source = sqlite3.connect(str(source_path))
    try:
        destination = sqlite3.connect(str(target))
        try:
            source.backup(destination)
        finally:
            destination.close()
    finally:
        source.close()
    return target


def apply_pending_migrations():
    """Back up the SQLite database, then migrate. Returns applied names."""
    from django.conf import settings
    from django.core.management import call_command
    from django.db import connection
    plan = pending_migrations(connection)
    if not plan:
        return []
    names = [f'{m.app_label}.{m.name}' for m in plan]
    backup = None
    if connection.vendor == 'sqlite':
        backup = _backup_sqlite(settings.DATABASES['default']['NAME'])
    message = f'Applying {len(names)} pending migration(s): {", ".join(names)}; backup={backup}'
    logger.warning(message)
    print(f'AutomaticOrder: {message}', flush=True)
    call_command('migrate', interactive=False, verbosity=1)
    connection.close()
    return names
