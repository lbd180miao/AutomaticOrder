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
    def test_deferred_scans_survive_restart_and_recover_same_code_in_each_slot(self):
        import json
        for slot in (1, 2):
            with self.subTest(slot=slot):
                working = 'rack_working_2' if slot == 2 else 'rack_working'
                field = 'rack_barcode_2' if slot == 2 else 'rack_barcode'
                observed = {}
                baseline = sample(**{working: True})
                collect_events(observed, [baseline], initialize=True)
                staged, _ = collect_events(observed, [{**baseline, field: None, 'scan_complete': True}])
                self.assertEqual(staged[0]['trigger'], 'local_stage')
                original_id = staged[0]['data']['product_scan_id']
                restored = json.loads(json.dumps(observed))
                jobs, _ = collect_events(restored, [{**baseline, 'scan_complete': True}], initialize=True)
                self.assertEqual([job['trigger'] for job in jobs], ['rack_trigger', 'mark_trigger'])
                self.assertEqual(jobs[1]['data']['product_scan_id'], original_id)
                self.assertEqual(jobs[1]['data']['rack_slot'], slot)
                self.assertEqual(jobs[1]['data']['rack_barcode'], baseline[field])
                self.assertEqual(collect_events(restored, [{**baseline, 'scan_complete': True}])[0], [])

    def test_mes_feedback_addresses_can_be_configured(self):
        from apps.devices.plc_db100 import DEFAULT_POINTS_BY_NAME, validate_db_mapping
        expected = {'rack_done': (70, 5), 'rack_result': (70, 6),
                    'mes_upload_done': (96, 2), 'mes_upload_success': (96, 3)}
        overrides = {}
        for index, (name, address) in enumerate(expected.items()):
            point = DEFAULT_POINTS_BY_NAME[name]
            self.assertEqual((point.offset, point.bit), address)
            self.assertEqual((point.data_type, point.direction), ('BOOL', 'OUT'))
            overrides[name] = {'offset': 300, 'bit': index}
        profile = validate_db_mapping(3, overrides)
        for index, name in enumerate(expected):
            point = profile.points_by_name[name]
            self.assertEqual((point.offset, point.bit), (300, index))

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
        # Edge/state bits establish baselines on initialize; 3D triggers fire on True once and latch until False.
        jobs, msgs = collect_events(self.observed, [sample(**dict.fromkeys(TRIGGERS, True))], initialize=True)
        self.assertEqual([(j['trigger'], j['data']['rack_slot']) for j in jobs],
                         [('position_trigger', 1), ('position_trigger', 2)])
        self.assertTrue(any('收到3D定位触发1' in m and '料架1进行3D拍照' in m for _, m in msgs))
        self.assertTrue(any('收到3D定位触发2' in m and '料架2进行3D拍照' in m for _, m in msgs))
        # Second initialize while still latched high does not duplicate already-handled 3D pulses.
        jobs2, _ = collect_events(self.observed, [sample(**dict.fromkeys(TRIGGERS, True))], initialize=True)
        self.assertEqual(jobs2, [])

    def test_buffered_pulses_are_not_lost(self):
        jobs, _ = collect_events(self.observed, [sample(position_trigger=True), sample(), sample(position_trigger=True)])
        self.assertEqual([job['trigger'] for job in jobs], ['position_trigger', 'position_trigger'])

    def test_retired_foam_edges_never_enqueue(self):
        jobs, messages = collect_events(self.observed, [sample(foam_trigger=True), sample(), sample(foam_trigger=True)])
        self.assertEqual(jobs, [])
        self.assertEqual(messages, [])

    def test_invalid_current_rack_does_not_use_cached_rack(self):
        jobs = self.events(rack_barcode_2='NoRead', rack_working_2=True)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]['trigger'], 'local_stage')
        self.assertEqual(jobs[0]['data']['rack_slot'], 2)
        self.assertEqual(jobs[0]['data']['rack_barcode'], '')
        self.assertEqual(jobs[0]['data']['product_barcode'], 'PROD001')
        self.assertTrue(jobs[0]['data']['rack_round'].startswith('local:'))
        self.assertTrue(jobs[0]['data']['rack_round'].endswith(':2'))
        self.assertEqual(self.observed['rack_barcode_2'], '')
        self.assertFalse(self.observed['product_pending'])

    def test_reset_keywords_clear_rack_codes_without_events_and_rearm_same_code(self):
        original_product = self.observed['product_barcode']
        for keyword in ('', '   ', 'NoRead', 'nOrEaD', 'ABCD', 'abcd', '  AbCd  ', '空料架'):
            with self.subTest(keyword=keyword):
                self.assertEqual(self.events(product_barcode=keyword, rack_barcode=keyword,
                                             rack_barcode_2=keyword), [])
                self.assertEqual(self.observed['product_barcode'], original_product)
                self.assertEqual(self.observed['rack_barcode'], '')
                self.assertEqual(self.observed['rack_barcode_2'], '')
                jobs = self.events()
                self.assertEqual(
                    [(j['trigger'], j['data']['rack_slot'], j['data']['rack_barcode']) for j in jobs],
                    [('rack_trigger', 1, 'RACK001'), ('rack_trigger', 2, 'RACK002')],
                )
                self.assertEqual(self.events(), [])

    def test_rack_reset_keywords_support_buffered_pulse_slot_isolation_and_decode_none(self):
        # Buffered 1-second ABCD reset followed by the same rack barcode re-arms slot 1 only.
        jobs, msgs = collect_events(self.observed, [
            sample(rack_barcode='RACK001', rack_barcode_2='RACK002'),
            sample(rack_barcode='ABCD', rack_barcode_2='RACK002'),
            sample(rack_barcode='ABCD', rack_barcode_2='RACK002'),
            sample(rack_barcode='RACK001', rack_barcode_2='RACK002'),
        ])
        self.assertEqual(
            [(j['trigger'], j['data']['rack_slot'], j['data']['rack_barcode']) for j in jobs],
            [('rack_trigger', 1, 'RACK001')],
        )
        reset_logs = [m for cat, m in msgs if cat == 'rack' and '重置关键字' in m]
        self.assertEqual(len(reset_logs), 1)
        self.assertIn('ABCD', reset_logs[0])

        # Transient PLC decode error (None) must NOT reset observed rack codes.
        self.assertEqual(self.events(rack_barcode=None, rack_barcode_2=None), [])
        self.assertEqual(self.observed['rack_barcode'], 'RACK001')
        self.assertEqual(self.observed['rack_barcode_2'], 'RACK002')
        self.assertEqual(self.events(rack_barcode='RACK001', rack_barcode_2='RACK002'), [])

        # Barcodes merely containing ABCD (not equal to ABCD) remain valid rack codes.
        jobs = self.events(rack_barcode='ABCD1234')
        self.assertEqual(
            [(j['trigger'], j['data']['rack_slot'], j['data']['rack_barcode']) for j in jobs],
            [('rack_trigger', 1, 'ABCD1234')],
        )

    def test_abcd_rack_code_stages_product_locally_and_backfills_on_real_rack(self):
        observed = {}
        collect_events(observed, [sample(rack_barcode='RACK001', rack_working=True)], initialize=True)
        # During PLC's 1-second ABCD reset window, a product scan must stage locally, never bind to ABCD.
        jobs, _ = collect_events(observed, [
            sample(rack_barcode='ABCD', product_barcode='PROD001', scan_complete=True, rack_working=True),
        ])
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]['trigger'], 'local_stage')
        self.assertEqual(jobs[0]['data']['rack_barcode'], '')
        self.assertEqual(observed['rack_barcode'], '')
        # Real rack arrives (even the same RACK001): triggers rack query and backfills PROD001.
        jobs2, _ = collect_events(observed, [
            sample(rack_barcode='RACK001', product_barcode='PROD001', scan_complete=True, rack_working=True),
        ])
        self.assertEqual([j['trigger'] for j in jobs2], ['rack_trigger', 'mark_trigger'])
        self.assertEqual(jobs2[1]['data']['rack_barcode'], 'RACK001')
        self.assertEqual(jobs2[1]['data']['product_barcode'], 'PROD001')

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
        read.assert_called_once_with(2, 142, 70)
        self.assertEqual(values, sample(**dict.fromkeys(TRIGGERS, True)))

    def test_short_read_rejected(self):
        plc = PLCAdapter(MemoryPLCTransport())
        with patch.object(plc.transport, 'read', return_value=b'\0' * 69):
            with self.assertRaises(ConnectionError):
                plc.read_listener_snapshot()

    def test_scan_address_and_post_edge_read_get_actual_barcode(self):
        from apps.devices.plc_db100 import encode_value
        scan = POINTS_BY_NAME['scan_complete']
        self.assertEqual((scan.offset, scan.bit, scan.data_type), (164, 0, 'BOOL'))
        plc = PLCAdapter(MemoryPLCTransport())
        plc.write_point('product_barcode', 'OLD')
        plc.read_listener_snapshot()  # Establish low baseline.
        plc.write_point('scan_complete', True)
        original_read = plc.transport.read

        def read(db, offset, size):
            data = original_read(db, offset, size)
            if (offset, size) == (142, 70):
                plc.transport.write(db, 142, encode_value(POINTS_BY_NAME['product_barcode'], 'ACTUAL'))
            return data

        with patch.object(plc.transport, 'read', side_effect=read) as reads:
            snapshot = plc.read_listener_snapshot()
        self.assertEqual([call.args for call in reads.call_args_list], [(2, 142, 70), (2, 142, 22)])
        self.assertEqual(snapshot['product_barcode'], 'ACTUAL')
        self.assertTrue(snapshot['scan_complete'])
        with patch.object(plc.transport, 'read', wraps=original_read) as reads:
            plc.read_listener_snapshot()
        reads.assert_called_once_with(2, 142, 70)

    def test_failed_post_edge_read_is_retried(self):
        plc = PLCAdapter(MemoryPLCTransport())
        plc.read_listener_snapshot()
        plc.write_point('product_barcode', 'PROD001')
        plc.write_point('scan_complete', True)
        block = bytes(plc.transport.buffer[142:212])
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
        for name in ('foam_passed', 'workstation_locked'):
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
        from apps.devices.plc_db100 import DB_SIZE, rack_z_point_names
        self.assertEqual(DB_SIZE, 212)
        self.assertEqual([POINTS_BY_NAME[name].offset for name in rack_z_point_names(1)],
                         [102, 106, 110, 114, 118])
        self.assertEqual([POINTS_BY_NAME[name].offset for name in rack_z_point_names(2)],
                         [122, 126, 130, 134, 138])
        self.assertEqual((POINTS_BY_NAME['position_trigger'].offset, POINTS_BY_NAME['position_trigger'].bit), (210, 3))
        self.assertEqual((POINTS_BY_NAME['position_trigger_2'].offset, POINTS_BY_NAME['position_trigger_2'].bit), (211, 1))
        plc = PLCAdapter(MemoryPLCTransport())
        for name, value in sample().items():
            plc.write_point(name, value)
        for name in rack_z_point_names(1) + rack_z_point_names(2):
            plc.write_point(name, 1.25)
            self.assertEqual(plc.read_point(name), 1.25)
        plc.tick_heartbeat()
        plc.write_point('rack_type_code', 2)
        plc.write_point('rack_type_code_2', 3)
        self.assertEqual(plc.read_point('rack_type_code'), 2)
        self.assertEqual(plc.read_point('rack_type_code_2'), 3)
        self.assertEqual(plc.read_listener_snapshot(), sample())

    def test_sustained_rack_working_binds_on_each_scan_complete_rising_edge(self):
        observed = {}
        # Baseline: rack_working is already True continuously; scan_complete is False.
        jobs, _ = collect_events(observed, [sample(rack_working=True)], initialize=True)
        self.assertEqual([j['trigger'] for j in jobs], ['rack_trigger', 'rack_trigger'])

        # Product 1: scan_complete rises while rack_working stays True -> binds immediately.
        jobs, msgs = collect_events(observed, [sample(product_barcode='PROD001', scan_complete=True, rack_working=True)])
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]['trigger'], 'mark_trigger')
        self.assertEqual(jobs[0]['source_signal'], 'rack_working')
        self.assertEqual(jobs[0]['data']['rack_slot'], 1)
        self.assertEqual(jobs[0]['data']['rack_barcode'], 'RACK001')
        self.assertEqual(jobs[0]['data']['product_barcode'], 'PROD001')
        self.assertTrue(any('扫码完成 164.0 0→1' in m for _, m in msgs))

        # Sustained high on both bits must never re-bind.
        for _ in range(5):
            jobs, _ = collect_events(observed, [sample(product_barcode='PROD001', scan_complete=True, rack_working=True)])
            self.assertEqual(jobs, [])

        # Reset scan_complete while rack_working stays True -> still no event.
        jobs, _ = collect_events(observed, [sample(product_barcode='PROD002', scan_complete=False, rack_working=True)])
        self.assertEqual(jobs, [])

        # Product 2: scan_complete rises again while rack_working never dropped -> binds immediately.
        jobs, _ = collect_events(observed, [sample(product_barcode='PROD002', scan_complete=True, rack_working=True)])
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]['data']['product_barcode'], 'PROD002')
        self.assertEqual(jobs[0]['data']['rack_barcode'], 'RACK001')

        # Same-code rescan while rack_working stays True -> binds again with a new scan id.
        collect_events(observed, [sample(product_barcode='PROD002', scan_complete=False, rack_working=True)])
        jobs2, _ = collect_events(observed, [sample(product_barcode='PROD002', scan_complete=True, rack_working=True)])
        self.assertEqual(len(jobs2), 1)
        self.assertEqual(jobs2[0]['data']['product_barcode'], 'PROD002')
        self.assertNotEqual(jobs2[0]['data']['product_scan_id'], jobs[0]['data']['product_scan_id'])

    def test_sustained_rack_working_switch_and_both_high_ambiguity(self):
        observed = {}
        collect_events(observed, [sample(rack_working=True)], initialize=True)
        first, = collect_events(observed, [sample(product_barcode='PROD001', scan_complete=True, rack_working=True)])[0]
        self.assertEqual(first['data']['rack_slot'], 1)

        # Switching active rack without a new scan must not re-bind the already bound product.
        jobs, _ = collect_events(observed, [sample(product_barcode='PROD001', scan_complete=False,
                                                   rack_working=False, rack_working_2=True)])
        self.assertEqual(jobs, [])

        # Next scan while rack_working_2 stays True binds to slot 2.
        second, = collect_events(observed, [sample(product_barcode='PROD002', scan_complete=True,
                                                   rack_working=False, rack_working_2=True)])[0]
        self.assertEqual(second['data']['rack_slot'], 2)
        self.assertEqual(second['data']['rack_barcode'], 'RACK002')
        self.assertEqual(second['data']['product_barcode'], 'PROD002')

        # If both working signals stay True simultaneously when scan_complete rises -> alarm and do not bind.
        collect_events(observed, [sample(scan_complete=False, rack_working=True, rack_working_2=True)])
        jobs, messages = collect_events(observed, [sample(product_barcode='PROD003', scan_complete=True,
                                                          rack_working=True, rack_working_2=True)])
        self.assertEqual(jobs, [])
        self.assertTrue(any('同时为高' in message for _, message in messages))

    def test_startup_both_scan_and_working_high_never_binds(self):
        observed = {}
        jobs, _ = collect_events(observed, [sample(scan_complete=True, rack_working=True)], initialize=True)
        self.assertEqual([j['trigger'] for j in jobs], ['rack_trigger', 'rack_trigger'])
        jobs, _ = collect_events(observed, [sample(scan_complete=True, rack_working=True)])
        self.assertEqual(jobs, [])

    def test_sustained_working_orders_mark_before_boxing_in_same_sample(self):
        observed = {}
        collect_events(observed, [sample(rack_working=True)], initialize=True)
        jobs, _ = collect_events(observed, [sample(product_barcode='PROD001', scan_complete=True,
                                                   rack_working=True, boxing_trigger=True)])
        self.assertEqual([j['trigger'] for j in jobs], ['mark_trigger', 'boxing_trigger'])

    def test_sustained_working_invalid_product_or_rack_does_not_bind(self):
        observed = {}
        collect_events(observed, [sample(rack_working=True)], initialize=True)
        # Invalid product cancels pending and never binds or stages.
        jobs, _ = collect_events(observed, [sample(product_barcode='NoRead', scan_complete=True, rack_working=True)])
        self.assertEqual(jobs, [])
        self.assertFalse(observed['product_pending'])
        collect_events(observed, [sample(scan_complete=False, rack_working=True)])
        # Valid product with invalid live rack_barcode stages locally instead of calling MES.
        jobs, _ = collect_events(observed, [sample(product_barcode='PROD001', rack_barcode='NoRead',
                                                   scan_complete=True, rack_working=True)])
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]['trigger'], 'local_stage')
        self.assertEqual(jobs[0]['data']['rack_slot'], 1)
        self.assertEqual(jobs[0]['data']['rack_barcode'], '')
        self.assertEqual(jobs[0]['data']['product_barcode'], 'PROD001')
        self.assertFalse(observed['product_pending'])

    def test_local_staging_round_rotates_only_when_both_working_bits_are_false(self):
        import json
        observed = {}
        collect_events(observed, [sample(rack_barcode='', rack_barcode_2='')], initialize=True)
        # Round 1: slot 1 -> slot 2 -> slot 1 directly (never both False) share round prefix, distinct slots.
        j1, = collect_events(observed, [sample(rack_barcode='', rack_barcode_2='',
                                               product_barcode='PROD001', scan_complete=True, rack_working=True)])[0]
        collect_events(observed, [sample(rack_barcode='', rack_barcode_2='', scan_complete=False, rack_working=True)])
        j2, = collect_events(observed, [sample(rack_barcode='', rack_barcode_2='',
                                               product_barcode='PROD002', scan_complete=True, rack_working=True)])[0]
        collect_events(observed, [sample(rack_barcode='', rack_barcode_2='', scan_complete=False,
                                         rack_working=False, rack_working_2=True)])
        j3, = collect_events(observed, [sample(rack_barcode='', rack_barcode_2='',
                                               product_barcode='PROD003', scan_complete=True,
                                               rack_working=False, rack_working_2=True)])[0]
        # Restart while working=True preserves current local round.
        restored = json.loads(json.dumps(observed))
        collect_events(restored, [sample(rack_barcode='', rack_barcode_2='', scan_complete=False,
                                         rack_working=True, rack_working_2=False)], initialize=True)
        j4, = collect_events(restored, [sample(rack_barcode='', rack_barcode_2='',
                                               product_barcode='PROD004', scan_complete=True,
                                               rack_working=True, rack_working_2=False)])[0]
        self.assertEqual(j1['trigger'], 'local_stage')
        self.assertEqual(j1['data']['rack_round'], j2['data']['rack_round'])
        self.assertNotEqual(j1['data']['rack_round'], j4['data']['rack_round'])
        self.assertNotEqual(j1['data']['rack_round'], j3['data']['rack_round'])
        self.assertEqual(j1['data']['rack_round'].rsplit(':', 2)[0], j3['data']['rack_round'].rsplit(':', 2)[0])

        # Buffered transition through both-False into Round 2 produces a distinct round even in one batch.
        batch_jobs, _ = collect_events(restored, [
            sample(rack_barcode='', rack_barcode_2='', scan_complete=False, rack_working=False, rack_working_2=False),
            sample(rack_barcode='', rack_barcode_2='', product_barcode='PROD005', scan_complete=True,
                   rack_working=True, rack_working_2=False),
            sample(rack_barcode='', rack_barcode_2='', scan_complete=False, rack_working=False, rack_working_2=True),
            sample(rack_barcode='', rack_barcode_2='', product_barcode='PROD006', scan_complete=True,
                   rack_working=False, rack_working_2=True),
        ])
        self.assertEqual([j['trigger'] for j in batch_jobs], ['local_stage', 'local_stage'])
        r2_slot1, r2_slot2 = batch_jobs[0]['data']['rack_round'], batch_jobs[1]['data']['rack_round']
        self.assertNotEqual(r2_slot1, j1['data']['rack_round'])
        self.assertNotEqual(r2_slot2, j3['data']['rack_round'])
        self.assertEqual(r2_slot1.rsplit(':', 2)[0], r2_slot2.rsplit(':', 2)[0])

    def test_toggling_working_state_without_pending_scan_emits_no_spurious_mes_log(self):
        observed = {}
        collect_events(observed, [sample()], initialize=True)
        # Rack 1 becomes active (True) before any product scan -> pure state update, no MES log.
        jobs, messages = collect_events(observed, [sample(rack_working=True)])
        self.assertEqual(jobs, [])
        self.assertEqual(messages, [])
        self.assertEqual(observed['vision_rack_slot'], 1)
        # Switch to Rack 2 (True) without scanning -> pure state update, no MES log.
        jobs, messages = collect_events(observed, [sample(rack_working=False, rack_working_2=True)])
        self.assertEqual(jobs, [])
        self.assertEqual(messages, [])
        self.assertEqual(observed['vision_rack_slot'], 2)


