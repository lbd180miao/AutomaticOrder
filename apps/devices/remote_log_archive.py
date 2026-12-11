"""Durable cursor and remote events committed together; never submit business work."""
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from django.conf import settings


@contextmanager
def database():
    import param_storage
    runtime_dir = param_storage.runtime_data_dir(settings.DATA_DIR)
    runtime_dir.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(runtime_dir / 'remote_inspection_logs.sqlite3', timeout=10)
    try:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA busy_timeout=10000')
        db.execute('''CREATE TABLE IF NOT EXISTS communication_events (
            id INTEGER PRIMARY KEY, origin TEXT, remote_id INTEGER, task_id TEXT,
            direction TEXT, kind TEXT, data TEXT, created REAL, UNIQUE(origin,remote_id))''')
        db.execute('CREATE INDEX IF NOT EXISTS remote_events_created ON communication_events(created)')
        with db:
            yield db
    finally:
        db.close()


def sync(call, origin):
    with database() as db:
        cursor = db.execute('SELECT COALESCE(MAX(remote_id),0) FROM communication_events WHERE origin=?', (origin,)).fetchone()[0]
    payload = call('/api/communication/events?after=' + str(cursor))
    events = payload['events']
    with database() as db:
        for row in events:
            remote_id = int(row['id'])
            if remote_id <= cursor:
                raise ValueError('远端日志游标未前进')
            db.execute('''INSERT OR IGNORE INTO communication_events
                (origin,remote_id,task_id,direction,kind,data,created) VALUES (?,?,?,?,?,?,?)''',
                (origin, remote_id, row['task_id'], row['direction'], row['kind'],
                 json.dumps(row['data'], ensure_ascii=False), float(row['created'])))
            cursor = remote_id
    return events, payload.get('has_more', False)
