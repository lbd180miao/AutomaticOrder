"""Read-only business audit: memory PLC and mocked persistence only."""
import os
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'AutomaticOrder.settings')
for key in ('RVC_CAMERA_AUTO_START', 'PLC_LISTENER_AUTO_START', 'FOAM_STREAM_AUTO_START', 'DM_CAMERA_AUTO_CONNECT'):
    os.environ[key] = 'false'
import django
django.setup()
from types import SimpleNamespace
from unittest.mock import Mock, patch
from apps.devices.adapters.plc import PLCAdapter, MemoryPLCTransport
from apps.workflow.station_service import StationWorkflowService
from apps.workflow.models import StationPhase

plc = PLCAdapter(MemoryPLCTransport())
for i in range(5):
    plc.write_point(f'layer_delta_z1_{i}', 12.5)
pending = {'trigger': 'position_trigger', 'data': {'rack_slot': 1},
           'accepted_at': '2026-12-05T00:00:00+08:00', 'feedback_cleared': True}
cycle = SimpleNamespace(pk=1, phase=StationPhase.WAIT_POSITION, save=Mock(),
                        io_state={'listener_inputs': {'vision_rack_slot': 1}, 'listener_queue': [pending]})
service = object.__new__(StationWorkflowService)
service.plc = plc
service._input_samples = []
service._vision_slot_synced = True
service._inputs_initialized = True
service._save_io = Mock()
service._channel_failure = Mock()
service._position_trigger = Mock(side_effect=RuntimeError('vision NG'))
def write(name, value, offset):
    if name == 'layer_delta_z1_2':
        raise ConnectionError('simulated disconnect during NG publication')
    plc.write_point(name, value)
service._write = write
with patch('apps.workflow.plc_inputs.collect_events', return_value=([], [])), \
     patch('apps.workflow.station_service.event'), patch('apps.workflow.station_service.record'):
    service._dispatch(cycle, {})
print('NG write disconnect:', {
    'remaining_jobs': len(cycle.io_state['listener_queue']),
    'Z1': [plc.read_point(f'layer_delta_z1_{i}') for i in range(5)],
    'done': plc.read_point('position_done'),
})

# A transport accepting writes but returning unchanged bytes is not detected on NG.
plc2 = PLCAdapter(MemoryPLCTransport())
service.plc = plc2
cycle.io_state['pending'] = pending
service._write = lambda name, value, offset: plc2.write_point(name, value)
original_write = plc2.transport.write
def drop_z(db, offset, data):
    if not 102 <= offset <= 118:
        original_write(db, offset, data)
with patch.object(plc2.transport, 'write', side_effect=drop_z), \
     patch('apps.workflow.station_service.event'):
    service._write_failure_result(cycle)
print('NG writes silently lost:', {
    'Z1': [plc2.read_point(f'layer_delta_z1_{i}') for i in range(5)],
    'done': plc2.read_point('position_done'),
})

import tempfile
import json
from django.test import override_settings
from apps.mes import remote_client
with tempfile.TemporaryDirectory() as directory, override_settings(DATA_DIR=Path(directory)), \
     patch.object(remote_client, 'start_worker'):
    Path(directory, 'agv_gateway.json').write_text(json.dumps({
        'gateway_url': 'http://mock-gateway', 'token': 'test-only'}))
    task_id = remote_client.submit('UPLOAD_PRODUCT_BARCODE', {}, 'audit-task')
    with remote_client.database() as db:
        db.execute("UPDATE tasks SET state='unknown' WHERE id=?", (task_id,))
    with patch.object(remote_client.requests, 'Session') as session:
        session.return_value.__enter__.return_value.post.return_value.json.return_value = {
            'id': task_id, 'state': 'succeeded', 'result': {'success': True}}
        remote_client.deliver_once()
        remote_client.RemoteMesClient().retry_request(task_id)
        remote_client.deliver_once()
        print('Resolved gateway task stays stale:', {
            'http_calls': session.return_value.__enter__.return_value.post.call_count,
            'local_state': remote_client.result(task_id)['gateway_state']})