class WorkflowTests(TestCase):
    def test_later_decode_gap_cannot_reassign_an_already_bound_round(self):
        from apps.mes.models import LocalBinding
        self.poll(rack_working=True)
        with patch.object(self.mes, 'upload_product_barcode', return_value={'success': True}):
            self.poll(product_barcode='PROD001', scan_complete=True)
            self.poll(scan_complete=False, rack_barcode='RACK001')
            first = LocalBinding.objects.get(rack_code='RACK001')
            self.poll(rack_barcode='', product_barcode='PROD002', scan_complete=True)
            self.poll(scan_complete=False, rack_barcode='RACK002')
        first.refresh_from_db()
        self.assertEqual(first.rack_code, 'RACK001')
        self.assertEqual(first.bound_product_codes, ['PROD001'])
        self.assertEqual(LocalBinding.objects.get(rack_code='RACK002').bound_product_codes, ['PROD002'])

    def test_multiple_products_before_rack_bind_once_and_preserve_staging_record(self):
        from apps.mes.models import LocalBinding
        self.poll(rack_working=True)
        with patch.object(self.mes, 'upload_product_barcode', return_value={'success': True}) as upload:
            for code in ('PROD001', 'PROD002'):
                self.poll(product_barcode=code, scan_complete=True)
                self.poll(scan_complete=False)
            upload.assert_not_called()
            staged = LocalBinding.objects.get(rack_code='')
            self.assertEqual(staged.product_codes, ['PROD001', 'PROD002'])
            self.poll(rack_barcode='RACK001')
            self.poll()
            self.assertEqual([call.args[:2] for call in upload.call_args_list],
                             [('PROD001', 'RACK001'), ('PROD002', 'RACK001')])
            staged.refresh_from_db()
            self.assertEqual(staged.rack_code, 'RACK001')
            self.assertEqual(staged.bound_product_codes, ['PROD001', 'PROD002'])
            self.assertEqual(LocalBinding.objects.count(), 1)

    def test_deferred_products_never_follow_next_working_round(self):
        self.poll(rack_working=True, product_barcode='PROD001', scan_complete=True)
        self.poll(scan_complete=False, rack_working=False)
        with patch.object(self.mes, 'upload_product_barcode') as upload:
            self.poll(rack_working=True, rack_barcode='RACK002')
            upload.assert_not_called()

    def test_rack_feedback_success_and_failure_for_both_slots(self):
        for slot, field in ((1, 'rack_barcode'), (2, 'rack_barcode_2')):
            with self.subTest(slot=slot):
                with patch.object(self.plc, 'write_point', wraps=self.plc.write_point) as write:
                    self.poll(**{field: f'RACK00{slot}'})
                feedback = [call.args for call in write.call_args_list
                            if call.args[0] in ('rack_result', 'rack_done')]
                self.assertEqual(feedback, [('rack_done', False), ('rack_result', False),
                                            ('rack_result', True), ('rack_done', True)])
                self.assertTrue(self.plc.read_point('rack_done'))
                self.assertTrue(self.plc.read_point('rack_result'))
                with patch.object(self.mes, 'get_rack_recipe', return_value={'success': False, 'error': 'MES 查询失败'}):
                    self.poll(**{field: f'RACK10{slot}'})
                self.assertTrue(self.plc.read_point('rack_done'))
                self.assertFalse(self.plc.read_point('rack_result'))

    def test_boxing_failure_feedback_for_both_slots(self):
        for signal in ('boxing_trigger', 'boxing_trigger_2'):
            with self.subTest(signal=signal):
                self.plc.write_point('mes_upload_success', True)
                with patch.object(self.plc, 'write_point', wraps=self.plc.write_point) as write:
                    self.poll(**{signal: True})
                feedback = [call.args for call in write.call_args_list
                            if call.args[0] in ('mes_upload_success', 'mes_upload_done')]
                self.assertEqual(feedback, [('mes_upload_done', False), ('mes_upload_success', False),
                                            ('mes_upload_success', False), ('mes_upload_done', True)])
                self.assertTrue(self.plc.read_point('mes_upload_done'))
                self.assertFalse(self.plc.read_point('mes_upload_success'))

    def setUp(self):
        from apps.vision.models import RackLocationRecipe
        RackLocationRecipe.objects.create(recipe_name='MES two-layer match', layer_count=2, enabled=True)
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
            self.assertTrue(self.plc.read_point('mes_upload_done'))
            self.assertTrue(self.plc.read_point('mes_upload_success'))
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
        binding1.manual_product_codes = ['PROD002']
        binding1.save(update_fields=['product_codes', 'manual_product_codes'])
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
        from apps.mes.models import LocalBinding
        self.poll(rack_barcode='RACK001', rack_barcode_2='NoRead', product_barcode='PROD001')
        self.poll(scan_complete=True)
        with patch.object(self.mes, 'upload_product_barcode') as upload:
            self.poll(rack_working_2=True)
            upload.assert_not_called()
        self.assertFalse(Product.objects.exists())
        staged = LocalBinding.objects.get(rack_code='')
        self.assertEqual(staged.rack_slot, 2)
        self.assertEqual(staged.product_codes, ['PROD001'])
        self.assertEqual(staged.bound_product_codes, [])

    def test_rack_recipe_writes_separate_type_outputs(self):
        with patch.object(self.plc, 'write_point', wraps=self.plc.write_point) as write:
            self.poll(rack_barcode='RACK001', rack_barcode_2='RACK002')
        outputs = [call.args[0] for call in write.call_args_list]
        self.assertIn('rack_type_code', outputs)
        self.assertIn('rack_type_code_2', outputs)

    def test_visual_events_write_feedback_and_preserve_all_inputs(self):
        from apps.devices.plc_db100 import rack_z_point_names
        axes = ('x', 'y', 'z', 'x2', 'y2', 'z2')
        self.service.vision.calculate_position_offsets.return_value = dict(zip(axes, (1, 2, 3, 4, 5, 6)))
        self.service.vision.calculate_position_offsets.return_value['trajectory_rack_type'] = '3LayerRack'
        self.service.vision.inspect_foam.return_value = (True, None)
        self.poll(rack_barcode='RACK001', rack_barcode_2='RACK002', product_barcode='PROD001')
        self.poll(scan_complete=True)
        with patch.object(self.plc, 'write_point', wraps=self.plc.write_point) as write:
            self.poll(position_trigger=True, foam_trigger=True, rack_working=True, boxing_trigger=True)
        writes = [call.args[0] for call in write.call_args_list if POINTS_BY_NAME[call.args[0]].direction == 'OUT']
        self.assertEqual(set(writes), set(rack_z_point_names(1)) |
                         {'position_done', 'position_success', 'product_mes_upload_done', 'product_mes_upload_success',
                          'mes_upload_done', 'mes_upload_success'})
        self.assertTrue(self.plc.read_point('position_done'))
        self.assertTrue(self.plc.read_point('position_success'))
        self.assertEqual([self.plc.read_point(name) for name in rack_z_point_names(1)],
                         [0.0, 3.0, 6.0, 0.0, 0.0])
        self.assertEqual(self.plc.read_listener_snapshot(), sample(position_trigger=True, scan_complete=True, foam_trigger=True,
                                                                rack_working=True, boxing_trigger=True))

    def test_dual_3d_triggers_route_to_z1_and_z2_and_log_timestamps(self):
        from apps.devices.models import PLCListenerLog
        from apps.devices.plc_db100 import rack_z_point_names
        PLCListenerLog.objects.all().delete()
        # Trigger 1 routes to rack 1 and retains the legacy REAL deviation.
        self.service.vision.calculate_position_offsets.return_value = {
            'trajectory_rack_type': '2LayerRack',
            'x': 1.2, 'y': -2.4, 'z': 3.5, 'x2': 0.0, 'y2': 0.0, 'z2': 0.0,
            'z_compensations': [0.0, 3.5, 0.0, 0.0, 0.0],
        }
        cycle = self.poll(position_trigger=True)
        self.assertEqual([self.plc.read_point(n) for n in rack_z_point_names(1)], [0.0, 3.5, 0.0, 0.0, 0.0])
        self.assertEqual([self.plc.read_point(n) for n in rack_z_point_names(2)], [0.0, 0.0, 0.0, 0.0, 0.0])
        self.assertEqual(cycle.positioning_matrix[0], [1.2, -2.4, 3.5])
        self.assertTrue(PLCListenerLog.objects.filter(
            category='3d', message__contains='收到3D定位触发1（DB2.DBX210.3=True），料架1进行3D拍照').exists())

        # Trigger 2 routes to rack 2; legacy REAL deviations retain fractional parts.
        self.service.vision.calculate_position_offsets.return_value = {
            'trajectory_rack_type': '4LayerRack',
            'x': 0.5, 'y': 0.6, 'z': 1.5, 'x2': 0.0, 'y2': 0.0, 'z2': 0.0,
            'x3': -0.8, 'y3': 0.9, 'z3': -2.25,
            'z_compensations': [0.0, 1.5, 0.0, -2.25, 0.0],
        }
        cycle = self.poll(position_trigger=False, position_trigger_2=True)
        self.assertEqual([self.plc.read_point(n) for n in rack_z_point_names(2)], [0.0, 1.5, 0.0, -2.25, 0.0])
        # Rack 1 Z_1 values remain untouched by Rack 2 write.
        self.assertEqual([self.plc.read_point(n) for n in rack_z_point_names(1)], [0.0, 3.5, 0.0, 0.0, 0.0])
        self.assertEqual(cycle.positioning_matrix[2], [-0.8, 0.9, -2.25])
        self.assertTrue(PLCListenerLog.objects.filter(
            category='3d', message__contains='收到3D定位触发2（DB2.DBX211.1=True），料架2进行3D拍照').exists())

    def test_rack_reset_keywords_skip_mes_and_rearm_same_rack_query(self):
        from apps.core.barcode_validator import BarcodeErrorType, validate_rack_barcode
        from apps.mes.models import LocalBinding

        for keyword in ('', '   ', 'NoRead', 'noread', 'ABCD', 'abcd', '空料架'):
            res = validate_rack_barcode(keyword)
            self.assertFalse(res.is_valid, keyword)
            self.assertEqual(res.error_type, BarcodeErrorType.EMPTY, keyword)
        self.assertTrue(validate_rack_barcode('ABCD1234').is_valid)

        with patch.object(self.mes, 'get_rack_recipe', wraps=self.mes.get_rack_recipe) as query:
            self.poll(rack_barcode='RACK001', rack_barcode_2='RACK002')
            self.assertEqual(query.call_count, 2)
            # Unchanged rack codes never repeat MES query.
            self.poll(rack_barcode='RACK001', rack_barcode_2='RACK002')
            self.assertEqual(query.call_count, 2)
            # Reset keywords (ABCD, NoRead, empty) never query MES, and re-arm the same barcode.
            self.poll(rack_barcode='ABCD', rack_barcode_2='NoRead')
            self.poll(rack_barcode='abcd', rack_barcode_2='')
            self.assertEqual(query.call_count, 2)
            self.poll(rack_barcode='RACK001', rack_barcode_2='RACK002')
            self.assertEqual(query.call_count, 4)
            # Resetting slot 1 with empty string only re-arms slot 1.
            self.poll(rack_barcode='', rack_barcode_2='RACK002')
            self.poll(rack_barcode='RACK001', rack_barcode_2='RACK002')
            self.assertEqual(query.call_count, 5)
            # Boxing while rack_barcode is ABCD must never call MES.
            with patch.object(self.mes, 'upload_boxing_result') as boxing_upload:
                self.poll(rack_barcode='ABCD', boxing_trigger=True)
                boxing_upload.assert_not_called()
            self.assertEqual(query.call_count, 5)
            self.assertFalse(LocalBinding.objects.filter(rack_code__iexact='ABCD').exists())

    def test_abcd_reset_reuses_same_rack_and_preserves_sealed_ok_history(self):
        from apps.mes.models import LocalBinding

        self.mes.client = SimulatedMesClient(recipe_overrides={'total_quantity': 1})
        self.poll(rack_barcode='RACK001', product_barcode='PROD001', rack_working=True)
        self.poll(scan_complete=True)
        with patch.object(self.mes, 'upload_boxing_result', return_value={'success': True, 'bin_code': 'BIN-R1'}):
            self.poll(boxing_trigger=True)
        self.poll(boxing_trigger=False, scan_complete=False, rack_working=False)

        # PLC resets rack_barcode to ABCD for 1s, then scans the exact same RACK001 again.
        with patch.object(self.mes, 'get_rack_recipe', wraps=self.mes.get_rack_recipe) as query:
            self.poll(rack_barcode='ABCD')
            query.assert_not_called()
            self.poll(rack_barcode='RACK001')
            query.assert_called_once()

        rows = list(LocalBinding.objects.filter(rack_code='RACK001').order_by('pk'))
        self.assertEqual(len(rows), 2)
        self.assertEqual((rows[0].seal_status, rows[0].bin_code), (LocalBinding.SealStatus.OK, 'BIN-R1'))
        self.assertEqual((rows[1].seal_status, rows[1].bin_code), (LocalBinding.SealStatus.UNSEALED, ''))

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

    def test_empty_and_noread_changes_are_logged_without_idle_saves(self):
        from apps.devices.models import PLCListenerLog
        # Repeated values do not log; every actual empty/NoRead transition does.
        PLCListenerLog.objects.all().delete()
        with patch.object(self.service, '_save_io', wraps=self.service._save_io) as save_io:
            for _ in range(5):
                self.poll()
            for invalid in ('', 'NoRead', '', 'NoRead'):
                self.poll(rack_barcode=invalid, rack_barcode_2=invalid, product_barcode=invalid)
        self.assertEqual(PLCListenerLog.objects.filter(category='plc').count(), 9)
        self.assertEqual(save_io.call_count, 0)

        # After reading valid codes, clearing to empty/NoRead/ABCD resets once and never saves during idle polls.
        self.poll(rack_barcode='RACK001', rack_barcode_2='RACK002')
        PLCListenerLog.objects.all().delete()
        self.poll(rack_barcode='', rack_barcode_2='NoRead')
        after_clear = PLCListenerLog.objects.filter(event_code='plc.input_changed').count()
        self.assertEqual(after_clear, 2)
        with patch.object(self.service, '_save_io', wraps=self.service._save_io) as save_io:
            for invalid in ('', 'NoRead', 'ABCD', '', 'NoRead', 'abcd'):
                self.poll(rack_barcode=invalid, rack_barcode_2=invalid)
        self.assertEqual(PLCListenerLog.objects.filter(event_code='plc.input_changed').count(), after_clear + 11)
        self.assertEqual(save_io.call_count, 0)
        observed = self.service.active_cycle().io_state['listener_inputs']
        self.assertEqual((observed['rack_barcode'], observed['rack_barcode_2']), ('', ''))

    def test_outer_plc_sustained_rack_working_calls_mes_bind_on_each_scan(self):
        from apps.devices.models import PLCListenerLog
        PLCListenerLog.objects.all().delete()
        # Simulate outer real PLC where rack_working (DB2.DBX68.7) stays True across products.
        self.poll(rack_barcode='RACK001', rack_barcode_2='RACK002', rack_working=True)
        with patch.object(self.mes, 'upload_product_barcode', wraps=self.mes.upload_product_barcode) as upload:
            self.poll(product_barcode='PROD001', scan_complete=True)
            self.poll(product_barcode='PROD001', scan_complete=True)  # sustained high must not repeat
            self.poll(scan_complete=False)
            self.poll(product_barcode='PROD002', scan_complete=True)
            # Switch active rack to slot 2 and keep rack_working_2 sustained True.
            self.poll(scan_complete=False, rack_working=False, rack_working_2=True)
            self.poll(product_barcode='PROD003', scan_complete=True)
            self.assertEqual(
                [call.args[:2] for call in upload.call_args_list],
                [('PROD001', 'RACK001'), ('PROD002', 'RACK001'), ('PROD003', 'RACK002')],
            )
        self.assertEqual(Product.objects.get(product_code='PROD001').rack.rack_code, 'RACK001')
        self.assertEqual(Product.objects.get(product_code='PROD002').rack.rack_code, 'RACK001')
        self.assertEqual(Product.objects.get(product_code='PROD003').rack.rack_code, 'RACK002')
        self.assertTrue(
            PLCListenerLog.objects.filter(category='mes', message__contains='扫码完成 164.0 0→1').exists()
        )

    def test_local_staging_without_rack_codes_groups_per_slot_and_rotates_on_both_false(self):
        from apps.mes.models import LocalBinding

        with patch.object(self.mes, 'upload_product_barcode') as upload:
            # Round 1 - Slot 1 working True: PROD001, PROD002, PROD003 saved into 1 row.
            self.poll(rack_barcode='', rack_barcode_2='', rack_working=True, rack_working_2=False)
            for code in ('PROD001', 'PROD002', 'PROD003'):
                self.poll(product_barcode=code, scan_complete=True)
                self.poll(scan_complete=False)

            # Round 1 - Direct switch to Slot 2 working True: PROD004, PROD005 saved into 1 row.
            self.poll(rack_working=False, rack_working_2=True)
            for code in ('PROD004', 'PROD005'):
                self.poll(product_barcode=code, scan_complete=True)
                self.poll(scan_complete=False)

            # Round 1 - Direct switch back to Slot 1 (without both False): PROD006 appends to Round 1 Slot 1.
            self.poll(rack_working=True, rack_working_2=False)
            self.poll(product_barcode='PROD006', scan_complete=True)
            self.poll(scan_complete=False)

            # Both working signals False -> end Round 1 and advance to Round 2.
            self.poll(rack_working=False, rack_working_2=False)

            # Round 2 - Slot 1 working True -> new row; Slot 2 working True -> new row.
            self.poll(rack_working=True, rack_working_2=False)
            for code in ('PROD007', 'PROD008'):
                self.poll(product_barcode=code, scan_complete=True)
                self.poll(scan_complete=False)

            self.poll(rack_working=False, rack_working_2=True)
            self.poll(product_barcode='PROD009', scan_complete=True)
            self.poll(scan_complete=False)

            upload.assert_not_called()

        self.assertFalse(Product.objects.exists())
        rows = list(LocalBinding.objects.order_by('pk'))
        self.assertEqual(len(rows), 5)
        self.assertEqual(
            [(r.rack_code, r.rack_slot, r.product_codes, r.bound_product_codes, r.seal_status) for r in rows],
            [
                ('', 1, ['PROD001', 'PROD002', 'PROD003'], [], LocalBinding.SealStatus.UNSEALED),
                ('', 2, ['PROD004', 'PROD005'], [], LocalBinding.SealStatus.UNSEALED),
                ('', 1, ['PROD006'], [], LocalBinding.SealStatus.UNSEALED),
                ('', 1, ['PROD007', 'PROD008'], [], LocalBinding.SealStatus.UNSEALED),
                ('', 2, ['PROD009'], [], LocalBinding.SealStatus.UNSEALED),
            ],
        )

    def test_local_staging_with_both_false_between_slots_creates_separate_rows(self):
        from apps.mes.models import LocalBinding

        with patch.object(self.mes, 'upload_product_barcode') as upload:
            self.poll(rack_barcode='', rack_barcode_2='', rack_working=True, rack_working_2=False)
            self.poll(product_barcode='PROD101', scan_complete=True)
            self.poll(scan_complete=False)
            self.poll(product_barcode='PROD102', scan_complete=True)
            self.poll(scan_complete=False)

            # Idle (both False) between slot 1 and slot 2
            self.poll(rack_working=False, rack_working_2=False)

            self.poll(rack_working=False, rack_working_2=True)
            self.poll(product_barcode='PROD201', scan_complete=True)
            self.poll(scan_complete=False)

            # Idle (both False) before next round
            self.poll(rack_working=False, rack_working_2=False)

            self.poll(rack_working=True, rack_working_2=False)
            self.poll(product_barcode='PROD301', scan_complete=True)
            self.poll(scan_complete=False)
            upload.assert_not_called()

        rows = list(LocalBinding.objects.order_by('pk'))
        self.assertEqual(
            [(r.rack_slot, r.product_codes) for r in rows],
            [(1, ['PROD101', 'PROD102']), (2, ['PROD201']), (1, ['PROD301'])],
        )

    def test_mes_failure_with_rack_code_and_mixed_rackless_slot_both_stage_locally(self):
        from apps.mes.models import LocalBinding

        self.poll(rack_barcode='RACK001', rack_barcode_2='', rack_working=True, rack_working_2=False)
        with patch.object(
            self.mes,
            'upload_product_barcode',
            side_effect=[{'success': False, 'error': 'MES offline'}, {'success': True}],
        ) as upload:
            self.poll(product_barcode='PROD001', scan_complete=True)
            self.poll(scan_complete=False)
            self.poll(product_barcode='PROD002', scan_complete=True)
            self.poll(scan_complete=False)
            # Switch to slot 2 which has no rack_barcode_2 -> staged locally without calling MES.
            self.poll(rack_working=False, rack_working_2=True)
            self.poll(product_barcode='PROD003', scan_complete=True)
            self.poll(scan_complete=False)
            self.assertEqual(upload.call_count, 2)

        rack1_row = LocalBinding.objects.get(rack_code='RACK001')
        self.assertEqual(rack1_row.product_codes, ['PROD001', 'PROD002'])
        self.assertEqual(rack1_row.bound_product_codes, ['PROD002'])
        self.assertEqual(rack1_row.pending_product_codes, ['PROD001'])

        slot2_row = LocalBinding.objects.get(rack_code='')
        self.assertEqual(slot2_row.rack_slot, 2)
        self.assertEqual(slot2_row.product_codes, ['PROD003'])
        self.assertEqual(slot2_row.bound_product_codes, [])

    def test_both_racks_publish_mes_result_before_shared_completion(self):
        self.poll(rack_barcode='RACK001', rack_barcode_2='RACK002', product_barcode='PROD001')
        for slot, success in ((1, True), (2, False)):
            self.poll(scan_complete=False, rack_working=False, rack_working_2=False)
            self.plc.transport.buffer[70] = 0b11100111
            with patch.object(self.mes, 'upload_product_barcode', return_value={'success': success}), patch.object(self.plc, 'write_point', wraps=self.plc.write_point) as write:
                self.poll(scan_complete=True, **{('rack_working' if slot == 1 else 'rack_working_2'): True})
            feedback = [c.args for c in write.call_args_list if c.args[0].startswith('product_mes_upload_')]
            self.assertEqual(feedback[:2], [('product_mes_upload_done', False), ('product_mes_upload_success', False)])
            self.assertEqual(feedback[-2:], [('product_mes_upload_success', success), ('product_mes_upload_done', True)])
            self.assertEqual(self.plc.transport.buffer[70] & ~24, 0b11100111)

    def test_position_failure_publishes_ng_and_completion(self):
        from apps.devices.plc_db100 import rack_z_point_names
        self.service.vision.calculate_position_offsets.side_effect = RuntimeError('camera offline')
        for slot, trigger in ((1, 'position_trigger'), (2, 'position_trigger_2')):
            with self.subTest(rack_slot=slot):
                for rack in (1, 2):
                    for name in rack_z_point_names(rack):
                        self.plc.write_point(name, 12.5)
                self.plc.transport.buffer[71] = 0b11111001
                self.poll(**{trigger: True})
                self.assertEqual([self.plc.read_point(n) for n in rack_z_point_names(slot)], [999.0] * 5)
                self.assertEqual([self.plc.read_point(n) for n in rack_z_point_names(3-slot)], [12.5] * 5)
                self.assertTrue(self.plc.read_point('position_done'))
                self.assertFalse(self.plc.read_point('position_success'))
                self.assertEqual(self.plc.transport.buffer[71] & ~6, 0b11111001)
                self.poll(**{trigger: False})

    def test_shared_feedback_addresses_match_real_contract(self):
        for name, address in {
            'position_done': (71, 1), 'position_success': (71, 2),
            'product_mes_upload_done': (70, 3), 'product_mes_upload_success': (70, 4),
            'foam_done': (96, 0), 'foam_ok': (96, 1),
        }.items():
            self.assertEqual((POINTS_BY_NAME[name].offset, POINTS_BY_NAME[name].bit), address)

    def test_pending_mes_blocks_other_rack_shared_feedback(self):
        from apps.mes.remote_client import RemotePending
        self.poll(rack_barcode='RACK001', rack_barcode_2='RACK002', product_barcode='PROD001')
        with patch.object(self.service, '_product_trigger', side_effect=RemotePending) as execute:
            self.poll(scan_complete=True, rack_working=True)
            self.poll(scan_complete=False, rack_working=False)
            cycle = self.poll(scan_complete=True, rack_working_2=True)
        jobs = [j for j in cycle.io_state['listener_queue'] if j['trigger'] == 'mark_trigger']
        self.assertEqual(len(jobs), 2)
        self.assertTrue(jobs[0].get('feedback_cleared'))
        self.assertFalse(jobs[1].get('feedback_cleared', False))
        self.assertFalse(self.plc.read_point('product_mes_upload_done'))

    def test_reset_failure_retries_before_starting_position_or_mes(self):
        for trigger, done, method in (
            ('position_trigger', 'position_done', '_position_trigger'),
            ('mark_trigger', 'product_mes_upload_done', '_product_trigger'),
        ):
            cycle = self.service.active_cycle()
            cycle.io_state['listener_queue'] = [{'trigger': trigger, 'data': {'rack_slot': 1},
                                                'accepted_at': 'test', 'consumed': True}]
            cycle.save(update_fields=['io_state'])
            self.plc.write_point(done, True)
            original = self.plc.write_point
            def fail_reset(name, value):
                if name == done and value is False:
                    raise ConnectionError('reset offline')
                return original(name, value)
            with patch.object(self.plc, 'write_point', side_effect=fail_reset), patch.object(self.service, method) as execute:
                self.service._dispatch(cycle, self.plc.read_listener_snapshot())
                execute.assert_not_called()
            self.assertEqual(len(cycle.io_state['listener_queue']), 1)
            self.assertTrue(self.plc.read_point(done))
            def started(*args):
                self.assertFalse(self.plc.read_point(done))
                return True
            with patch.object(self.service, method, side_effect=started) as execute:
                self.service._dispatch(cycle, self.plc.read_listener_snapshot())
                execute.assert_called_once()
            self.assertEqual(cycle.io_state['listener_queue'], [])
