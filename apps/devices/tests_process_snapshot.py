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
    def test_mes_rack_type_display_follows_mapping_and_current_rack(self):
        from apps.mes.models import PkgTypeMapping
        from apps.mes.binding_service import sync_rack_queried
        StationCycle.objects.create(io_state={'listener_inputs': {
            'process_round_1': 'type:1', 'process_code_1': 'RACK001',
            'process_round_2': 'type:2', 'process_code_2': 'RACK002',
        }})
        sample = {'values': {'rack_barcode': 'RACK001', 'rack_barcode_2': 'RACK002'}}
        self.assertEqual(inspection_snapshot(sample, True)['racks'][0]['rack_type_label'], '')
        for layers, label in ((2, '二层料架'), (3, '三层料架'), (4, '四层料架'), (5, '五层料架')):
            code = f'{layers}LayerRack'
            PkgTypeMapping.objects.update_or_create(pkg_type_code=code, defaults={
                'rack_type': f'{layers}层', 'plc_value': layers})
            sync_rack_queried('RACK001', 'type:1', {'success': True, 'mes_data': {'PkgTypeCode': code}})
            data = inspection_snapshot(sample, True)
            self.assertEqual(data['racks'][0]['rack_type_label'], label)
            self.assertEqual(data['racks'][0]['mes_pkg_type_code'], code)
            self.assertEqual(data['racks'][1]['rack_type_label'], '')
        for values, fresh in (({'rack_barcode': 'NEW'}, True), ({'rack_barcode': ''}, True),
                              (sample['values'], False)):
            rack = inspection_snapshot({'values': values}, fresh)['racks'][0]
            self.assertEqual(rack['rack_type_label'], '')
            self.assertEqual(rack['mes_pkg_type_code'], '')
        self.assertEqual(LocalBinding.objects.get(rack_round='type:1').mes_pkg_type_code, '5LayerRack')

    def test_rack_change_clears_unbound_scans_and_starts_new_round(self):
        observed = {}
        sample = {'rack_barcode': 'RACK001', 'product_barcode': 'PROD001',
                  'scan_complete': False, 'rack_working': True}
        collect_events(observed, [sample], initialize=True)
        collect_events(observed, [{**sample, 'scan_complete': True}])
        cycle = StationCycle.objects.create(io_state={'listener_inputs': observed})
        live = inspection_snapshot({'values': {'rack_barcode': 'RACK002'}}, True)
        self.assertEqual(live['racks'][0]['products'], [])
        self.assertEqual(live['unassigned_products'], [])
        next_sample = {**sample, 'rack_barcode': 'RACK002', 'product_barcode': 'PROD002'}
        collect_events(observed, [next_sample, {**next_sample, 'scan_complete': True}])
        cycle.io_state = {'listener_inputs': observed}
        cycle.save()
        data = local_snapshot()
        self.assertEqual(data['unassigned_products'], [])
        self.assertEqual(data['racks'][0]['products'], [{'code': 'PROD002', 'bound': False}])

    def test_mes_query_and_each_bind_refresh_capacity_for_the_correct_slot(self):
        from apps.mes.binding_service import sync_rack_queried, sync_product_bound
        cycle = StationCycle.objects.create(io_state={'listener_inputs': {
            'process_round_1': 'qty:1', 'process_code_1': 'RACK001',
            'process_round_2': 'qty:2', 'process_code_2': 'RACK002',
        }})
        for slot, qty, capacity in ((1, 20, 28), (2, 0, 30)):
            sync_rack_queried(f'RACK00{slot}', f'qty:{slot}', {
                'success': True, 'mes_data': {'HUQty': qty, 'HUMaxQty': capacity}})
        def quantities():
            return [(r['mes_hu_qty'], r['mes_hu_max_qty']) for r in local_snapshot()['racks']]
        self.assertEqual(quantities(), [(20, 28), (0, 30)])
        for qty in (21, 22):
            sync_product_bound('RACK001', 'qty:1', f'P{qty}', {
                'success': True, 'hu_qty': qty}, success=True)
            self.assertEqual(quantities(), [(qty, 28), (0, 30)])
        sync_rack_queried('RACK001', 'qty:1', {'success': True, 'hu_qty': 23, 'hu_max_qty': 29})
        self.assertEqual(quantities(), [(23, 29), (0, 30)])
        live = inspection_snapshot({'values': {'rack_barcode': 'NEW'}}, True)['racks'][0]
        self.assertIsNone(live['mes_hu_qty'])
        self.assertIsNone(live['mes_hu_max_qty'])
        cycle.io_state['listener_inputs']['process_round_1'] = 'qty:new'
        cycle.save()
        self.assertEqual(quantities(), [(None, None), (0, 30)])

    def test_unassigned_scans_remain_visible_until_their_own_acceptance(self):
        observed = {}
        sample = {'product_barcode': 'PROD001', 'scan_complete': False,
                  'rack_working': False, 'rack_working_2': False, 'rack_barcode': 'RACK001'}
        collect_events(observed, [sample], initialize=True)
        _, messages = collect_events(observed, [{**sample, 'scan_complete': True}])
        self.assertTrue(any('[报警]' in message and 'PROD001' in message for _, message in messages))
        cycle = StationCycle.objects.create(io_state={'listener_inputs': observed})
        self.assertEqual(local_snapshot()['unassigned_products'][0]['code'], 'PROD001')
        collect_events(observed, [{**sample, 'scan_complete': True, 'rack_working': True}])
        cycle.io_state = {'listener_inputs': observed}
        cycle.save()
        data = local_snapshot()
        self.assertEqual(data['unassigned_products'], [])
        self.assertEqual(data['racks'][0]['products'], [{'code': 'PROD001', 'bound': False}])

    def test_rackless_scan_logs_binding_reason_as_alarm(self):
        observed = {}
        sample = {'product_barcode': 'PROD001', 'scan_complete': False, 'rack_working': True}
        collect_events(observed, [sample], initialize=True)
        _, messages = collect_events(observed, [{**sample, 'scan_complete': True}])
        self.assertTrue(any('[报警]' in message and '无有效料框' in message
                            and 'PROD001' in message for _, message in messages))

    def test_binding_failure_keeps_product_and_reason_in_its_round(self):
        from apps.workflow.station_service import StationWorkflowService
        cycle = StationCycle.objects.create(io_state={
            'listener_inputs': {'process_round_1': 'round:1', 'process_code_1': 'RACK001',
                               'process_products_1': {'round': 'round:1', 'codes': ['PROD001']}},
            'pending': {'data': {'rack_slot': 1, 'rack_round': 'round:1', 'product_barcode': 'PROD001'}},
        })
        with patch.object(StationWorkflowService, '_save_io'):
            StationWorkflowService._channel_failure(StationWorkflowService.__new__(StationWorkflowService), cycle,
                                            'mark_trigger', 'MES 拒绝此条码', 'MES')
        cycle.save()
        from apps.devices.models import PLCListenerLog
        self.assertTrue(PLCListenerLog.objects.filter(level='ERROR', message__contains='PROD001',
                                                     message__endswith='MES 拒绝此条码').exists())
        rack = local_snapshot()['racks'][0]
        self.assertEqual(rack['products'], [{'code': 'PROD001', 'bound': False}])
        self.assertEqual(rack['product_errors']['PROD001'], 'MES 拒绝此条码')

    def test_inspection_api_returns_one_snapshot_for_both_panels(self):
        import time
        with tempfile.TemporaryDirectory() as directory, override_settings(DATA_DIR=Path(directory)), \
                patch('apps.devices.health.snapshot', return_value={'devices': []}), \
                patch('apps.workflow.listener.listener_running', return_value=True), \
                patch('apps.workflow.listener.input_status', return_value={
                    'sampled_at': time.monotonic(), 'values': {
                        'rack_barcode': 'NEW', 'product_barcode': 'P2', 'rack_working': True,
                    },
                }):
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

    def test_missing_or_stale_plc_readings_do_not_display_persisted_codes(self):
        StationCycle.objects.create(io_state={'listener_inputs': {
            'process_round_1': 'round:1', 'process_code_1': 'RACK001',
            'product_barcode': 'P1', 'rack_working': True,
        }})
        LocalBinding.objects.create(rack_code='RACK001', rack_round='round:1', product_codes=['P1'])
        for sample, fresh in (({}, False), ({'values': {}}, True),
                              ({'values': {'rack_barcode': ''}}, True),
                              ({'values': {'rack_barcode': 'RACK001'}}, False)):
            with self.subTest(sample=sample, fresh=fresh):
                data = inspection_snapshot(sample, fresh)
                self.assertEqual(data['barcodes'], {
                    'product_barcode': '', 'rack_barcode': '', 'rack_barcode_2': ''})
                self.assertEqual(data['racks'][0]['rack_code'], '')
                self.assertEqual(data['racks'][0]['products'], [])
                self.assertIsNone(data['racks'][0]['working'])
                self.assertEqual(data['stale'], not fresh)
        self.assertEqual(LocalBinding.objects.get().product_codes, ['P1'])

    def test_sampling_error_hides_cached_codes_and_recovery_restores_them(self):
        from apps.workflow.listener import publish_inputs, input_status
        try:
            publish_inputs({'rack_barcode': 'NEW', 'product_barcode': 'P2'})
            publish_inputs(error='offline')
            data = inspection_snapshot(input_status(), False)
            self.assertEqual(data['barcodes']['product_barcode'], '')
            self.assertEqual(data['racks'][0]['rack_code'], '')
            publish_inputs({'rack_barcode': 'NEW', 'product_barcode': 'P2'})
            data = inspection_snapshot(input_status(), True)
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
                expected = [{**expected[0], 'state': 'failed', 'label': '未绑定·人工处理', 'queued': False}]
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
        self.assertEqual(racks[0]['products'], [{'code': 'P1', 'bound': True,
            'state': 'bound', 'label': '已绑', 'queued': False}])
        self.assertEqual(racks[1]['products'], [{'code': 'P2', 'bound': False,
            'state': 'failed', 'label': '未绑定·人工处理', 'queued': False}])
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
