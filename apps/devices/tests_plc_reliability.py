import json
import tempfile
import threading
import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, TestCase, RequestFactory, override_settings
from django.conf import settings

from .adapters.plc import PLCAdapter, MemoryPLCTransport
from .plc_position_debug import step as position_step
from .plc_foam_debug import step as foam_step


class HeartbeatTests(SimpleTestCase):
    def test_parallel_bool_writes_preserve_same_byte_bits(self):
        class Transport(MemoryPLCTransport):
            def read(self, *args):
                value = super().read(*args)
                time.sleep(0.01)
                return value

        plc = PLCAdapter(Transport())
        gate = threading.Barrier(2)
        errors = []

        def write(name):
            try:
                gate.wait(timeout=2)
                plc.write_point(name, True)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=write, args=(name,))
                   for name in ('mark_read_done', 'product_barcode_valid')]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=3)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(plc.read_point('mark_read_done'))
        self.assertTrue(plc.read_point('product_barcode_valid'))

    def test_two_channels_share_one_heartbeat_schedule(self):
        plc = PLCAdapter(MemoryPLCTransport())
        with patch('time.time', return_value=100):
            position_step({'phase': 'WAIT_TRIGGER'}, plc, Mock())
            self.assertTrue(plc.read_point('heartbeat'))
            foam_step({'phase': 'WAIT_TRIGGER'}, plc, Mock())
            self.assertTrue(plc.read_point('heartbeat'))
        with patch('time.time', return_value=101):
            self.assertFalse(plc.tick_heartbeat())

    def test_new_connections_share_endpoint_timestamp_and_preserve_other_bits(self):
        class Transport(MemoryPLCTransport):
            address, tcp_port, rack, slot = 'test-endpoint', 102, 0, 1

        with tempfile.TemporaryDirectory(dir=settings.BASE_DIR, prefix='plc-test-') as directory, \
             override_settings(DATA_DIR=directory):
            first, second = Transport(), Transport()
            second.buffer = first.buffer
            a, b = PLCAdapter(first, heartbeat_interval=2), PLCAdapter(second, heartbeat_interval=2)
            a.write_point('mark_read_done', True)
            with patch('time.time', return_value=100):
                self.assertTrue(a.tick_heartbeat())
                self.assertTrue(b.tick_heartbeat())
            with patch('time.time', return_value=101):
                self.assertTrue(b.tick_heartbeat())
            with patch('time.time', return_value=102):
                self.assertFalse(b.tick_heartbeat())
            self.assertTrue(a.read_point('mark_read_done'))

    def test_heartbeat_continues_while_capture_blocks(self):
        second_heartbeat = threading.Event()

        class Transport(MemoryPLCTransport):
            heartbeats = 0

            def write(self, db_number, offset, data):
                super().write(db_number, offset, data)
                if offset == 48:
                    self.heartbeats += 1
                    if self.heartbeats >= 2:
                        second_heartbeat.set()

        transport = Transport()
        plc = PLCAdapter(transport)
        plc.write_point('position_trigger', True)

        def capture(*_, on_captured):
            self.assertTrue(second_heartbeat.wait(4), 'heartbeat stopped during capture')
            on_captured()
            return {'is_success': False, 'error_message': 'test NG'}

        with plc.maintain_heartbeat():
            position_step({'phase': 'WAIT_TRIGGER', 'recipe_id': 1, 'layer_no': 1}, plc, capture)
        self.assertTrue(plc.read_point('position_done'))


