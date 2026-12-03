import json
from unittest.mock import Mock, patch

from django.test import TestCase, override_settings

from apps.devices import health, plc_simulation
from apps.devices.adapters.plc import MemoryPLCTransport
from apps.devices.models import Device
from apps.devices.services import get_plc_adapter
from apps.mes.models import PkgTypeMapping
from apps.mes.rack_types import canonical_rack_type
from apps.workflow import listener
from apps.workflow.models import StationCycle, StationPhase
from apps.workflow.station_service import StationWorkflowService


class ManualPlcSimulationTests(TestCase):
    def setUp(self):
        plc_simulation.reset_state_for_tests()
        health._entries.clear()

    def tearDown(self):
        plc_simulation.reset_state_for_tests()
        health._entries.clear()

    def test_point_table_matches_requested_addresses_and_types(self):
        expected = [
            ('product_barcode', '当前产品条码', 'String[20]', '102.0', ''),
            ('scan_complete', '扫码完成', 'Bool', '124.0', False),
            ('rack_barcode', '料框码 1', 'String[20]', '126.0', ''),
            ('rack_barcode_2', '料框码 2', 'String[20]', '148.0', ''),
            ('rack_arrive_trigger_1', '料框到位触发 1', 'Bool', '170.0', False),
            ('rack_arrive_trigger_2', '料框到位触发 2', 'Bool', '170.1', False),
            ('recipe_verify_trigger', '配方校验触发', 'Bool', '170.2', False),
            ('position_trigger', '3D 定位触发', 'Bool', '170.3', False),
            ('foam_trigger', '泡棉视觉检测触发', 'Bool', '170.4', False),
            ('boxing_trigger', 'MES 封箱上传触发 1', 'Bool', '170.5', False),
            ('boxing_trigger_2', 'MES 封箱上传触发 2', 'Bool', '170.6', False),
            ('rack_working', '料箱 1 工作中', 'Bool', '170.7', False),
            ('rack_working_2', '料箱 2 工作中', 'Bool', '171.0', False),
        ]
        snapshot = plc_simulation.get_snapshot()
        actual = [
            (item['key'], item['label'], item['data_type'], item['sim_address'], item['value'])
            for item in snapshot['inputs']
        ]
        self.assertEqual(actual, expected)

    def test_settings_and_simulation_pages_render_module_and_prompt(self):
        settings_resp = self.client.get('/devices/settings/')
        self.assertEqual(settings_resp.status_code, 200)
        self.assertContains(settings_resp, 'PLC手动模拟')
        self.assertContains(settings_resp, '是否进行手动模拟PLC模式，停止自动模式？')
        self.assertContains(settings_resp, '/devices/plc-simulation/')
        self.assertContains(settings_resp, 'DB2.DBX22.0')

        sim_resp = self.client.get('/devices/plc-simulation/')
        self.assertEqual(sim_resp.status_code, 200)
        self.assertContains(sim_resp, '是否进行手动模拟PLC模式，停止自动模式？')
        for address in ('102.0', '124.0', '126.0', '148.0', '170.0', '170.1', '170.2',
                        '170.3', '170.4', '170.5', '170.6', '170.7', '171.0'):
            self.assertContains(sim_resp, address)

    def test_api_blocks_writes_while_in_auto_mode(self):
        resp = self.client.post(
            '/devices/api/plc-simulation/',
            data=json.dumps({'action': 'toggle', 'key': 'scan_complete'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 409)
        self.assertFalse(resp.json()['success'])

    @override_settings(PLC_LISTENER_AUTO_START=True, AUTOMATIC_ORDER={'USE_SIMULATED_DEVICES': False})
    def test_enable_toggle_set_reset_and_disable_via_api(self):
        with patch.object(listener, 'switch_listener_mode') as switch_mode, \
             patch.object(plc_simulation, '_wait_for_baseline'):
            resp = self.client.post(
                '/devices/api/plc-simulation/',
                data=json.dumps({'action': 'enable'}),
                content_type='application/json',
            )
            self.assertEqual(resp.status_code, 200)
            payload = resp.json()
            self.assertTrue(payload['success'])
            self.assertTrue(payload['enabled'])
            self.assertEqual(switch_mode.call_count, 2)
            self.assertEqual(switch_mode.call_args_list[0].kwargs, {'start_after': False})
            self.assertEqual(switch_mode.call_args_list[1].kwargs, {'start_after': True, 'manual': True})

            # Works even with no PLC Device configured in DB.
            adapter = get_plc_adapter()
            self.assertIsInstance(adapter.transport, MemoryPLCTransport)

            # Health monitor reports simulated mode without spawning real PLC probe.
            with patch.object(health.threading, 'Thread'), \
                 patch.object(listener, 'listener_running', return_value=True), \
                 patch.object(listener, 'input_status', return_value={'checked_at': '2026-11-30T18:00:00+08:00'}):
                plc_row = health.snapshot()['devices'][0]
            self.assertEqual(plc_row['kind'], 'plc')
            self.assertEqual(plc_row['state'], 'simulated')

            # Toggle every Bool in byte 68 independently without cross-talk.
            byte68_keys = [
                'rack_arrive_trigger_1', 'rack_arrive_trigger_2', 'recipe_verify_trigger',
                'position_trigger', 'foam_trigger', 'boxing_trigger', 'boxing_trigger_2',
                'rack_working',
            ]
            for key in byte68_keys:
                t1 = self.client.post(
                    '/devices/api/plc-simulation/',
                    data=json.dumps({'action': 'toggle', 'key': key}),
                    content_type='application/json',
                )
                self.assertEqual(t1.status_code, 200)
                self.assertTrue(t1.json()['changed']['value'])
            values_after_all_true = {item['key']: item['value'] for item in t1.json()['inputs']}
            for key in byte68_keys:
                self.assertTrue(values_after_all_true[key], f'{key} should stay True')
            self.assertFalse(values_after_all_true['rack_working_2'])

            # Flip one bit back to False and verify neighbors remain True.
            t2 = self.client.post(
                '/devices/api/plc-simulation/',
                data=json.dumps({'action': 'toggle', 'key': 'foam_trigger'}),
                content_type='application/json',
            )
            self.assertEqual(t2.status_code, 200)
            self.assertFalse(t2.json()['changed']['value'])
            values_after_flip = {item['key']: item['value'] for item in t2.json()['inputs']}
            self.assertFalse(values_after_flip['foam_trigger'])
            self.assertTrue(values_after_flip['position_trigger'])
            self.assertTrue(values_after_flip['boxing_trigger'])

            # String validation: reject > 20 bytes and non-ASCII.
            bad_len = self.client.post(
                '/devices/api/plc-simulation/',
                data=json.dumps({'action': 'set', 'key': 'product_barcode', 'value': 'A' * 21}),
                content_type='application/json',
            )
            self.assertEqual(bad_len.status_code, 400)
            bad_ascii = self.client.post(
                '/devices/api/plc-simulation/',
                data=json.dumps({'action': 'set', 'key': 'product_barcode', 'value': '中文条码'}),
                content_type='application/json',
            )
            self.assertEqual(bad_ascii.status_code, 400)

            good_str = self.client.post(
                '/devices/api/plc-simulation/',
                data=json.dumps({'action': 'set', 'key': 'product_barcode', 'value': 'PROD-SIM-001'}),
                content_type='application/json',
            )
            self.assertEqual(good_str.status_code, 200)
            self.assertEqual(adapter.read_point('product_barcode'), 'PROD-SIM-001')

            # Reset clears everything while keeping simulation mode active.
            reset_resp = self.client.post(
                '/devices/api/plc-simulation/',
                data=json.dumps({'action': 'reset'}),
                content_type='application/json',
            )
            self.assertEqual(reset_resp.status_code, 200)
            self.assertTrue(reset_resp.json()['enabled'])
            self.assertEqual(adapter.read_point('product_barcode'), '')
            self.assertFalse(adapter.read_point('position_trigger'))

            # Disable stops simulation and restores real PLC auto listener.
            switch_mode.reset_mock()
            disable_resp = self.client.post(
                '/devices/api/plc-simulation/',
                data=json.dumps({'action': 'disable'}),
                content_type='application/json',
            )
            self.assertEqual(disable_resp.status_code, 200)
            self.assertFalse(disable_resp.json()['enabled'])
            self.assertEqual(switch_mode.call_count, 2)
            self.assertEqual(switch_mode.call_args_list[0].kwargs, {'start_after': False})
            self.assertEqual(switch_mode.call_args_list[1].kwargs, {'start_after': True, 'manual': True})

    @override_settings(PLC_LISTENER_AUTO_START=False)
    def test_disable_does_not_autostart_real_plc_on_external_role(self):
        with patch.object(listener, 'switch_listener_mode') as switch_mode, \
             patch.object(listener, 'listener_running', return_value=False), \
             patch.object(plc_simulation, '_wait_for_baseline'):
            plc_simulation.enable_simulation(manage_listener=True)
            switch_mode.reset_mock()
            plc_simulation.disable_simulation(manage_listener=True)
        switch_mode.assert_called_once_with(start_after=False)

    def test_end_to_end_self_debug_workflow_and_outputs(self):
        Device.objects.create(code='PLC-01', name='PLC', device_type='PLC', address='192.0.2.10')
        PkgTypeMapping.objects.update_or_create(
            pkg_type_code='2LayerRack',
            defaults={'rack_type': canonical_rack_type(2), 'plc_value': 7, 'enabled': True},
        )
        # Existing real cycle baseline should be preserved across simulation exit.
        StationCycle.objects.create(
            phase=StationPhase.WAIT_RACK,
            io_state={'listener_inputs': {'rack_barcode': 'REAL-RACK-99', 'rack_barcode_round': 'r0:1'}},
        )

        plc_simulation.enable_simulation(reset=True, manage_listener=False)

        mes = Mock()
        mes.client = None
        mes.get_rack_recipe.return_value = {
            'success': True,
            'pkg_type_code': '2LayerRack',
            'mes_data': {'PkgTypeCode': '2LayerRack'},
        }
        mes.upload_product_barcode.return_value = {'success': True}
        mes.upload_boxing_result.return_value = {'success': True, 'bin_code': 'BIN-A01', 'rack_code': 'RK-SIM-01'}

        vision = Mock()
        vision.simulated = True
        vision.calculate_position_offsets.return_value = {
            'x': 1.25, 'y': -2.5, 'z': 3.75, 'x2': 0.5, 'y2': -0.5, 'z2': 1.0,
        }

        service = StationWorkflowService(mes_service=mes, vision_gateway=vision)
        # 1. Baseline poll with all defaults (all False, empty strings).
        service.poll_once()
        mes.get_rack_recipe.assert_not_called()

        # 2. Enter rack_barcode -> triggers MES rack query & writes rack_type_code=7.
        plc_simulation.set_input_value('rack_barcode', 'RK-SIM-01')
        service.poll_once()
        mes.get_rack_recipe.assert_called_once()
        outputs = {o['name']: o['value'] for o in plc_simulation.get_snapshot()['outputs']}
        self.assertEqual(outputs['rack_type_code'], 7)

        # 3. Enter product_barcode + toggle scan_complete + toggle rack_working -> binds & uploads MES.
        plc_simulation.set_input_value('product_barcode', 'PROD-SIM-88')
        plc_simulation.toggle_input_value('scan_complete')
        service.poll_once()
        plc_simulation.toggle_input_value('rack_working')
        service.poll_once()
        mes.upload_product_barcode.assert_called_once()
        self.assertEqual(mes.upload_product_barcode.call_args.args[:2], ('PROD-SIM-88', 'RK-SIM-01'))

        # 4. Toggle position_trigger -> calculates offsets & writes 6 REAL outputs into simulated DB.
        plc_simulation.toggle_input_value('position_trigger')
        service.poll_once()
        outputs = {o['name']: o['value'] for o in plc_simulation.get_snapshot()['outputs']}
        self.assertAlmostEqual(outputs['layer_delta_x'], 1.25, places=3)
        self.assertAlmostEqual(outputs['layer_delta_y'], -2.5, places=3)
        self.assertAlmostEqual(outputs['layer_delta_z'], 3.75, places=3)
        self.assertAlmostEqual(outputs['layer_delta_x2'], 0.5, places=3)
        self.assertAlmostEqual(outputs['layer_delta_y2'], -0.5, places=3)
        self.assertAlmostEqual(outputs['layer_delta_z2'], 1.0, places=3)

        # 5. Toggle boxing_trigger -> triggers MES boxing upload.
        plc_simulation.toggle_input_value('boxing_trigger')
        service.poll_once()
        mes.upload_boxing_result.assert_called_once()

        # 6. Toggle foam_trigger -> simulated adapter exposes True for 2D foam_live listener.
        plc_simulation.toggle_input_value('foam_trigger')
        self.assertTrue(get_plc_adapter().read_point('foam_trigger'))

        # 7. Reset clears rack baseline so the same rack barcode can be re-tested immediately.
        plc_simulation.reset_inputs()
        service.poll_once()
        plc_simulation.set_input_value('rack_barcode', 'RK-SIM-01')
        service.poll_once()
        self.assertEqual(mes.get_rack_recipe.call_count, 2)

        # 8. Exiting simulation restores original real-mode rack barcode baseline.
        plc_simulation.disable_simulation(manage_listener=False)
        cycle = StationCycle.objects.order_by('-created_at').first()
        self.assertEqual(cycle.io_state['listener_inputs'].get('rack_barcode'), 'REAL-RACK-99')

    def test_live_sampler_detects_simulated_toggle_and_heartbeat_runs(self):
        import time

        plc_simulation.enable_simulation(reset=True, manage_listener=False)
        adapter = get_plc_adapter()
        sampler = listener.PLCInputSampler(adapter, interval=0.01)
        try:
            initial = sampler.drain()
            self.assertFalse(initial[-1]['scan_complete'])
            plc_simulation.set_input_value('product_barcode', 'LIVE-BARCODE-9')
            plc_simulation.toggle_input_value('scan_complete')
            self.assertTrue(sampler.changed.wait(1.0))
            samples = sampler.drain()
            self.assertTrue(samples[-1]['scan_complete'])
            self.assertEqual(samples[-1]['product_barcode'], 'LIVE-BARCODE-9')
            # Heartbeat bit was ticked on startup inside the shared simulated DB.
            outputs = {o['name']: o['value'] for o in plc_simulation.get_snapshot()['outputs']}
            self.assertTrue(outputs['heartbeat'])
            # Subsequent flip back to False is also observed cleanly.
            plc_simulation.toggle_input_value('scan_complete')
            self.assertTrue(sampler.changed.wait(1.0))
            self.assertFalse(sampler.drain()[-1]['scan_complete'])
            time.sleep(0.01)
        finally:
            sampler.close()

    def test_foam_live_switches_adapter_on_mode_generation_change(self):
        from apps.vision.foam_live import LiveFoamRuntime

        runtime = LiveFoamRuntime()
        old_adapter = Mock()
        old_adapter.read_point.return_value = False
        new_adapter = plc_simulation.get_adapter()
        calls = {'count': 0}

        def fake_get_adapter():
            calls['count'] += 1
            return old_adapter if calls['count'] == 1 else new_adapter

        def observe_side_effect(value, *, adapter=None):
            if calls['count'] == 1:
                # Simulate user confirming manual PLC simulation mode mid-flight.
                plc_simulation.enable_simulation(reset=True, manage_listener=False)
                plc_simulation.toggle_input_value('foam_trigger')
            elif value is True:
                runtime.halt.set()
            return False

        with patch('apps.devices.services.get_plc_adapter', side_effect=fake_get_adapter), \
             patch.object(runtime, 'observe_trigger', side_effect=observe_side_effect) as observe, \
             patch.object(runtime, '_sync_plc'):
            runtime._write_plc()

        old_adapter.disconnect.assert_called_once()
        self.assertGreaterEqual(calls['count'], 2)
        self.assertTrue(any(call.args == (True,) for call in observe.call_args_list))

    def test_db_address_editing_persistence_overlap_validation_and_shift(self):
        import tempfile
        from pathlib import Path
        from apps.devices import plc_db100
        from apps.devices.adapters.plc import PLCAdapter

        with tempfile.TemporaryDirectory() as tmpdir, override_settings(DATA_DIR=Path(tmpdir)):
            plc_simulation.reset_state_for_tests()
            # Outer auto mode stays fixed DB2 (0..69 / 70..101); page default is DB2 (102..171 / 70..101).
            self.assertEqual(plc_db100.get_db_number(), 2)
            self.assertEqual(plc_db100.get_point('product_barcode').offset, 0)
            sim_prof = plc_db100.get_sim_db_profile()
            self.assertEqual(sim_prof.db_number, 2)
            self.assertEqual(sim_prof.points_by_name['product_barcode'].offset, 102)
            self.assertEqual(sim_prof.points_by_name['rack_type_code'].offset, 98)

            # Reject setting page DB2 input inside outer auto DB2.DBB0..69!
            same_as_outer = self.client.post(
                '/devices/api/plc-simulation/',
                data=json.dumps({
                    'action': 'update_addresses',
                    'db_number': 2,
                    'inputs': {'product_barcode': '0'},
                }),
                content_type='application/json',
            )
            self.assertEqual(same_as_outer.status_code, 400)
            self.assertIn('外边自动模式', same_as_outer.json()['error'])

            # Switching to a different DB block (DB100) allows any non-overlapping offsets and NEVER alters outer DB2!
            upd = self.client.post(
                '/devices/api/plc-simulation/',
                data=json.dumps({
                    'action': 'update_addresses',
                    'db_number': 100,
                    'inputs': {
                        'product_barcode': '102',
                        'scan_complete': '124.0',
                        'rack_barcode': '126',
                        'rack_barcode_2': '148',
                        'rack_arrive_trigger_1': '170.0',
                        'rack_arrive_trigger_2': '170.1',
                        'recipe_verify_trigger': '170.2',
                        'position_trigger': '170.3',
                        'foam_trigger': '170.4',
                        'boxing_trigger': '170.5',
                        'boxing_trigger_2': '170.6',
                        'rack_working': '170.7',
                        'rack_working_2': '171.0',
                    },
                    'outputs': {
                        'heartbeat': '172.0',
                        'layer_delta_x': '174',
                        'layer_delta_y': '178',
                        'layer_delta_z': '182',
                        'layer_delta_x2': '186',
                        'layer_delta_y2': '190',
                        'layer_delta_z2': '194',
                        'foam_ok': '198.1',
                        'rack_type_code': '200',
                        'rack_type_code_2': '202',
                    },
                }),
                content_type='application/json',
            )
            self.assertEqual(upd.status_code, 200, upd.content.decode())
            body = upd.json()
            self.assertTrue(body['success'])
            self.assertEqual(body['db_number'], 100)
            self.assertEqual(body['db_size'], 204)
            self.assertTrue(body['is_custom_mapping'])
            self.assertTrue((Path(tmpdir) / 'plc_sim_db_mapping.json').is_file())

            # Outer DB2 contract remains completely untouched!
            self.assertEqual(plc_db100.get_db_number(), 2)
            self.assertEqual(plc_db100.get_point('product_barcode').offset, 0)
            self.assertEqual(plc_db100.get_point('rack_type_code_2').offset, 100)

            # Reload page mapping from disk and verify simulation adapter reads DB100 / 102..171.
            reloaded = plc_db100.load_sim_db_mapping(force=True)
            self.assertEqual(reloaded.db_number, 100)
            self.assertEqual(reloaded.points_by_name['product_barcode'].offset, 102)
            self.assertEqual(reloaded.points_by_name['rack_type_code_2'].offset, 202)

            plc_simulation.enable_simulation(reset=True, manage_listener=False)
            plc_simulation.set_input_value('product_barcode', 'SHIFTED-001')
            plc_simulation.toggle_input_value('scan_complete')
            adapter = get_plc_adapter()
            self.assertEqual(adapter.db_number, 100)
            snap = adapter.read_listener_snapshot()
            self.assertEqual(snap['product_barcode'], 'SHIFTED-001')
            self.assertTrue(snap['scan_complete'])
            adapter.write_point('rack_type_code', 9)
            self.assertEqual(adapter.read_point('rack_type_code'), 9)

            # Verify Snap7Transport receives DB100 and start_offset=102, span=70 when using sim_profile.
            mock_transport = Mock()
            mock_transport.is_connected.return_value = True
            mock_transport.read.return_value = bytes(plc_simulation.get_transport().buffer[102:172])
            PLCAdapter(transport=mock_transport, db_profile=reloaded).read_listener_snapshot()
            mock_transport.read.assert_called_once_with(100, 102, 70)

            # Overlapping addresses are rejected without modifying active config.
            bad_overlap = self.client.post(
                '/devices/api/plc-simulation/',
                data=json.dumps({
                    'action': 'update_addresses',
                    'db_number': 100,
                    'inputs': {'scan_complete': '105.0'},
                }),
                content_type='application/json',
            )
            self.assertEqual(bad_overlap.status_code, 400)
            self.assertIn('冲突', bad_overlap.json()['error'])
            self.assertEqual(plc_db100.get_sim_db_profile().points_by_name['scan_complete'].offset, 124)

            # DB prefix mismatch is rejected cleanly.
            bad_db = self.client.post(
                '/devices/api/plc-simulation/',
                data=json.dumps({
                    'action': 'update_addresses',
                    'db_number': 100,
                    'inputs': {'scan_complete': 'DB2.DBX124.0'},
                }),
                content_type='application/json',
            )
            self.assertEqual(bad_db.status_code, 400)

            # Reset restores default page DB2 (102..171 / 70..101) and preserves active simulation values!
            reset_resp = self.client.post(
                '/devices/api/plc-simulation/',
                data=json.dumps({'action': 'reset_addresses'}),
                content_type='application/json',
            )
            self.assertEqual(reset_resp.status_code, 200)
            self.assertEqual(reset_resp.json()['db_number'], 2)
            self.assertFalse(reset_resp.json()['is_custom_mapping'])
            self.assertFalse((Path(tmpdir) / 'plc_sim_db_mapping.json').exists())
            self.assertEqual(get_plc_adapter().read_point('product_barcode'), 'SHIFTED-001')
            self.assertEqual(get_plc_adapter().read_point('rack_type_code'), 9)
            plc_db100.reset_sim_db_mapping(delete_file=True)

    @override_settings(PLC_LISTENER_AUTO_START=True, AUTOMATIC_ORDER={'USE_SIMULATED_DEVICES': False})
    def test_real_plc_auto_read_button_lifecycle_and_isolation(self):
        import tempfile
        from pathlib import Path
        from apps.devices.adapters.plc import Snap7Transport

        with tempfile.TemporaryDirectory() as tmpdir, override_settings(DATA_DIR=Path(tmpdir)):
            plc_simulation.reset_state_for_tests()

            # Without a configured enabled PLC Device, enabling real PLC auto-read fails cleanly (400).
            no_dev = self.client.post(
                '/devices/api/plc-simulation/',
                data=json.dumps({'action': 'enable_real_plc'}),
                content_type='application/json',
            )
            self.assertEqual(no_dev.status_code, 400)
            self.assertIn('PLC', no_dev.json()['error'])

            Device.objects.create(
                code='PLC-REAL-01', name='S7-1200', device_type='PLC',
                address='192.168.0.10', protocol='S7', enabled=True,
                configuration={'rack': 0, 'slot': 1, 'tcp_port': 102},
            )

            with patch.object(listener, 'switch_listener_mode') as switch_mode, \
                 patch.object(plc_simulation, '_wait_for_baseline'):
                # 1. Enter manual simulation mode first.
                en = self.client.post(
                    '/devices/api/plc-simulation/',
                    data=json.dumps({'action': 'enable'}),
                    content_type='application/json',
                )
                self.assertEqual(en.status_code, 200)
                self.assertEqual(en.json()['mode'], 'manual_simulation')
                self.assertIsInstance(get_plc_adapter().transport, MemoryPLCTransport)

                # 2. Click "自动读取真实 PLC" -> binds real Snap7Transport with page DB2 (102..171).
                switch_mode.reset_mock()
                gen_before = plc_simulation.mode_generation()
                real_on = self.client.post(
                    '/devices/api/plc-simulation/',
                    data=json.dumps({'action': 'enable_real_plc'}),
                    content_type='application/json',
                )
                self.assertEqual(real_on.status_code, 200, real_on.content.decode())
                payload = real_on.json()
                self.assertTrue(payload['enabled'])
                self.assertTrue(payload['real_plc_auto'])
                self.assertEqual(payload['mode'], 'real_plc_auto')
                self.assertEqual(payload['input_range'], 'DB2.DBB102～171')
                self.assertGreater(plc_simulation.mode_generation(), gen_before)
                self.assertEqual(switch_mode.call_count, 2)

                # Adapter is a REAL Snap7Transport pointed at 192.168.0.10 with page DB2 (102..171)!
                real_adapter = get_plc_adapter()
                self.assertIsInstance(real_adapter.transport, Snap7Transport)
                self.assertEqual(real_adapter.transport.address, '192.168.0.10')
                self.assertEqual(real_adapter.db_number, 2)
                self.assertEqual(real_adapter.points_by_name['product_barcode'].offset, 102)
                self.assertEqual(real_adapter.points_by_name['scan_complete'].offset, 124)
                self.assertEqual(real_adapter.points_by_name['rack_type_code'].offset, 98)

                # Manual writes and DB address edits are blocked while real_plc_auto is active (409).
                for blocked in (
                    {'action': 'set', 'key': 'product_barcode', 'value': 'X'},
                    {'action': 'toggle', 'key': 'scan_complete'},
                    {'action': 'pulse', 'key': 'position_trigger'},
                    {'action': 'reset'},
                    {'action': 'update_addresses', 'db_number': 100},
                ):
                    r = self.client.post(
                        '/devices/api/plc-simulation/',
                        data=json.dumps(blocked),
                        content_type='application/json',
                    )
                    self.assertEqual(r.status_code, 409, f'{blocked} should be blocked in real_plc_auto')

                # Live inputs come from listener.input_status() and live outputs mirror real writes!
                listener.publish_inputs({'product_barcode': 'REAL-PLC-P1', 'scan_complete': True})
                plc_simulation._record_live_output('rack_type_code', 3)
                snap = plc_simulation.get_snapshot()
                in_vals = {i['key']: i['value'] for i in snap['inputs']}
                out_vals = {o['name']: o['value'] for o in snap['outputs']}
                self.assertEqual(in_vals['product_barcode'], 'REAL-PLC-P1')
                self.assertTrue(in_vals['scan_complete'])
                self.assertEqual(out_vals['rack_type_code'], 3)
                self.assertTrue(snap['real_plc_status']['connected'])

                # Health snapshot reports real PLC online with debug DB range.
                with patch.object(health.threading, 'Thread'), \
                     patch.object(listener, 'listener_running', return_value=True):
                    plc_row = health.snapshot()['devices'][0]
                self.assertEqual(plc_row['state'], 'online')
                self.assertIn('DB2.DBB102～171', plc_row['address'])

                # 3. Click "停止自动读取真实 PLC" again -> returns cleanly to manual_simulation!
                switch_mode.reset_mock()
                real_off = self.client.post(
                    '/devices/api/plc-simulation/',
                    data=json.dumps({'action': 'disable_real_plc'}),
                    content_type='application/json',
                )
                self.assertEqual(real_off.status_code, 200)
                self.assertTrue(real_off.json()['enabled'])
                self.assertFalse(real_off.json()['real_plc_auto'])
                self.assertEqual(real_off.json()['mode'], 'manual_simulation')
                self.assertIsInstance(get_plc_adapter().transport, MemoryPLCTransport)
                self.assertEqual(switch_mode.call_count, 2)

                # 4. Click "停止手动模拟，恢复自动模式" -> back to outer auto mode (DB2.DBB0..69)!
                switch_mode.reset_mock()
                dis = self.client.post(
                    '/devices/api/plc-simulation/',
                    data=json.dumps({'action': 'disable'}),
                    content_type='application/json',
                )
                self.assertEqual(dis.status_code, 200)
                self.assertFalse(dis.json()['enabled'])
                self.assertFalse(dis.json()['real_plc_auto'])
                self.assertEqual(dis.json()['mode'], 'auto')
                outer_adapter = get_plc_adapter()
                self.assertIsInstance(outer_adapter.transport, Snap7Transport)
                self.assertEqual(outer_adapter.db_number, 2)
                self.assertEqual(outer_adapter.points_by_name['product_barcode'].offset, 0)
                self.assertEqual(switch_mode.call_count, 2)

    def test_pulse_input_sets_true_and_auto_resets_to_false(self):
        import time

        plc_simulation.enable_simulation(reset=True, manage_listener=False)
        resp = self.client.post(
            '/devices/api/plc-simulation/',
            data=json.dumps({'action': 'pulse', 'key': 'position_trigger', 'duration_ms': 60}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()['changed']['value'])
        self.assertTrue(get_plc_adapter().read_point('position_trigger'))
        time.sleep(0.14)
        self.assertFalse(get_plc_adapter().read_point('position_trigger'))

    def test_decode_s7_string_supports_standard_and_raw_ascii_without_header(self):
        from apps.devices.adapters.plc import PLCAdapter
        from apps.devices.plc_db100 import DEFAULT_SIM_PROFILE, decode_value, encode_value

        point = DEFAULT_SIM_PROFILE.points_by_name['product_barcode']
        # 1. Standard Siemens S7 STRING[20] stays exact.
        self.assertEqual(decode_value(point, encode_value(point, 'PROD001')), 'PROD001')
        self.assertEqual(decode_value(point, encode_value(point, '')), '')
        self.assertEqual(decode_value(point, b'\x00' * 22), '')
        # Standard S7 STRING[20] respects cur_len even with stale tail characters.
        self.assertEqual(decode_value(point, bytes([20, 3]) + b'ABCDE' + b'\x00' * 15), 'ABC')

        # 2. Raw ASCII written by external test tools (e.g. Form2 String Len=20 at DBB102/126/148).
        self.assertEqual(decode_value(point, b'ABCD1234'.ljust(22, b'\x00')), 'ABCD1234')
        self.assertEqual(decode_value(point, b'AS123123'.ljust(22, b'\x00')), 'AS123123')
        self.assertEqual(decode_value(point, b'AS234234'.ljust(20, b' ') + b'\x00\x00'), 'AS234234')
        self.assertEqual(decode_value(point, b'A'.ljust(22, b'\x00')), 'A')
        self.assertEqual(decode_value(point, b' ' * 20 + b'\x00\x00'), '')
        # Trailing 2 bytes outside the 20-char raw region (stale S7 bytes) are ignored.
        self.assertEqual(decode_value(point, b'12345678901234567890ZZ'), '12345678901234567890')

        # 3. Corrupt / non-ASCII binary data still fails loudly.
        for bad in (
            bytes([0, 5]) + b'\x00' * 20,
            bytes([20, 25]) + b'\x00' * 20,
            bytes([0xFF, 0x80]) + b'\x00' * 20,
            b'A\x00\xff' + b'\x00' * 19,
        ):
            with self.subTest(bad=bad[:4]):
                with self.assertRaises(ValueError):
                    decode_value(point, bad)

        # 4. End-to-end DB2.DBB102..171 snapshot & scan_complete rising edge with raw ASCII.
        transport = MemoryPLCTransport(size=DEFAULT_SIM_PROFILE.db_size)
        transport.connect()
        transport.write(2, 102, b'ABCD1234'.ljust(20, b'\x00'))
        transport.write(2, 126, b'AS123123'.ljust(20, b'\x00'))
        transport.write(2, 148, b'AS234234'.ljust(20, b'\x00'))
        adapter = PLCAdapter(transport=transport, db_profile=DEFAULT_SIM_PROFILE)
        low = adapter.read_listener_snapshot()
        self.assertEqual(low['product_barcode'], 'ABCD1234')
        self.assertEqual(low['rack_barcode'], 'AS123123')
        self.assertEqual(low['rack_barcode_2'], 'AS234234')
        self.assertFalse(low['scan_complete'])

        transport.write(2, 102, b'NEXT9999'.ljust(20, b'\x00'))
        transport.write(2, 124, bytes([1]))
        high = adapter.read_listener_snapshot()
        self.assertTrue(high['scan_complete'])
        self.assertEqual(high['product_barcode'], 'NEXT9999')

    def test_corrupt_single_barcode_does_not_disconnect_plc_and_recovers_cleanly(self):
        from apps.devices.adapters.plc import PLCAdapter
        from apps.devices.models import PLCListenerLog
        from apps.devices.plc_db100 import DEFAULT_SIM_PROFILE
        from apps.devices.repeated_events import RepeatedEvents

        PLCListenerLog.objects.all().delete()
        transport = MemoryPLCTransport(size=DEFAULT_SIM_PROFILE.db_size)
        transport.connect()
        # Corrupt binary bytes at DB2.DBB102 (product_barcode), valid values on all other points.
        transport.write(2, 102, bytes([0xFF, 0x80]) + b'\x01' * 20)
        transport.write(2, 126, b'AS123123'.ljust(20, b'\x00'))
        transport.write(2, 148, b'AS234234'.ljust(20, b'\x00'))
        transport.write(2, 170, bytes([1 << 3]))  # position_trigger = True

        incidents = RepeatedEvents(interval=60)
        warned_points = set()
        adapter = PLCAdapter(transport=transport, db_profile=DEFAULT_SIM_PROFILE)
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

            # Health remains ONLINE while surfacing the non-fatal decode warning.
            Device.objects.create(
                code='PLC-REAL-WARN', name='S7-1200', device_type='PLC',
                address='192.168.192.10', protocol='S7', enabled=True,
            )
            with patch.object(health.threading, 'Thread'), \
                 patch.object(listener, 'listener_running', return_value=True):
                plc_row = health.snapshot()['devices'][0]
            self.assertEqual(plc_row['state'], 'online')
            self.assertIn('已忽略异常条码', plc_row['detail'])

            # Fixing the bad barcode clears the warning without reconnecting.
            transport.write(2, 102, b'RECOVER01'.ljust(20, b'\x00'))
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

    @override_settings(PLC_LISTENER_AUTO_START=True, AUTOMATIC_ORDER={'USE_SIMULATED_DEVICES': False})
    def test_stale_enable_preserves_real_plc_auto_and_settings_distinguishes_modes(self):
        from apps.devices.adapters.plc import Snap7Transport

        Device.objects.create(
            code='PLC-REAL-02', name='S7-1200', device_type='PLC',
            address='192.168.192.10', protocol='S7', enabled=True,
            configuration={'rack': 0, 'slot': 1, 'tcp_port': 102},
        )
        with patch.object(listener, 'switch_listener_mode'), \
             patch.object(plc_simulation, '_wait_for_baseline'):
            # Enter manual simulation first -> settings shows 手动模拟中.
            plc_simulation.enable_simulation(reset=True, manage_listener=True)
            sim_settings = self.client.get('/devices/settings/')
            self.assertContains(sim_settings, '手动模拟中')
            self.assertContains(sim_settings, 'data-mode="manual_simulation"')
            sim_logs = self.client.get('/devices/api/plc-logs/').json()
            self.assertTrue(sim_logs['manual_simulation'])
            self.assertFalse(sim_logs['real_plc_auto'])

            # Switch to real_plc_auto -> settings & api_plc_logs distinguish 真实PLC调试中 and DB2.DBB102.
            plc_simulation.enable_real_plc_auto(manage_listener=True)
            real_settings = self.client.get('/devices/settings/')
            self.assertContains(real_settings, '真实PLC调试中')
            self.assertContains(real_settings, 'data-mode="real_plc_auto"')
            real_logs = self.client.get('/devices/api/plc-logs/').json()
            self.assertTrue(real_logs['manual_simulation'])
            self.assertTrue(real_logs['real_plc_auto'])
            self.assertEqual(real_logs['sim_input_range'], 'DB2.DBB102～171')
            self.assertEqual(real_logs['point_addresses']['product_barcode'], 'DB2.DBB102 · String[20]')

            # A stale tab re-posting action='enable' MUST NOT drop real_plc_auto!
            stale_enable = self.client.post(
                '/devices/api/plc-simulation/',
                data=json.dumps({'action': 'enable'}),
                content_type='application/json',
            )
            self.assertEqual(stale_enable.status_code, 200)
            body = stale_enable.json()
            self.assertTrue(body['real_plc_auto'])
            self.assertEqual(body['mode'], 'real_plc_auto')
            self.assertIsInstance(get_plc_adapter().transport, Snap7Transport)

    def test_real_plc_debug_124_sustained_working_binds_and_logs_actual_address(self):
        from apps.devices.adapters.plc import PLCAdapter
        from apps.devices.models import PLCListenerLog
        from apps.devices.plc_db100 import DEFAULT_SIM_PROFILE, _build_sim_profile_from_dict

        Device.objects.create(code='PLC-REAL-124', name='PLC', device_type='PLC', address='192.0.2.10')
        PkgTypeMapping.objects.update_or_create(
            pkg_type_code='2LayerRack',
            defaults={'rack_type': canonical_rack_type(2), 'plc_value': 1, 'enabled': True},
        )
        PLCListenerLog.objects.all().delete()

        # Real PLC debug block DB2.DBB102..171: rack_working (170.7) is ALREADY True continuously.
        transport = MemoryPLCTransport(size=DEFAULT_SIM_PROFILE.db_size)
        transport.connect()
        plc = PLCAdapter(transport=transport, db_profile=DEFAULT_SIM_PROFILE)
        plc.write_point('rack_barcode', 'RK-DBG-01')
        plc.write_point('rack_working', True)

        mes = Mock()
        mes.client = None
        mes.get_rack_recipe.return_value = {
            'success': True,
            'pkg_type_code': '2LayerRack',
            'mes_data': {'PkgTypeCode': '2LayerRack'},
        }
        mes.upload_product_barcode.return_value = {'success': True}

        service = StationWorkflowService(plc=plc, mes_service=mes, vision_gateway=Mock())
        # Baseline poll: rack_working is already True, scan_complete (124.0) is False.
        service.poll_once()
        mes.upload_product_barcode.assert_not_called()

        # Product 1: only scan_complete (124.0) rises while rack_working (170.7) stays True.
        plc.write_point('product_barcode', 'PROD-DBG-01')
        plc.write_point('scan_complete', True)
        service.poll_once()
        service.poll_once()  # sustained high must not duplicate MES call
        self.assertEqual(mes.upload_product_barcode.call_count, 1)
        self.assertEqual(mes.upload_product_barcode.call_args.args[:2], ('PROD-DBG-01', 'RK-DBG-01'))

        # Log must display actual debug address 124.0 instead of hardcoded 22.0.
        self.assertTrue(
            PLCListenerLog.objects.filter(category='mes', message__contains='扫码完成 124.0 0→1').exists()
        )
        self.assertFalse(
            PLCListenerLog.objects.filter(category='mes', message__contains='扫码完成 22.0 0→1').exists()
        )

        # Product 2: reset 124.0 -> False, then True again with 170.7 never reset.
        plc.write_point('scan_complete', False)
        service.poll_once()
        plc.write_point('product_barcode', 'PROD-DBG-02')
        plc.write_point('scan_complete', True)
        service.poll_once()
        self.assertEqual(mes.upload_product_barcode.call_count, 2)
        self.assertEqual(mes.upload_product_barcode.call_args.args[:2], ('PROD-DBG-02', 'RK-DBG-01'))

        # Custom DB block (DB100) logs DB100.DBX124.0 cleanly.
        PLCListenerLog.objects.all().delete()
        custom_profile = _build_sim_profile_from_dict({'db_number': 100})
        t100 = MemoryPLCTransport(size=custom_profile.db_size)
        t100.connect()
        plc100 = PLCAdapter(transport=t100, db_profile=custom_profile)
        plc100.write_point('rack_barcode', 'RK-DB100-01')
        plc100.write_point('rack_working', True)
        svc100 = StationWorkflowService(plc=plc100, mes_service=mes, vision_gateway=Mock())
        svc100.poll_once()
        plc100.write_point('product_barcode', 'PROD-DB100-01')
        plc100.write_point('scan_complete', True)
        svc100.poll_once()
        self.assertTrue(
            PLCListenerLog.objects.filter(category='mes', message__contains='扫码完成 DB100.DBX124.0 0→1').exists()
        )

    def test_rack_working_state_bits_do_not_expose_pulse_buttons(self):
        snapshot = plc_simulation.get_snapshot()
        by_key = {item['key']: item for item in snapshot['inputs']}
        self.assertFalse(by_key['rack_working']['supports_pulse'])
        self.assertFalse(by_key['rack_working_2']['supports_pulse'])
        for trigger_key in ('scan_complete', 'position_trigger', 'foam_trigger', 'boxing_trigger', 'boxing_trigger_2'):
            self.assertTrue(by_key[trigger_key]['supports_pulse'], trigger_key)

        sim_resp = self.client.get('/devices/plc-simulation/')
        self.assertEqual(sim_resp.status_code, 200)
        self.assertNotContains(sim_resp, 'data-action="pulse" data-key="rack_working"')
        self.assertNotContains(sim_resp, 'data-action="pulse" data-key="rack_working_2"')
        self.assertContains(sim_resp, 'data-action="pulse" data-key="scan_complete"')
