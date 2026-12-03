import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase, override_settings

from apps.mes.models import LocalBinding
from apps.workflow.models import StationCycle
from apps.workflow.plc_inputs import collect_events
from .process_snapshot import enabled, local_snapshot, inspection_snapshot


class ProcessSnapshotTests(TestCase):
    def test_inspection_api_returns_one_snapshot_for_both_panels(self):
        import time
        with tempfile.TemporaryDirectory() as directory, override_settings(DATA_DIR=Path(directory)), \
                patch('apps.devices.health.snapshot', return_value={'devices': []}), \
                patch('apps.workflow.listener.listener_running', return_value=True), \
                patch('apps.workflow.listener.input_status', return_value={
                    'sampled_at': time.monotonic(), 'values': {
                        'rack_barcode': 'NEW', 'product_barcode': 'P2', 'rack_working': True,
                    },
                }), \
                patch('apps.devices.plc_simulation.is_enabled', return_value=False), \
                patch('apps.devices.plc_simulation.is_real_plc_auto', return_value=False):
            response = self.client.get('/devices/api/health/?view=inspection&process=1')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['inputs']['values']['rack_barcode'], data['process']['racks'][0]['rack_code'])
        self.assertEqual(data['process']['barcodes']['product_barcode'], 'P2')
        self.assertFalse(data['process']['stale'])

    def test_live_rack_change_updates_both_panels_without_old_products(self):
        StationCycle.objects.create(io_state={'listener_inputs': {
            'process_round_1': 'old:1', 'process_code_1': 'OLD',
        }})
        LocalBinding.objects.create(rack_code='OLD', rack_round='old:1', product_codes=['P1'])
        data = inspection_snapshot({'values': {
            'rack_barcode': 'NEW', 'product_barcode': 'P2', 'rack_working': True,
        }}, True)
        self.assertEqual(data['barcodes']['rack_barcode'], 'NEW')
        self.assertEqual(data['barcodes']['product_barcode'], 'P2')
        self.assertEqual(data['racks'][0]['rack_code'], 'NEW')
        self.assertEqual(data['racks'][0]['products'], [])
        self.assertTrue(data['racks'][0]['working'])
        self.assertEqual(LocalBinding.objects.count(), 1)

    def test_disconnected_snapshot_retains_codes_but_not_working_state(self):
        StationCycle.objects.create(io_state={'listener_inputs': {
            'process_round_1': 'round:1', 'process_code_1': 'RACK001',
            'product_barcode': 'P1', 'rack_working': True,
        }})
        data = inspection_snapshot({}, False)
        self.assertEqual(data['barcodes']['product_barcode'], 'P1')
        self.assertEqual(data['barcodes']['rack_barcode'], data['racks'][0]['rack_code'])
        self.assertIsNone(data['racks'][0]['working'])
        self.assertTrue(data['stale'])

    def test_sampling_error_keeps_last_codes_until_explicit_reset(self):
        from apps.workflow.listener import publish_inputs, input_status
        try:
            publish_inputs({'rack_barcode': 'NEW', 'product_barcode': 'P2'})
            publish_inputs(error='offline')
            data = inspection_snapshot(input_status(), False)
            self.assertEqual(data['barcodes']['product_barcode'], 'P2')
            self.assertEqual(data['racks'][0]['rack_code'], 'NEW')
            publish_inputs()
            self.assertEqual(input_status()['values'], {})
        finally:
            publish_inputs()

    def test_rackless_scans_display_in_working_slot_before_staging_finishes(self):
        for slot in (1, 2):
            with self.subTest(slot=slot):
                observed = {}
                sample = {'rack_barcode': '', 'rack_barcode_2': '',
                          'product_barcode': f'PROD00{slot}', 'scan_complete': False,
                          'rack_working': slot == 1, 'rack_working_2': slot == 2}
                collect_events(observed, [sample], initialize=True)
                jobs, _ = collect_events(observed, [{**sample, 'scan_complete': True}])
                job = next(job for job in jobs if job['trigger'] == 'local_stage')
                cycle = StationCycle.objects.create(io_state={'listener_inputs': observed})
                racks = local_snapshot()['racks']
                self.assertTrue(racks[slot - 1]['working'])
                self.assertEqual(racks[slot - 1]['rack_code'], '')
                expected = [{'code': f'PROD00{slot}', 'bound': False}]
                self.assertEqual(racks[slot - 1]['products'], expected)
                self.assertEqual(racks[2 - slot]['products'], [])
                LocalBinding.objects.create(rack_round=job['data']['rack_round'],
                                            product_codes=[f'PROD00{slot}'])
                self.assertEqual(local_snapshot()['racks'][slot - 1]['products'], expected)
                observed[f'process_round_{slot}'] = f'new:{slot}'
                cycle.io_state = {'listener_inputs': observed}
                cycle.save()
                self.assertEqual(local_snapshot()['racks'][slot - 1]['products'], [])

    def test_separate_slots_and_new_round_do_not_reuse_historical_products(self):
        cycle = StationCycle.objects.create(io_state={'listener_inputs': {
            'process_round_1': 'round:1', 'process_code_1': 'RACK001',
            'process_round_2': 'round:2', 'process_code_2': 'RACK002',
        }})
        LocalBinding.objects.create(rack_code='RACK001', rack_round='old:1', product_codes=['OLD'])
        LocalBinding.objects.create(rack_code='RACK001', rack_round='round:1',
                                    product_codes=['P1'], bound_product_codes=['P1'])
        LocalBinding.objects.create(rack_code='RACK002', rack_round='round:2', product_codes=['P2'])
        racks = local_snapshot()['racks']
        self.assertEqual(racks[0]['products'], [{'code': 'P1', 'bound': True}])
        self.assertEqual(racks[1]['products'], [{'code': 'P2', 'bound': False}])
        cycle.io_state['listener_inputs']['process_round_1'] = 'new:1'
        cycle.save()
        self.assertEqual(local_snapshot()['racks'][0]['products'], [])

    def test_local_staging_round_remains_visible_when_working_signal_falls(self):
        observed = {}
        sample = {'rack_barcode': '', 'rack_barcode_2': '', 'product_barcode': 'PROD001',
                  'scan_complete': False, 'rack_working': True, 'rack_working_2': False}
        collect_events(observed, [sample], initialize=True)
        jobs, _ = collect_events(observed, [{**sample, 'scan_complete': True}])
        job = next(job for job in jobs if job['trigger'] == 'local_stage')
        LocalBinding.objects.create(rack_round=job['data']['rack_round'], product_codes=['PROD001'])
        collect_events(observed, [{**sample, 'rack_working': False}])
        StationCycle.objects.create(io_state={'listener_inputs': observed})
        rack = local_snapshot()['racks'][0]
        self.assertEqual(rack['products'][0]['code'], 'PROD001')
        self.assertEqual(rack['rack_code'], '')
        self.assertFalse(rack['working'])

    def test_external_role_hides_panel_and_does_not_read_process(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(DATA_DIR=Path(directory)):
            Path(directory, 'deployment.json').write_text(json.dumps({'role': 'external'}))
            self.assertFalse(enabled())
            with patch('apps.devices.process_snapshot.snapshot') as read:
                response = self.client.get('/devices/status/?section=process')
            self.assertEqual(response.json(), {'racks': []})
            read.assert_not_called()
            response = self.client.get('/devices/status/')
            self.assertNotContains(response, 'id="inspection-process"')
            Path(directory, 'deployment.json').write_text(json.dumps({'role': 'agv'}))
            self.assertContains(self.client.get('/devices/status/'), 'id="inspection-process"')