class HandshakeRecoveryTests(SimpleTestCase):
    def test_retry_success_and_failure_results_without_recapture(self):
        for success in (True, False):
            with self.subTest(success=success):
                plc = PLCAdapter(MemoryPLCTransport())
                plc.write_point('position_trigger', True)
                state = {'phase': 'WAIT_TRIGGER', 'recipe_id': 1, 'layer_no': 1}
                result = {'is_success': success, 'error_message': 'camera NG',
                          **{f'compensation_{a}': i + 0.25
                             for i, a in enumerate(('x', 'y', 'z', 'x2', 'y2', 'z2'))}}
                def capture_frame(*_, on_captured):
                    on_captured()
                    return result
                capture = Mock(side_effect=capture_frame)
                original = plc.write_point

                def fail(name, value):
                    if name == 'layer_delta_z2':
                        raise ConnectionError('temporary outage')
                    original(name, value)

                with patch.object(plc, 'write_point', side_effect=fail):
                    position_step(state, plc, capture)
                self.assertEqual(state['phase'], 'WRITE_PENDING')
                self.assertTrue(plc.read_point('position_done'))
                # Resume the persisted JSON state, as a new HTTP request would.
                state = json.loads(json.dumps(state))
                position_step(state, plc, capture)
                capture.assert_called_once()
                self.assertEqual(state['phase'], 'WAIT_ACK')
                self.assertTrue(plc.read_point('position_done'))
                self.assertEqual(plc.read_point('position_success'), success)
                self.assertEqual(plc.read_point('layer_delta_z2'), 5.25 if success else 999)
                self.assertEqual(state['count'], 1)

    def test_interrupted_capture_returns_failure_without_recapturing(self):
        plc = PLCAdapter(MemoryPLCTransport())
        plc.write_point('position_trigger', True)
        capture = Mock()
        state = {'phase': 'CAPTURING'}
        position_step(state, plc, capture)
        capture.assert_not_called()
        self.assertFalse(plc.read_point('position_done'))
        self.assertFalse(plc.read_point('position_success'))
        self.assertEqual(plc.read_point('layer_delta_z2'), 999)

    def test_pending_session_survives_connection_failure(self):
        from .views import api_plc_position_debug
        state = {'token': 'test', 'mode': 'position', 'expires': 10**12,
                 'phase': 'WRITE_PENDING', 'pending_result': {'values': {}}}
        plc = Mock()
        plc.maintain_heartbeat.side_effect = ConnectionError('offline')
        request = RequestFactory().post('/', data=json.dumps({'action': 'poll', 'token': 'test'}),
                                        content_type='application/json')
        with patch('apps.devices.plc_position_debug.ownership', return_value=nullcontext((state, Mock()))), \
             patch('apps.devices.services.get_plc_adapter', return_value=plc):
            response = json.loads(api_plc_position_debug(request).content)
        self.assertTrue(response['success'])
        self.assertEqual(response['phase'], 'WRITE_PENDING')
        self.assertNotIn('stopped', response)

    def test_locked_station_reasserts_cleared_plc_lock(self):
        from apps.workflow.station_service import StationWorkflowService
        from apps.workflow.models import StationPhase
        service = object.__new__(StationWorkflowService)
        service.plc = PLCAdapter(MemoryPLCTransport())
        service.devices = Mock()
        service.plc_device_code = 'PLC-01'
        service._ensure_cycle = Mock(return_value=SimpleNamespace(phase=StationPhase.LOCKED))
        self.assertFalse(service.plc.read_snapshot()['workstation_locked'])
        service._poll_once_owned()
        self.assertTrue(service.plc.read_snapshot()['workstation_locked'])

    def test_foam_capture_exception_completes_with_false_result(self):
        plc = PLCAdapter(MemoryPLCTransport())
        plc.write_point('foam_trigger', True)
        foam_step({'phase': 'WAIT_TRIGGER', 'recipe_id': 1}, plc,
                  Mock(side_effect=RuntimeError('camera error')))
        self.assertTrue(plc.read_point('foam_done'))
        self.assertFalse(plc.read_point('foam_passed'))


