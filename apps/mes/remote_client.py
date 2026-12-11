"""Durable AGV outbox. Only the transport worker accesses the gateway."""
import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import requests
from django.conf import settings

from .client import MesClient

_wake = threading.Event()
_lock = threading.Lock()
_started = False
_schema_lock = threading.Lock()
_schema_initialized_paths = set()


class RemotePending(Exception):
    """Yield the PLC scan while a durable MES request is in flight."""


def config():
    return json.loads((Path(settings.DATA_DIR) / 'agv_gateway.json').read_text(encoding='utf-8-sig'))


@contextmanager
def database():
    import param_storage
    runtime_dir = param_storage.runtime_data_dir(settings.DATA_DIR)
    runtime_dir.mkdir(parents=True, exist_ok=True)
    db_path = (runtime_dir / 'mes_outbox.sqlite3').resolve()
    connection = sqlite3.connect(db_path, timeout=20)
    connection.row_factory = sqlite3.Row
    connection.execute('PRAGMA busy_timeout=20000')
    path_key = str(db_path)
    if path_key not in _schema_initialized_paths or not db_path.is_file():
        with _schema_lock:
            if path_key not in _schema_initialized_paths or not db_path.is_file():
                connection.execute('PRAGMA journal_mode=WAL')
                connection.execute('''CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY, business_key TEXT UNIQUE, action TEXT, payload TEXT,
                    state TEXT, result TEXT, error TEXT, created REAL, updated REAL)''')
                connection.execute('''CREATE TABLE IF NOT EXISTS communication_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, direction TEXT,
                    kind TEXT, data TEXT, created REAL)''')
                connection.execute('CREATE INDEX IF NOT EXISTS communication_task_idx ON communication_events(task_id)')
                connection.execute('CREATE TABLE IF NOT EXISTS task_traces (task_id TEXT PRIMARY KEY, trace_id TEXT NOT NULL)')
                connection.execute('''CREATE TABLE IF NOT EXISTS response_receipts (
                    task_id TEXT PRIMARY KEY, body TEXT NOT NULL)''')
                connection.commit()
                _schema_initialized_paths.add(path_key)
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def rows():
    with database() as db:
        return [dict(row) for row in db.execute('SELECT * FROM tasks ORDER BY created DESC LIMIT 100')]


def _transport_error_key(text):
    raw = str(text or '').strip()
    if not raw:
        return ''
    lower = raw.lower()
    if any(token in lower for token in (
        'timed out', 'timeout', 'remotedisconnected', 'connection aborted',
        'connectionreseterror', 'connection refused', 'connectionerror',
        'failed to establish a new connection', 'max retries exceeded',
        'newconnectionerror', 'name or service not known', 'getaddrinfo',
        'broken pipe', 'offline', '10054', '10061', '10060',
    )):
        return 'network_unreachable'
    return raw


def _transport_error_changed(previous, current):
    prev_key = _transport_error_key(previous)
    curr_key = _transport_error_key(current)
    if not curr_key:
        return False
    return prev_key != curr_key


def log_event(db, task_id, kind, data):
    trace = db.execute('SELECT trace_id FROM task_traces WHERE task_id=?', (task_id,)).fetchone()
    data = {**data, 'trace_id': trace['trace_id'] if trace else task_id, 'event_code': 'mes.' + kind}
    outcome = data.get('result') if isinstance(data.get('result'), dict) else {}
    data['level'] = ('WARN' if data.get('state') in ('unknown', 'waiting_manual') else
                     'ERROR' if kind == 'transport_error' or data.get('state') == 'failed' or outcome.get('success') is False else 'INFO')
    db.execute('INSERT INTO communication_events (task_id,direction,kind,data,created) VALUES (?,?,?,?,?)',
               (task_id, 'AGV 本机', kind, json.dumps(data, ensure_ascii=False), time.time()))


def task_detail(task_id):
    with database() as db:
        row = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
        events = [dict(item) for item in db.execute(
            'SELECT task_id,direction,kind,data,created FROM communication_events WHERE task_id=? ORDER BY id',
            (task_id,))]
    for item in events:
        item['data'] = json.loads(item['data'])
    task = dict(row) if row else None
    if task:
        task['payload'] = json.loads(task['payload'])
        task['result'] = json.loads(task['result'])
    return task, events


