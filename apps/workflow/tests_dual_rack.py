from unittest.mock import Mock, patch
from django.test import SimpleTestCase, TestCase
from apps.devices.adapters.plc import PLCAdapter, MemoryPLCTransport
from apps.devices.plc_db100 import POINTS_BY_NAME
from apps.mes.client import SimulatedMesClient
from apps.mes.services import MesService
from apps.production.models import Product
from .plc_inputs import collect_events, TRIGGERS
from .station_service import StationWorkflowService


def sample(**changes):
    return dict({'product_barcode': 'PROD001', 'rack_barcode': 'RACK001',
                 'rack_barcode_2': 'RACK002', 'foam_trigger': False, **dict.fromkeys(TRIGGERS, False)}, **changes)


class RoutingTests(SimpleTestCase):
    def setUp(self):
        self.observed = {}
        collect_events(self.observed, [sample()], initialize=True)
        self.events(scan_complete=True)
        self.events()

    def events(self, **changes):
        return collect_events(self.observed, [sample(**changes)])[0]

    def test_barcode_change_alone_never_binds(self):
        self.assertEqual(self.events(product_barcode='PROD002'), [])

    def test_changed_string_without_scan_does_not_rearm(self):
        self.events(rack_working=True)
        self.events(product_barcode='PROD002')
        self.assertEqual(self.events(product_barcode='PROD002', rack_working=True), [])

    def test_identical_scan_edges_rearm_but_high_level_does_not(self):
        first, = self.events(rack_working=True)
        self.events()
        second, = self.events(scan_complete=True, rack_working_2=True)
        self.assertEqual(first['data']['product_barcode'], second['data']['product_barcode'])
        self.assertNotEqual(first['data']['product_scan_id'], second['data']['product_scan_id'])
        self.events(scan_complete=True)
        self.assertEqual(self.events(scan_complete=True, rack_working=True), [])

    def test_invalid_scan_cancels_previous_pending_product(self):
        for invalid in ('', '   ', 'NoRead', 'nOrEaD'):
            with self.subTest(invalid=invalid):
                self.events()
                self.events(scan_complete=True, product_barcode=invalid)
                self.assertEqual(self.events(rack_working=True), [])
                self.assertFalse(self.observed['product_pending'])

    def test_startup_high_cannot_create_pending_product(self):
        observed = {'product_barcode': 'PROD001', 'product_pending': True}
        collect_events(observed, [sample(scan_complete=True)], initialize=True)
        jobs, _ = collect_events(observed, [sample(scan_complete=True, rack_working=True)])
        self.assertEqual(jobs, [])
        self.assertFalse(observed['product_pending'])

    def test_pending_scan_survives_restart_and_locks_original_string(self):
        import json
        restored = json.loads(json.dumps(self.observed))
        collect_events(restored, [sample(product_barcode='OVERWRITTEN')], initialize=True)
        jobs, _ = collect_events(restored, [sample(product_barcode='OVERWRITTEN', rack_working=True)])
        self.assertEqual(jobs[0]['data']['product_barcode'], 'PROD001')

    def test_buffered_identical_scans_each_create_one_binding(self):
        jobs, _ = collect_events(self.observed, [
            sample(scan_complete=True, rack_working=True), sample(),
            sample(scan_complete=True, rack_working=True),
        ])
        self.assertEqual([job['data']['product_barcode'] for job in jobs], ['PROD001', 'PROD001'])

    def test_second_working_rising_edge_locks_second_rack(self):
        job, = self.events(rack_working_2=True)
        self.assertEqual(job['trigger'], 'mark_trigger')
        self.assertEqual(job['data']['rack_barcode'], 'RACK002')
        self.assertEqual(job['data']['product_barcode'], 'PROD001')
        self.assertTrue(job['consumed'])
        self.events(rack_barcode_2='RACK003', product_barcode='PROD002', rack_working_2=True)
        self.assertEqual(job['data']['rack_barcode'], 'RACK002')
        self.assertEqual(job['data']['product_barcode'], 'PROD001')

    def test_high_for_five_seconds_does_not_repeat(self):
        self.assertEqual(len(self.events(rack_working=True)), 1)
        for _ in range(10):
            self.assertEqual(self.events(rack_working=True), [])
        self.events()
        self.assertEqual(self.events(rack_working=True), [])

    def test_second_edge_while_first_still_high_is_unambiguous(self):
        self.events(rack_working=True)
        job, = self.events(product_barcode='PROD002', scan_complete=True,
                           rack_working=True, rack_working_2=True)
        self.assertEqual(job['data']['rack_slot'], 2)

    def test_simultaneous_working_edges_reject_ambiguous_product(self):
        events, messages = collect_events(self.observed, [sample(rack_working=True, rack_working_2=True)])
        self.assertEqual(events, [])
        self.assertTrue(any('同时上升' in message for _, message in messages))

    def test_both_boxing_edges_route_independently(self):
        jobs = self.events(boxing_trigger=True, boxing_trigger_2=True)
        self.assertEqual([job['data']['rack_barcode'] for job in jobs], ['RACK001', 'RACK002'])
        self.assertNotEqual(jobs[0]['data']['rack_round'], jobs[1]['data']['rack_round'])

    def test_initial_high_and_reconnect_high_are_only_baselines(self):
        for initialize in (True, True):
            jobs, _ = collect_events(self.observed, [sample(**dict.fromkeys(TRIGGERS, True))], initialize=initialize)
            self.assertEqual(jobs, [])

    def test_buffered_pulses_are_not_lost(self):
        jobs, _ = collect_events(self.observed, [sample(position_trigger=True), sample(), sample(position_trigger=True)])
        self.assertEqual([job['trigger'] for job in jobs], ['position_trigger', 'position_trigger'])

    def test_retired_foam_edges_never_enqueue(self):
        jobs, messages = collect_events(self.observed, [sample(foam_trigger=True), sample(), sample(foam_trigger=True)])
        self.assertEqual(jobs, [])
        self.assertEqual(messages, [])

    def test_invalid_current_rack_does_not_use_cached_rack(self):
        self.assertEqual(self.events(rack_barcode_2='NoRead', rack_working_2=True), [])
        self.assertEqual(self.observed['rack_barcode_2'], 'RACK002')
        self.assertTrue(self.observed['product_pending'])

    def test_invalid_reads_preserve_all_three_effective_codes_and_rounds(self):
        original = dict(self.observed)
        for invalid in ('', '   ', 'NoRead', 'nOrEaD'):
            self.assertEqual(self.events(product_barcode=invalid, rack_barcode=invalid,
                                         rack_barcode_2=invalid), [])
            self.assertEqual(self.observed, original)
        self.assertEqual(self.events(), [])

    def test_each_rack_deduplicates_independently(self):
        jobs = self.events(rack_barcode='RACK003')
        self.assertEqual([(job['trigger'], job['data']['rack_slot']) for job in jobs], [('rack_trigger', 1)])
        jobs = self.events(rack_barcode='RACK003', rack_barcode_2='RACK003')
        self.assertEqual([(job['trigger'], job['data']['rack_slot']) for job in jobs], [('rack_trigger', 2)])
        self.assertEqual(self.events(rack_barcode='RACK003', rack_barcode_2='RACK003'), [])

    def test_same_product_does_not_bind_again_even_on_other_slot(self):
        self.events(rack_working=True)
        self.events(product_barcode='NoRead')
        self.assertEqual(self.events(rack_working_2=True), [])
        self.events()
        job, = self.events(product_barcode='PROD002', scan_complete=True, rack_working_2=True)
        self.assertEqual(job['data']['product_barcode'], 'PROD002')
        self.assertEqual(job['data']['rack_slot'], 2)

    def test_scan_locks_product_even_if_live_string_changes_before_binding(self):
        self.events(product_barcode='PROD002', scan_complete=True)
        job, = self.events(product_barcode='', rack_working=True)
        self.assertEqual(job['data']['product_barcode'], 'PROD002')

    def test_restart_preserves_consumed_product(self):
        import json
        self.events(rack_working=True)
        restored = json.loads(json.dumps(self.observed))
        collect_events(restored, [sample()], initialize=True)
        jobs, _ = collect_events(restored, [sample(rack_working_2=True)])
        self.assertEqual(jobs, [])

    def test_initial_nine_inputs_read_in_one_block(self):
        plc = PLCAdapter(MemoryPLCTransport())
        for name, value in sample(**dict.fromkeys(TRIGGERS, True)).items():
            plc.write_point(name, value)
        with patch.object(plc.transport, 'read', wraps=plc.transport.read) as read:
            values = plc.read_listener_snapshot()
        read.assert_called_once_with(2, 0, 70)
        self.assertEqual(values, sample(**dict.fromkeys(TRIGGERS, True)))

    def test_short_read_rejected(self):
        plc = PLCAdapter(MemoryPLCTransport())
        with patch.object(plc.transport, 'read', return_value=b'\0' * 69):
            with self.assertRaises(ConnectionError):
                plc.read_listener_snapshot()

    def test_scan_address_and_post_edge_read_get_actual_barcode(self):
        from apps.devices.plc_db100 import encode_value
        scan = POINTS_BY_NAME['scan_complete']
        self.assertEqual((scan.offset, scan.bit, scan.data_type), (22, 0, 'BOOL'))
        plc = PLCAdapter(MemoryPLCTransport())
        plc.write_point('product_barcode', 'OLD')
        plc.read_listener_snapshot()  # Establish low baseline.
        plc.write_point('scan_complete', True)
        original_read = plc.transport.read

        def read(db, offset, size):
            data = original_read(db, offset, size)
            if (offset, size) == (0, 70):
                plc.transport.write(db, 0, encode_value(POINTS_BY_NAME['product_barcode'], 'ACTUAL'))
            return data

        with patch.object(plc.transport, 'read', side_effect=read) as reads:
            snapshot = plc.read_listener_snapshot()
        self.assertEqual([call.args for call in reads.call_args_list], [(2, 0, 70), (2, 0, 22)])
        self.assertEqual(snapshot['product_barcode'], 'ACTUAL')
        self.assertTrue(snapshot['scan_complete'])
        with patch.object(plc.transport, 'read', wraps=original_read) as reads:
            plc.read_listener_snapshot()
        reads.assert_called_once_with(2, 0, 70)

    def test_failed_post_edge_read_is_retried(self):
        plc = PLCAdapter(MemoryPLCTransport())
        plc.read_listener_snapshot()
        plc.write_point('product_barcode', 'PROD001')
        plc.write_point('scan_complete', True)
        block = bytes(plc.transport.buffer[:70])
        with patch.object(plc.transport, 'read', side_effect=[block, b'']):
            with self.assertRaises(ValueError):
                plc.read_listener_snapshot()
        with patch.object(plc.transport, 'read', wraps=plc.transport.read) as reads:
            self.assertEqual(plc.read_listener_snapshot()['product_barcode'], 'PROD001')
        self.assertEqual(reads.call_count, 2)

    def test_inactive_feedback_points_cannot_be_written(self):
        plc = PLCAdapter(MemoryPLCTransport())
        plc.write_point('rack_barcode_2', 'RACK002')
        before = bytes(plc.transport.buffer)
        for name in ('foam_passed', 'mes_upload_done', 'workstation_locked'):
            with self.assertRaises(KeyError):
                plc.write_point(name, True)
        self.assertEqual(bytes(plc.transport.buffer), before)

    def test_heartbeat_toggles_every_half_second_and_preserves_adjacent_bits(self):
        plc = PLCAdapter(MemoryPLCTransport(), heartbeat_interval=10)
        self.assertEqual(plc.heartbeat_interval, 0.5)
        plc.transport.buffer[70] = 0b10101010
        for now, expected in ((100, True), (100.49, True), (100.5, False),
                              (100.99, False), (101, True), (101.5, False)):
            with patch('apps.devices.adapters.plc.time.time', return_value=now):
                self.assertEqual(plc.tick_heartbeat(), expected)
            self.assertEqual(plc.transport.buffer[70], 0b10101010 | expected)

    def test_sampler_toggles_heartbeat_independently_of_input_scan(self):
        import threading
        from .listener import PLCInputSampler
        plc = PLCAdapter(MemoryPLCTransport())
        refreshed = threading.Event()
        sampler = PLCInputSampler(plc, interval=10)
        try:
            self.assertTrue(plc.read_point('heartbeat'))
            original = plc.tick_heartbeat
            def tick():
                result = original()
                refreshed.set()
                return result
            with patch.object(plc, 'tick_heartbeat', side_effect=tick):
                self.assertTrue(refreshed.wait(2))
                self.assertFalse(plc.read_point('heartbeat'))
                refreshed.clear()
                self.assertTrue(refreshed.wait(2))
                self.assertTrue(plc.read_point('heartbeat'))
        finally:
            sampler.close()

    def test_real_heartbeat_byte_read_does_not_wait_for_input_scan(self):
        from apps.devices.adapters.plc import Snap7Transport
        transport = Snap7Transport('127.0.0.1')
        transport.client = Mock()
        transport.client.db_read.return_value = b'\xaa'
        with patch('apps.devices.plc_io.plc_read_interval') as throttle:
            self.assertEqual(transport.read(2, 70, 1), b'\xaa')
            throttle.assert_not_called()
            transport.read(2, 0, 70)
            throttle.assert_called_once_with(transport)

    def test_channels_share_half_second_schedule(self):
        import tempfile
        from django.test import override_settings
        class Transport(MemoryPLCTransport):
            address, tcp_port, rack, slot = 'heartbeat-test', 102, 0, 1
        with tempfile.TemporaryDirectory() as directory, override_settings(DATA_DIR=directory):
            transport = Transport()
            a, b = PLCAdapter(transport), PLCAdapter(transport)
            for now, expected in ((100, True), (100.5, False), (101, True)):
                with patch('apps.devices.adapters.plc.time.time', return_value=now):
                    self.assertEqual(a.tick_heartbeat(), expected)
                    self.assertEqual(b.tick_heartbeat(), expected)

    def test_updated_xyz_addresses_and_db_capacity(self):
        from apps.devices.plc_db100 import DB_SIZE
        self.assertEqual(DB_SIZE, 102)
        self.assertEqual([POINTS_BY_NAME['layer_delta_' + axis].offset
                          for axis in ('x', 'y', 'z', 'x2', 'y2', 'z2')],
                         [72, 76, 80, 84, 88, 92])
        plc = PLCAdapter(MemoryPLCTransport())
        for name, value in sample().items():
            plc.write_point(name, value)
        for axis in ('x', 'y', 'z', 'x2', 'y2', 'z2'):
            plc.write_point('layer_delta_' + axis, 1.25)
            self.assertEqual(plc.read_point('layer_delta_' + axis), 1.25)
        plc.tick_heartbeat()
        plc.write_point('rack_type_code', 2)
        plc.write_point('rack_type_code_2', 3)
        self.assertEqual(plc.read_point('rack_type_code'), 2)
        self.assertEqual(plc.read_point('rack_type_code_2'), 3)
        self.assertEqual(plc.read_listener_snapshot(), sample())