class CompensationWriterTests(SimpleTestCase):
    def setUp(self):
        from apps.vision.plc_writer_service import PLCCompensationWriter
        from apps.vision.compensation_calculator import CompensationData
        self.writer = PLCCompensationWriter()
        self.compensation = CompensationData(1, 2, 3, 0, 1, 1, 1, True)

    def test_missing_second_group_writes_zeros(self):
        plc = PLCAdapter(MemoryPLCTransport())
        with patch('apps.vision.plc_writer_service.get_plc_adapter', return_value=plc), \
             patch('apps.vision.plc_writer_service.ownership', return_value=nullcontext(({}, Mock()))):
            result = self.writer.write_compensation_to_plc(self.compensation, 1)
        self.assertTrue(result['success'])
        for axis in ('x2', 'y2', 'z2'):
            self.assertEqual(plc.read_point(f'layer_delta_{axis}'), 0.0)

    def test_writes_all_six_values_and_distinguishes_real_transport(self):
        # A fake transport deliberately not inheriting MemoryPLCTransport exercises
        # the production reporting/cleanup path without touching a physical PLC.
        class Transport:
            def __init__(self):
                self.memory = MemoryPLCTransport()
            def connect(self): return self.memory.connect()
            def disconnect(self): return self.memory.disconnect()
            def is_connected(self): return self.memory.is_connected()
            def read(self, *args): return self.memory.read(*args)
            def write(self, *args): return self.memory.write(*args)

        for transport, simulated in ((MemoryPLCTransport(), True), (Transport(), False)):
            with self.subTest(simulated=simulated):
                plc = PLCAdapter(transport)
                with patch('apps.vision.plc_writer_service.get_plc_adapter', return_value=plc), \
                     patch('apps.vision.plc_writer_service.ownership', return_value=nullcontext(({}, Mock()))):
                    result = self.writer.write_compensation_to_plc(
                        self.compensation, 1, second_group={'x': 4, 'y': 5, 'z': 6})
                self.assertTrue(result['success'])
                self.assertEqual(result['simulated'], simulated)
                if not simulated:
                    self.assertFalse(transport.is_connected())
                self.assertEqual([plc.read_point(f'layer_delta_{a}') for a in ('x','y','z','x2','y2','z2')],
                                 [1, 2, 3, 4, 5, 6])
                self.assertFalse(plc.read_point('position_trigger'))

    def test_readback_mismatch_is_failure_and_preserves_inputs(self):
        plc = PLCAdapter(MemoryPLCTransport())
        plc.write_point('position_trigger', True)
        original_read = plc.read_point
        def wrong_read(name):
            return 999 if name == 'layer_delta_z2' else original_read(name)
        with patch('apps.vision.plc_writer_service.get_plc_adapter', return_value=plc), \
             patch('apps.vision.plc_writer_service.ownership', return_value=nullcontext(({}, Mock()))), \
             patch.object(plc, 'read_point', side_effect=wrong_read), \
             patch.object(self.writer.logger, 'exception'):
            result = self.writer.write_compensation_to_plc(self.compensation, 1)
        self.assertFalse(result['success'])
        self.assertIn('回读不一致', result['error'])
        self.assertTrue(plc.read_point('position_trigger'))

    def test_writer_cannot_interfere_with_debug_session(self):
        with patch('apps.vision.plc_writer_service.get_plc_adapter') as factory, \
             patch('apps.vision.plc_writer_service.ownership',
                   return_value=nullcontext(({'expires': 10**12}, Mock()))), \
             patch.object(self.writer.logger, 'exception'):
            result = self.writer.write_compensation_to_plc(
                self.compensation, 1, second_group={'x': 4, 'y': 5, 'z': 6})
        self.assertFalse(result['success'])
        factory.assert_not_called()

    def test_partial_write_never_reports_completion(self):
        plc = PLCAdapter(MemoryPLCTransport())
        plc.write_point('position_trigger', True)
        with patch('apps.vision.plc_writer_service.get_plc_adapter', return_value=plc), \
             patch('apps.vision.plc_writer_service.ownership', return_value=nullcontext(({}, Mock()))), \
             patch.object(plc, 'send_rack_offsets', side_effect=ConnectionError('write failed')), \
             patch.object(self.writer.logger, 'exception'):
            result = self.writer.write_compensation_to_plc(
                self.compensation, 1, second_group={'x': 4, 'y': 5, 'z': 6})
        self.assertFalse(result['success'])
        self.assertTrue(plc.read_point('position_trigger'))

    def test_write_status_uses_existing_json_field(self):
        from apps.vision.models import RackLocationResult
        record = RackLocationResult(result_data={'keep': True})
        with patch('apps.vision.plc_writer_service.RackLocationResult.objects.get', return_value=record), \
             patch.object(record, 'save') as save:
            self.writer._update_result_plc_status(1, 'WRITTEN', '', {'offset_z2': 6})
        self.assertEqual(record.plc_write_status, 'WRITTEN')
        self.assertTrue(record.result_data['keep'])
        self.assertIn('plc_written_at', record.result_data)
        for field in save.call_args.kwargs['update_fields']:
            RackLocationResult._meta.get_field(field)

    def test_status_api_and_history_order_accept_json_timestamp(self):
        from apps.vision.models import RackLocationResult
        from apps.vision.views_plc_writer import get_plc_write_status
        record = RackLocationResult(id=1, plc_write_status='WRITTEN',
                                    result_data={'plc_written_at': '2026-10-13T10:00:00+08:00'})
        with patch('apps.vision.models.RackLocationResult.objects.get', return_value=record):
            response = get_plc_write_status(RequestFactory().get('/', {'result_id': 1}))
        data = json.loads(response.content)
        self.assertTrue(data['success'])
        self.assertEqual(data['data']['plc_written_at'], record.result_data['plc_written_at'])
        # Compile without accessing the production database; a removed-field sort fails here.
        self.assertIn('plc_written_at', str(RackLocationResult.objects.order_by('-result_data__plc_written_at').query))

    def test_workbench_record_uses_robot_groups_without_legacy_compensation(self):
        recipe = SimpleNamespace(max_offset_x=100, max_offset_y=100, max_offset_z=100, max_offset_rz=10)
        groups = {name: {'coordinate_system': 'robot_base',
                         'translation_mm': dict(zip('xyz', values)), 'rotation_deg': {'rz': 0}}
                  for name, values in (('A', (1, 2, 3)), ('B', (4, 5, 6)))}
        record = SimpleNamespace(is_success=True, recipe=recipe, confidence=0.9,
                                 result_data={'robot_groups': groups}, layer_no=1,
                                 position_no=1, side='BOTH', recipe_id=1)
        with patch('apps.vision.plc_writer_service.RackLocationResult.objects.select_related') as query, \
             patch.object(self.writer, 'write_compensation_to_plc', return_value={'success': True}) as write:
            query.return_value.get.return_value = record
            self.assertTrue(self.writer.write_compensation_from_result(1)['success'])
        self.assertEqual(write.call_args.kwargs['second_group'], {'x': 4, 'y': 5, 'z': 6})
        self.assertEqual(write.call_args.kwargs['compensation'].compensation_x, 1)

    def test_batch_cannot_overwrite_several_layers_without_handshake(self):
        with patch('apps.vision.models.RackLocationRecipe.objects.get',
                   return_value=SimpleNamespace(layer_count=3)), \
             patch.object(self.writer, 'write_compensation_from_result') as write:
            result = self.writer.batch_write_compensations_for_recipe(1)
        self.assertFalse(result['success'])
        write.assert_not_called()