def health():
    cfg = config()
    started = time.monotonic()
    with requests.Session() as session:
        session.trust_env = False
        response = session.get(cfg['gateway_url'].rstrip('/') + '/api/health',
                               headers={'Authorization': 'Bearer ' + cfg['token']}, timeout=(3, 5))
        response.raise_for_status()
        result = response.json()
    if result.get('role') != 'mes_gateway' or result.get('version') != 1:
        raise ValueError('网关角色或接口版本不兼容')
    return {**result, 'elapsed_ms': round((time.monotonic() - started) * 1000)}


def submit(action, payload, business_key=None):
    from apps.devices.log_context import current_trace, new_trace
    start_worker()
    task_id = str(uuid.uuid4())
    now = time.time()
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        if business_key:
            row = db.execute('SELECT id FROM tasks WHERE business_key=?', (business_key,)).fetchone()
            if row:
                return row['id']
        db.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?)',
                   (task_id, business_key, action, json.dumps(payload, ensure_ascii=False),
                    'pending', '{}', '', now, now))
        db.execute('INSERT INTO task_traces VALUES (?,?)', (task_id, current_trace() or new_trace()))
        log_event(db, task_id, 'queued', {'action': action, 'payload': payload})
    _wake.set()
    return task_id


def result(task_id):
    with database() as db:
        row = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
        if not row:
            raise ValueError('任务不存在')
        trace = db.execute('SELECT trace_id FROM task_traces WHERE task_id=?', (task_id,)).fetchone()
    data = json.loads(row['result'])
    return {**data, 'trace_id': trace['trace_id'] if trace else task_id, 'success': row['state'] == 'succeeded', 'gateway_request_id': task_id,
            'gateway_state': row['state'],
            'error': data.get('error') or row['error'] or
                     ('' if row['state'] == 'succeeded' else 'MES 任务尚未成功，请查看通信任务状态')}


def deliver_once():
    import logging
    cfg = config()
    with database() as db:
        pending = db.execute(
            "SELECT * FROM tasks WHERE state IN ('pending', 'accepted', 'waiting_manual', 'running') "
            "ORDER BY CASE WHEN state='pending' THEN 0 ELSE 1 END, updated LIMIT 50"
        ).fetchall()
    with requests.Session() as session:
        session.trust_env = False
        session.headers['Authorization'] = 'Bearer ' + cfg['token']
        for task in pending:
            try:
                with database() as db:
                    trace = db.execute('SELECT trace_id FROM task_traces WHERE task_id=?', (task['id'],)).fetchone()
                response = session.post(cfg['gateway_url'].rstrip('/') + '/api/tasks',
                    json={'id': task['id'], 'trace_id': trace['trace_id'] if trace else task['id'],
                          'action': task['action'], 'payload': json.loads(task['payload'])},
                    timeout=(3, 5))
                status_code = getattr(response, 'status_code', None)
                if isinstance(status_code, int) and 400 <= status_code < 500 and status_code not in (401, 403, 408, 429):
                    try:
                        err_body = response.json()
                        err_msg = err_body.get('error') or f'HTTP {response.status_code}'
                    except Exception:
                        err_msg = f'HTTP {response.status_code}'
                    err_result = {'success': False, 'error': err_msg}
                    with database() as db:
                        log_event(db, task['id'], 'gateway_response', {'id': task['id'], 'state': 'failed', 'result': err_result})
                        db.execute('UPDATE tasks SET state=?,result=?,error=?,updated=? WHERE id=?',
                            ('failed', json.dumps(err_result, ensure_ascii=False), err_msg, time.time(), task['id']))
                    try:
                        reconcile(task['id'])
                    except Exception:
                        logging.getLogger(__name__).warning('对账失败 task=%s', task['id'], exc_info=True)
                    continue
                response.raise_for_status()
                body = response.json()
                received_at = time.time()
                if body.get('id') != task['id'] or body.get('state') not in {
                    'accepted', 'waiting_manual', 'running', 'succeeded', 'failed', 'unknown'}:
                    raise ValueError('网关响应格式不正确')
                with database() as db:
                    if task['state'] != body['state'] or json.loads(task['result']) != body.get('result', {}) or task['error']:
                        log_event(db, task['id'], 'gateway_response', body)
                    db.execute('UPDATE tasks SET state=?,result=?,error=?,updated=? WHERE id=?',
                        (body['state'], json.dumps(body.get('result', {}), ensure_ascii=False), '', time.time(), task['id']))
                    if body['state'] in {'succeeded', 'failed', 'unknown'}:
                        receipt = {'id': task['id'], 'state': body['state'],
                                   'result': body.get('result', {}), 'received_at': received_at}
                        db.execute('INSERT OR IGNORE INTO response_receipts VALUES (?,?)',
                                   (task['id'], json.dumps(receipt, ensure_ascii=False)))
                if body['state'] in {'succeeded', 'failed', 'unknown'}:
                    try:
                        reconcile(task['id'])
                    except Exception:
                        logging.getLogger(__name__).warning('对账失败 task=%s', task['id'], exc_info=True)
            except Exception as exc:
                err_text = str(exc)
                with database() as db:
                    if _transport_error_changed(task['error'], err_text):
                        log_event(db, task['id'], 'transport_error', {'error': err_text})
                    db.execute('UPDATE tasks SET error=?,updated=? WHERE id=?', (err_text, time.time(), task['id']))
                break
        # Receipts are committed with the result and retried independently, even
        # after the task is terminal or the AGV process has restarted.
        with database() as db:
            receipts = db.execute('SELECT * FROM response_receipts LIMIT 50').fetchall()
        for receipt in receipts:
            try:
                response = session.post(cfg['gateway_url'].rstrip('/') + '/api/tasks/received',
                                        json=json.loads(receipt['body']), timeout=(3, 5))
                response.raise_for_status()
                answer = response.json()
                if answer.get('success') is not True or answer.get('id') != receipt['task_id']:
                    raise ValueError('接收确认响应格式不正确')
                with database() as db:
                    db.execute('DELETE FROM response_receipts WHERE task_id=?', (receipt['task_id'],))
            except Exception:
                logging.getLogger(__name__).warning('AGV 接收回执发送失败，将自动重试 task=%s', receipt['task_id'])
                break