class WorkflowTests(TestCase):
    def setUp(self):
        self.plc = PLCAdapter(MemoryPLCTransport())
        self.mes = MesService(client=SimulatedMesClient())
        self.service = StationWorkflowService(plc=self.plc, mes_service=self.mes,
            vision_gateway=Mock(), device_service=Mock(), alarm_service=Mock())
        self.poll()

    def poll(self, **changes):
        for name, value in changes.items():
            self.plc.write_point(name, value)
        return self.service._poll_once_owned()[0]

    def test_same_code_can_upload_again_to_same_and_different_rack(self):
        self.poll(rack_barcode='RACK001', rack_barcode_2='RACK002', product_barcode='PROD001')
        with patch.object(self.mes, 'upload_product_barcode', wraps=self.mes.upload_product_barcode) as upload:
            for signal in ('rack_working', 'rack_working', 'rack_working_2'):
                self.poll(scan_complete=False, rack_working=False, rack_working_2=False)
                self.poll(scan_complete=True, **{signal: True})
                self.poll()
            self.assertEqual([call.args[:2] for call in upload.call_args_list],
                             [('PROD001', 'RACK001'), ('PROD001', 'RACK001'), ('PROD001', 'RACK002')])
        self.assertEqual(Product.objects.count(), 1)
        self.assertEqual(Product.objects.get().rack.rack_code, 'RACK002')

    def test_buffered_same_code_scans_do_not_reuse_previous_mes_response(self):
        from apps.mes.models import MesRecord
        from apps.core.constants import MesAction
        self.poll(rack_barcode='RACK001', rack_barcode_2='RACK002', product_barcode='PROD001')
        self.service._input_samples = [
            sample(scan_complete=True, rack_working=True), sample(),
            sample(scan_complete=True, rack_working=True),
        ]
        with patch.object(self.mes, 'upload_product_barcode', wraps=self.mes.upload_product_barcode) as upload:
            self.service._dispatch(self.service.active_cycle(), self.service._input_samples[-1])
        self.assertEqual(upload.call_count, 2)
        responses = list(MesRecord.objects.filter(action=MesAction.UPLOAD_PRODUCT_BARCODE)
                         .values_list('response_payload', flat=True))
        self.assertEqual(len(responses), 2)
        self.assertNotEqual(responses[0]['trace_id'], responses[1]['trace_id'])

    def test_new_scan_retries_same_code_after_failed_mes_upload(self):
        self.poll(rack_barcode='RACK001', product_barcode='PROD001')
        client = self.mes.client
        with patch.object(client, 'upload_product_barcode',
                          side_effect=[{'success': False, 'error': 'test'}, {'success': True}]) as upload:
            self.poll(scan_complete=True, rack_working=True)
            self.poll(scan_complete=False, rack_working=False)
            self.poll(scan_complete=True, rack_working=True)
        self.assertEqual(upload.call_count, 2)

    def test_pending_upload_and_second_identical_scan_remain_separate(self):
        from apps.mes.remote_client import RemotePending
        self.poll(rack_barcode='RACK001', product_barcode='PROD001')
        with patch.object(self.service, '_product_trigger', side_effect=RemotePending):
            self.poll(scan_complete=True, rack_working=True)
            self.poll(scan_complete=False, rack_working=False)
            cycle = self.poll(scan_complete=True, rack_working=True)
        jobs = [job for job in cycle.io_state['listener_queue'] if job['trigger'] == 'mark_trigger']
        self.assertEqual(len(jobs), 2)
        self.assertNotEqual(jobs[0]['trace_id'], jobs[1]['trace_id'])

    def test_alternating_products_bind_to_the_correct_rack(self):
        self.poll(rack_barcode='RACK001', rack_barcode_2='RACK002', product_barcode='PROD001')
        self.assertFalse(Product.objects.exists())
        self.poll(scan_complete=True)
        self.poll(rack_working=True)
        self.assertEqual(Product.objects.get(product_code='PROD001').rack.rack_code, 'RACK001')
        self.poll(rack_working=False, scan_complete=False, product_barcode='PROD002')
        self.poll(scan_complete=True)
        self.poll(rack_working_2=True)
        self.assertEqual(Product.objects.get(product_code='PROD002').rack.rack_code, 'RACK002')
        self.poll(rack_working_2=True)
        self.assertEqual(Product.objects.count(), 2)

    def test_boxing_uses_each_slot_not_last_active_rack(self):
        from apps.mes.models import LocalBinding
        self.mes.client = SimulatedMesClient(recipe_overrides={'total_quantity': 1})
        self.poll(rack_barcode='RACK001', rack_barcode_2='RACK002', product_barcode='PROD001')
        self.poll(scan_complete=True)
        self.poll(rack_working=True)
        self.poll(scan_complete=False, rack_working=False, product_barcode='PROD002')
        self.poll(scan_complete=True)
        self.poll(rack_working_2=True)
        with patch.object(self.mes, 'upload_boxing_result', return_value={'success': True, 'bin_code': 'BIN001'}) as upload:
            self.poll(boxing_trigger=True, boxing_trigger_2=True)
            self.assertEqual([call.args[0]['rack_code'] for call in upload.call_args_list], ['RACK001', 'RACK002'])
            self.poll(boxing_trigger=True, boxing_trigger_2=True)
            self.assertEqual(upload.call_count, 2)
        statuses = dict(LocalBinding.objects.values_list('rack_code', 'seal_status'))
        self.assertEqual(statuses, {'RACK001': LocalBinding.SealStatus.OK, 'RACK002': LocalBinding.SealStatus.OK})

    def test_boxing_quantity_validation_marks_ng_and_manual_seal_recovers_to_ok(self):
        from apps.mes.binding_service import manual_seal_binding
        from apps.mes.models import LocalBinding

        self.mes.client = SimulatedMesClient(recipe_overrides={'total_quantity': 2})
        self.poll(rack_barcode='RACK001', rack_barcode_2='RACK002', product_barcode='PROD001')
        binding1 = LocalBinding.objects.get(rack_code='RACK001')
        self.assertEqual(binding1.seal_status, LocalBinding.SealStatus.UNSEALED)
        self.assertEqual(binding1.expected_quantity, 2)

        # Bind only 1 of 2 products to RACK001; trigger boxing -> blocked as NG, slot 2 still independent.
        self.poll(scan_complete=True)
        self.poll(rack_working=True)
        with patch.object(self.mes, 'upload_boxing_result', return_value={'success': True, 'bin_code': 'BIN001'}) as upload:
            self.poll(boxing_trigger=True)
            upload.assert_not_called()
        binding1.refresh_from_db()
        self.assertEqual(binding1.seal_status, LocalBinding.SealStatus.NG)
        self.assertIn('缺 1 件', binding1.seal_error)
        self.assertEqual(binding1.bound_product_codes, ['PROD001'])

        # Operator adds missing PROD002 locally and executes manual seal -> binds only PROD002 then auto seals.
        binding1.product_codes = ['PROD001', 'PROD002']
        binding1.save(update_fields=['product_codes'])
        with patch.object(self.mes, 'upload_product_barcode', wraps=self.mes.upload_product_barcode) as bind_spy, \
             patch.object(self.mes, 'upload_boxing_result', return_value={'success': True, 'bin_code': 'BIN-FIXED'}) as seal_spy:
            res = manual_seal_binding(binding1.pk, mes_service=self.mes)
        self.assertTrue(res['success'])
        self.assertEqual(res['seal_status'], LocalBinding.SealStatus.OK)
        self.assertEqual(res['bin_code'], 'BIN-FIXED')
        self.assertEqual(res['newly_bound'], ['PROD002'])
        bind_spy.assert_called_once()
        self.assertEqual(bind_spy.call_args.args[:2], ('PROD002', 'RACK001'))
        seal_spy.assert_called_once()
        binding1.refresh_from_db()
        self.assertEqual(binding1.seal_status, LocalBinding.SealStatus.OK)
        self.assertEqual(binding1.bin_code, 'BIN-FIXED')
        self.assertEqual(binding1.bound_product_codes, ['PROD001', 'PROD002'])

    def test_boxing_blocks_empty_rack_and_reusable_rack_keeps_ok_history(self):
        from apps.mes.models import LocalBinding

        self.mes.client = SimulatedMesClient(recipe_overrides={'total_quantity': 1})
        self.poll(rack_barcode='RACK001')
        with patch.object(self.mes, 'upload_boxing_result') as upload:
            self.poll(boxing_trigger=True)
            upload.assert_not_called()
        first = LocalBinding.objects.get(rack_code='RACK001')
        self.assertEqual(first.seal_status, LocalBinding.SealStatus.NG)
        self.assertIn('0 件', first.seal_error)

        # Complete round 1 by binding 1 product and triggering boxing again.
        self.poll(boxing_trigger=False, product_barcode='PROD001')
        self.poll(scan_complete=True)
        self.poll(rack_working=True)
        with patch.object(self.mes, 'upload_boxing_result', return_value={'success': True, 'bin_code': 'BIN-R1'}):
            self.poll(boxing_trigger=True)
        first.refresh_from_db()
        self.assertEqual(first.seal_status, LocalBinding.SealStatus.OK)
        self.assertEqual(first.bin_code, 'BIN-R1')

        # Switch to another rack, then bring RACK001 back for round 2 -> round 1 OK record preserved!
        self.poll(boxing_trigger=False, rack_barcode='RACK002')
        self.poll(rack_barcode='RACK001')
        rows = list(LocalBinding.objects.filter(rack_code='RACK001').order_by('pk'))
        self.assertEqual(len(rows), 2)
        self.assertEqual((rows[0].seal_status, rows[0].bin_code), (LocalBinding.SealStatus.OK, 'BIN-R1'))
        self.assertEqual((rows[1].seal_status, rows[1].bin_code), (LocalBinding.SealStatus.UNSEALED, ''))

    def test_noread_never_creates_product_or_sends_binding(self):
        self.poll(rack_barcode='RACK001', rack_barcode_2='NoRead', product_barcode='PROD001')
        self.poll(scan_complete=True)
        with patch.object(self.mes, 'upload_product_barcode') as upload:
            self.poll(rack_working_2=True)
            upload.assert_not_called()
        self.assertFalse(Product.objects.exists())

    def test_rack_recipe_writes_separate_type_outputs(self):
        with patch.object(self.plc, 'write_point', wraps=self.plc.write_point) as write:
            self.poll(rack_barcode='RACK001', rack_barcode_2='RACK002')
        outputs = [call.args[0] for call in write.call_args_list]
        self.assertIn('rack_type_code', outputs)
        self.assertIn('rack_type_code_2', outputs)

    def test_visual_events_only_write_xyz_and_preserve_all_inputs(self):
        axes = ('x', 'y', 'z', 'x2', 'y2', 'z2')
        self.service.vision.calculate_position_offsets.return_value = dict(zip(axes, (1, 2, 3, 4, 5, 6)))
        self.service.vision.inspect_foam.return_value = (True, None)
        self.poll(rack_barcode='RACK001', rack_barcode_2='RACK002', product_barcode='PROD001')
        self.poll(scan_complete=True)
        with patch.object(self.plc, 'write_point', wraps=self.plc.write_point) as write:
            self.poll(position_trigger=True, foam_trigger=True, rack_working=True, boxing_trigger=True)
        writes = [call.args[0] for call in write.call_args_list if POINTS_BY_NAME[call.args[0]].direction == 'OUT']
        self.assertEqual(set(writes), {'layer_delta_' + axis for axis in axes})
        for axis, value in zip(axes, (1, 2, 3, 4, 5, 6)):
            self.assertEqual(self.plc.read_point('layer_delta_' + axis), value)
        self.assertEqual(self.plc.read_listener_snapshot(), sample(position_trigger=True, scan_complete=True, foam_trigger=True,
                                                                rack_working=True, boxing_trigger=True))

    def test_invalid_rack_read_then_original_does_not_repeat_mes_query(self):
        with patch.object(self.mes, 'get_rack_recipe', wraps=self.mes.get_rack_recipe) as query:
            self.poll(rack_barcode='RACK001', rack_barcode_2='RACK002')
            self.poll(rack_barcode='', rack_barcode_2='NoRead')
            self.poll(rack_barcode='RACK001', rack_barcode_2='RACK002')
            self.assertEqual(query.call_count, 2)
            self.poll(rack_barcode_2='RACK003')
            self.assertEqual(query.call_count, 3)

    def test_repeated_edges_never_repeat_product_upload(self):
        self.poll(rack_barcode='RACK001', rack_barcode_2='RACK002', product_barcode='PROD001')
        self.poll(scan_complete=True)
        with patch.object(self.mes, 'upload_product_barcode', wraps=self.mes.upload_product_barcode) as upload:
            self.poll(rack_working=True)
            self.poll(rack_working=False, product_barcode='NoRead')
            self.poll(rack_working_2=True, product_barcode='PROD001')
            self.poll(rack_working_2=False)
            self.poll(rack_working=True)
            self.assertEqual(upload.call_count, 1)
            self.poll(rack_working=False, scan_complete=False, product_barcode='PROD002')
            self.poll(scan_complete=True)
            self.poll(rack_working_2=True)
            self.assertEqual(upload.call_count, 2)
        self.assertEqual(Product.objects.get(product_code='PROD001').rack.rack_code, 'RACK001')
        self.assertEqual(Product.objects.get(product_code='PROD002').rack.rack_code, 'RACK002')

    def test_waiting_upload_does_not_enqueue_duplicate_product(self):
        from apps.mes.remote_client import RemotePending
        self.poll(rack_barcode='RACK001', rack_barcode_2='RACK002', product_barcode='PROD001')
        self.poll(scan_complete=True)
        with patch.object(self.service, '_product_trigger', side_effect=RemotePending):
            self.poll(rack_working=True)
            self.poll(rack_working=False)
            cycle = self.poll(rack_working_2=True)
        queued = [job for job in cycle.io_state['listener_queue'] if job['trigger'] == 'mark_trigger']
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]['data']['rack_slot'], 1)

    def test_failed_upload_not_automatically_resubmitted_for_unchanged_code(self):
        self.poll(rack_barcode='RACK001', product_barcode='PROD001')
        self.poll(scan_complete=True)
        with patch.object(self.mes, 'upload_product_barcode', return_value={'success': False, 'error': 'test failure'}) as upload:
            self.poll(rack_working=True)
            self.poll(rack_working=False)
            self.poll(rack_working=True)
            self.assertEqual(upload.call_count, 1)

    def test_empty_and_noread_barcodes_do_not_flood_logs_or_idle_saves(self):
        from apps.devices.models import PLCListenerLog
        # Startup poll in setUp established empty baseline; repeated empty/NoRead polls must not spam logs.
        PLCListenerLog.objects.all().delete()
        with patch.object(self.service, '_save_io', wraps=self.service._save_io) as save_io:
            for _ in range(5):
                self.poll()
            for invalid in ('', 'NoRead', '', 'NoRead'):
                self.poll(rack_barcode=invalid, rack_barcode_2=invalid, product_barcode=invalid)
        self.assertEqual(PLCListenerLog.objects.filter(category='plc').count(), 0)
        self.assertEqual(save_io.call_count, 0)

        # After reading valid codes, clearing to empty/NoRead logs at most once per point, never per poll.
        self.poll(rack_barcode='RACK001', rack_barcode_2='RACK002')
        PLCListenerLog.objects.all().delete()
        self.poll(rack_barcode='', rack_barcode_2='NoRead')
        after_clear = PLCListenerLog.objects.filter(event_code='plc.input_changed').count()
        self.assertEqual(after_clear, 2)
        with patch.object(self.service, '_save_io', wraps=self.service._save_io) as save_io:
            for invalid in ('', 'NoRead', '', 'NoRead'):
                self.poll(rack_barcode=invalid, rack_barcode_2=invalid)
        self.assertEqual(PLCListenerLog.objects.filter(event_code='plc.input_changed').count(), after_clear)
        self.assertEqual(save_io.call_count, 0)
        observed = self.service.active_cycle().io_state['listener_inputs']
        self.assertEqual((observed['rack_barcode'], observed['rack_barcode_2']), ('RACK001', 'RACK002'))