class ScanSchedulingTests(SimpleTestCase):
    def test_channels_and_worker_share_gap_and_exclusive_ownership(self):
        from .plc_position_debug import ownership, DebugBusy
        with tempfile.TemporaryDirectory() as directory, override_settings(DATA_DIR=directory), \
             patch('apps.devices.plc_position_debug.time.monotonic') as clock, \
             patch('apps.devices.plc_position_debug.time.sleep') as sleep:
            clock.return_value = 100.0
            with ownership('position'):
                with self.assertRaises(DebugBusy):
                    with ownership('foam'):
                        self.fail('Overlapping scanner acquired ownership')
                # Gap is measured from completion, including long camera work.
                clock.return_value = 105.0
            sleep.assert_not_called()
            clock.return_value = 105.2
            with ownership('foam'):
                pass
            self.assertAlmostEqual(sleep.call_args.args[0], 0.3)
            sleep.reset_mock()
            clock.return_value = 105.3
            with ownership(scan=True):
                pass
            self.assertAlmostEqual(sleep.call_args.args[0], 0.4)
            sleep.reset_mock()
            clock.return_value = 106.0
            with ownership('position'):
                pass
            sleep.assert_not_called()

    def test_failed_scan_also_records_completion(self):
        from .plc_position_debug import ownership
        with tempfile.TemporaryDirectory() as directory, override_settings(DATA_DIR=directory), \
             patch('apps.devices.plc_position_debug.time.monotonic', return_value=100), \
             patch('apps.devices.plc_position_debug.time.sleep') as sleep:
            with self.assertRaises(ConnectionError):
                with ownership(scan=True):
                    raise ConnectionError('offline')
            with ownership('foam'):
                pass
            sleep.assert_called_once_with(0.5)