def reconcile(task_id):
    """Update audit results only; never write a historical result into current PLC bits."""
    from .models import MesRecord
    data = result(task_id)
    for record in MesRecord.objects.filter(success=False, response_payload__gateway_request_id=task_id):
        record.response_payload = data
        record.success = data['success']
        record.error_message = data.get('error', '')
        record.save(update_fields=['response_payload', 'success', 'error_message', 'updated_at'])


def _run():
    import logging
    from django.db import close_old_connections
    while True:
        _wake.clear()
        try:
            close_old_connections()
            deliver_once()
        except Exception:
            logging.getLogger(__name__).exception('MES 网关后台通信异常')
        _wake.wait(2)


def start_worker():
    global _started
    with _lock:
        if not _started:
            threading.Thread(target=_run, daemon=True, name='mes-gateway-transport').start()
            _started = True


class RemoteMesClient(MesClient):
    def _call(self, action, payload):
        # Include the packing cycle in mutation identity: rack codes are reusable.
        key = None
        if action != 'GET_RACK_RECIPE' or getattr(self, 'nonblocking', False):
            from apps.workflow.models import StationCycle
            cycle = StationCycle.objects.filter(rack__rack_code=payload.get('rack_code', '')).order_by('-pk').first()
            cycle_id = getattr(self, 'context_cycle', cycle.pk if cycle else None)
            payload = {**payload, '_packing_cycle': cycle_id}
            if getattr(self, 'context_request', None):
                payload['_input_request'] = self.context_request
            identity = {k: v for k, v in payload.items() if k != 'completed_at'}
            key = json.dumps([cycle_id, action, identity], sort_keys=True, ensure_ascii=False)
        task_id = submit(action, payload, key)
        if getattr(self, 'nonblocking', False):
            data = result(task_id)
            if data['gateway_state'] in {'pending', 'accepted', 'waiting_manual', 'running'}:
                raise RemotePending(task_id)
            return data
        deadline = time.monotonic() + float(config().get('wait_seconds', 45))
        while time.monotonic() < deadline:
            data = result(task_id)
            if data['gateway_state'] in {'succeeded', 'failed', 'unknown'}:
                return data
            time.sleep(0.15)
        return result(task_id)

    def retry_request(self, task_id):
        _wake.set()
        return result(task_id)

    def get_rack_recipe(self, rack_code):
        return self._call('GET_RACK_RECIPE', {'rack_code': rack_code})

    def upload_product_barcode(self, product_code, rack_code):
        return self._call('UPLOAD_PRODUCT_BARCODE', {'product_code': product_code, 'rack_code': rack_code})

    def upload_boxing_result(self, payload):
        return self._call('UPLOAD_BOXING_RESULT', payload)

    def upload_vision_result(self, payload):
        return {'success': False, 'error': 'MES 契约未提供视觉上传接口'}

    def upload_alarm(self, payload):
        return {'success': False, 'error': 'MES 契约未提供报警上传接口'}