class BarcodeDecodeResilienceTests(TestCase):
    def test_decode_s7_string_supports_standard_and_raw_ascii_without_header(self):
        from apps.devices.plc_db100 import DEFAULT_OUTER_PROFILE, decode_value, encode_value

        point = DEFAULT_OUTER_PROFILE.points_by_name['product_barcode']
        self.assertEqual(decode_value(point, encode_value(point, 'PROD001')), 'PROD001')
        self.assertEqual(decode_value(point, encode_value(point, '')), '')
        self.assertEqual(decode_value(point, b'\x00' * 22), '')
        self.assertEqual(decode_value(point, bytes([20, 3]) + b'ABCDE' + b'\x00' * 15), 'ABC')

        self.assertEqual(decode_value(point, b'ABCD1234'.ljust(22, b'\x00')), 'ABCD1234')
        self.assertEqual(decode_value(point, b'AS123123'.ljust(22, b'\x00')), 'AS123123')
        self.assertEqual(decode_value(point, b'AS234234'.ljust(20, b' ') + b'\x00\x00'), 'AS234234')
        self.assertEqual(decode_value(point, b'A'.ljust(22, b'\x00')), 'A')
        self.assertEqual(decode_value(point, b' ' * 20 + b'\x00\x00'), '')
        self.assertEqual(decode_value(point, b'12345678901234567890ZZ'), '12345678901234567890')

        for bad in (
            bytes([0, 5]) + b'\x00' * 20,
            bytes([20, 25]) + b'\x00' * 20,
            bytes([0xFF, 0x80]) + b'\x00' * 20,
            b'A\x00\xff' + b'\x00' * 19,
        ):
            with self.subTest(bad=bad[:4]):
                with self.assertRaises(ValueError):
                    decode_value(point, bad)

        transport = MemoryPLCTransport(size=DEFAULT_OUTER_PROFILE.db_size)
        transport.connect()
        transport.write(2, 142, b'ABCD1234'.ljust(20, b'\x00'))
        transport.write(2, 166, b'AS123123'.ljust(20, b'\x00'))
        transport.write(2, 188, b'AS234234'.ljust(20, b'\x00'))
        adapter = PLCAdapter(transport=transport)
        low = adapter.read_listener_snapshot()
        self.assertEqual(low['product_barcode'], 'ABCD1234')
        self.assertEqual(low['rack_barcode'], 'AS123123')
        self.assertEqual(low['rack_barcode_2'], 'AS234234')
        self.assertFalse(low['scan_complete'])

        transport.write(2, 142, b'NEXT9999'.ljust(20, b'\x00'))
        transport.write(2, 164, bytes([1]))
        high = adapter.read_listener_snapshot()
        self.assertTrue(high['scan_complete'])
        self.assertEqual(high['product_barcode'], 'NEXT9999')

    def test_corrupt_single_barcode_does_not_disconnect_plc_and_recovers_cleanly(self):
        from apps.devices import health
        from apps.devices.models import Device, PLCListenerLog
        from apps.devices.plc_db100 import DEFAULT_OUTER_PROFILE
        from apps.devices.repeated_events import RepeatedEvents
        from apps.workflow import listener

        PLCListenerLog.objects.all().delete()
        transport = MemoryPLCTransport(size=DEFAULT_OUTER_PROFILE.db_size)
        transport.connect()
        transport.write(2, 142, bytes([0xFF, 0x80]) + b'\x01' * 20)
        transport.write(2, 166, b'AS123123'.ljust(20, b'\x00'))
        transport.write(2, 188, b'AS234234'.ljust(20, b'\x00'))
        transport.write(2, 210, bytes([1 << 3]))  # position_trigger = True

        incidents = RepeatedEvents(interval=60)
        warned_points = set()
        adapter = PLCAdapter(transport=transport)
        sampler = listener.PLCInputSampler(adapter, interval=0.01)
        try:
            self.assertIsNone(sampler.error)
            sample = sampler.drain()[-1]
            self.assertEqual(sample['product_barcode'], '')
            self.assertEqual(sample['rack_barcode'], 'AS123123')
            self.assertEqual(sample['rack_barcode_2'], 'AS234234')
            self.assertTrue(sample['position_trigger'])

            status = listener.input_status()
            self.assertEqual(status['error'], '')
            self.assertIn('product_barcode', status['warnings'])
            warned_points = listener.sync_decode_warnings(incidents, warned_points, sampler.latest_warnings())
            self.assertEqual(warned_points, {'product_barcode'})
            self.assertTrue(
                PLCListenerLog.objects.filter(
                    event_code='plc.decode.product_barcode.changed',
                    level='WARN',
                ).exists()
            )

            Device.objects.create(
                code='PLC-REAL-WARN', name='S7-1200', device_type='PLC',
                address='192.168.192.10', protocol='S7', enabled=True,
            )
            with patch.object(health.threading, 'Thread'), \
                 patch.object(listener, 'listener_running', return_value=True):
                plc_row = health.snapshot()['devices'][0]
            self.assertEqual(plc_row['state'], 'online')
            self.assertIn('已忽略异常条码', plc_row['detail'])

            transport.write(2, 142, b'RECOVER01'.ljust(20, b'\x00'))
            self.assertTrue(sampler.changed.wait(1.0))
            recovered = sampler.drain()[-1]
            self.assertEqual(recovered['product_barcode'], 'RECOVER01')
            self.assertEqual(listener.input_status()['warnings'], {})
            warned_points = listener.sync_decode_warnings(incidents, warned_points, sampler.latest_warnings())
            self.assertEqual(warned_points, set())
            self.assertTrue(
                PLCListenerLog.objects.filter(
                    event_code='plc.decode.product_barcode.changed',
                    level='INFO',
                ).exists()
            )
        finally:
            sampler.close()
