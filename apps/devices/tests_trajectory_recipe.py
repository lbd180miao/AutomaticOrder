"""Current height-recipe production contract, without connecting to hardware."""
import copy
import struct
from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from django.test import TestCase

from .models import RobotTrajectory
from . import trajectory_recipe as trajectory
from .adapters.plc import PLCAdapter, MemoryPLCTransport
from apps.vision.models import RackLocationRecipe, VisionTask
from apps.vision.rack_absolute import transform_points


class HeightRecipeTests(TestCase):
    def test_algorithm_selection_is_saved_per_layer_and_reaches_both_plc_regions(self):
        for layers in (2, 3, 4):
            for algorithm, top_expected in (('formula', 85), ('adjacent', 115)):
                standard = [200+500*i for i in range(layers+1)]
                actual = standard.copy()
                actual[-2] -= 85
                actual[-1] += 30
                data = {'calculation_algorithm': algorithm, 'plc_db': 2,
                        'photo_shifts': {'1': '467', '2': '467'},
                        'rows_bottom_up': [[str(x),str(y),str(x-467) if 0<i<layers else '']
                            for i,(x,y) in enumerate(zip(actual,standard))]}
                with self.subTest(layers=layers, algorithm=algorithm):
                    response = self.client.post('/devices/robot-trajectory-recipe/',
                        {**data, 'action': 'save'}, content_type='application/json')
                    self.assertEqual(response.status_code, 200)
                    page = self.client.get('/devices/robot-trajectory-recipe/')
                    self.assertEqual(page.context['initial']['calculation_algorithm'], algorithm)
                    self.assertEqual(page.context['recipes_by_layers'][str(layers)]['calculation_algorithm'], algorithm)
                    for slot, offset in ((1,102),(2,122)):
                        snapshot = self.snapshot(slot)
                        snapshot['recipe_config']['rack_layers'] = layers
                        snapshot['robot_result']['points'] = [
                            {'name': f'P{i}', 'success': True, 'xyz': [0,0,actual[layers-i]-467]}
                            for i in range(1,layers)]
                        result = trajectory.production_rack_values(snapshot, slot)
                        self.assertEqual(result['z_compensations'][layers-1], top_expected)
                        for action in ('calculate','rewrite_ng'):
                            adapter = PLCAdapter(MemoryPLCTransport())
                            with patch('apps.devices.services.get_plc_adapter', return_value=adapter):
                                response = self.client.post('/devices/robot-trajectory-recipe/',
                                    {**data,'rack_slot':slot,'action':action}, content_type='application/json')
                            self.assertEqual(response.status_code,200,response.content)
                            self.assertEqual(response.json()['result']['robot_deviation'][-1], top_expected)
                            if action == 'rewrite_ng':
                                self.assertEqual(response.json()['written']['values'][layers-1],top_expected)
                        adapter = PLCAdapter(MemoryPLCTransport())
                        written = trajectory.write_recipe({**data,'rack_slot':slot}, result['trajectory_calculation'], adapter=adapter)
                        self.assertEqual(written['values'][layers-1],top_expected)
                        self.assertEqual(written['offsets'][layers-1],offset+4*(layers-1))
        recipes = trajectory.layer_recipes(RobotTrajectory.objects.get().values)
        self.assertEqual([recipes[str(n)]['calculation_algorithm'] for n in (2,3,4)], ['adjacent']*3)
        data['calculation_algorithm'] = 'formula'
        self.client.post('/devices/robot-trajectory-recipe/',{**data,'action':'save'},content_type='application/json')
        recipes = trajectory.layer_recipes(RobotTrajectory.objects.get().values)
        self.assertEqual([recipes[str(n)]['calculation_algorithm'] for n in (2,3,4)], ['adjacent','adjacent','formula'])

    def test_legacy_algorithm_defaults_to_formula_and_unknown_algorithm_is_rejected(self):
        self.assertEqual(trajectory.normalize(self.data)['calculation_algorithm'], 'formula')
        self.assertEqual(trajectory.compute(trajectory.normalize(self.data))['calculation_algorithm'], 'formula')
        self.assertContains(self.client.get('/devices/robot-trajectory-recipe/'), '算法2：叠加计算')
        for value in ('bad', None, 2, []):
            for action in ('save','calculate','rewrite_ng'):
                with patch('apps.devices.trajectory_recipe.write_recipe') as write:
                    response = self.client.post('/devices/robot-trajectory-recipe/',
                        {**self.data,'calculation_algorithm':value,'action':action},content_type='application/json')
                    self.assertEqual(response.status_code,400)
                    write.assert_not_called()

    def test_four_layer_85_reaches_automatic_and_manual_plc_for_both_racks(self):
        from apps.workflow.station_service import StationWorkflowService, ExistingVisionGateway
        data = {'plc_db': 2, 'photo_shifts': {'1': '467', '2': '467'},
                'rows_bottom_up': [['200','200',''], ['700','700','233'],
                    ['1200','1200','733'], ['1615','1700','1148'], ['2200','2200','']]}
        record = RobotTrajectory.objects.get()
        record.values = data
        record.save()
        adapter = PLCAdapter(MemoryPLCTransport())
        adapter._ensure_connected()
        for slot, offset, other in ((1,102,122), (2,122,102)):
            with self.subTest(slot=slot):
                snapshot = self.snapshot(slot)
                snapshot['recipe_config']['rack_layers'] = 4
                snapshot['robot_result']['points'] = [
                    {'name': f'P{i}', 'success': True, 'xyz': [0,0,z]}
                    for i,z in enumerate((1148,733,233),1)]
                result = trajectory.production_rack_values(snapshot, slot)
                self.assertEqual(result['trajectory_calculation']['robot_deviation'][-1], 85)
                self.assertEqual(result['z_compensations'], [0,0,-85,85,0])
                task = VisionTask.objects.create(job_id=f'top-85-{slot}', status='SUCCESS')
                future = Future()
                future.set_result(ExistingVisionGateway._extract_position_values(result))
                service = object.__new__(StationWorkflowService)
                service.vision = ExistingVisionGateway(service=object())
                service._position_futures = {task.job_id: future}
                service.plc = adapter
                service._accept = Mock(return_value={'position_job_id': task.job_id, 'data': {'rack_slot': slot}})
                service._save_io = Mock(); service._set_phase = Mock()
                service._write = Mock(side_effect=lambda name, value, offset: adapter.write_point(name, value))
                cycle = SimpleNamespace(pk=1, io_state={}, save=Mock())
                other_before = adapter.transport.read(2,other,20)
                with patch('apps.workflow.station_service.record'), patch('apps.workflow.station_service.event'):
                    self.assertTrue(service._position_trigger(cycle, {}))
                self.assertEqual(struct.unpack('>5f', adapter.transport.read(2,offset,20)), (0,0,-85,85,0))
                self.assertEqual(adapter.transport.read(2,other,20), other_before)
                adapter.transport.write(2,offset,struct.pack('>5f', *([999]*5)))
                with patch('apps.devices.services.get_plc_adapter', return_value=adapter):
                    response = self.client.post('/devices/robot-trajectory-recipe/',
                        {**data, 'rack_slot': slot, 'action': 'rewrite_ng'}, content_type='application/json')
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(response.json()['written']['values'], [0,0,-85,85,0])
                adapter._ensure_connected()
                self.assertEqual(struct.unpack('>f', adapter.transport.read(2,offset+12,4))[0], 85)

    def setUp(self):
        self.data = {'photo_shift': '0', 'plc_db': 2, 'rack_slot': 1,
                     'rows_bottom_up': [['0','0',''], ['99','100',''],
                                        ['201','200',''], ['300','300','']],
                     'fallback_z': {'1': ['201','99'], '2': ['202','98']}}
        RobotTrajectory.objects.create(rack_type='rack_height_calculator', values=self.data)

    def snapshot(self, slot=1):
        return {'is_success': True, 'output_mode': 'robot_absolute_xyz', 'detection_only': True,
                'recipe_config': {'rack_layers': 3, 'rack_slot': slot},
                'robot_result': {'success': True, 'coordinateSystem': 'robot_base', 'unit': 'mm',
                                 'points': [{'name': 'P1', 'success': True, 'xyz': [0,0,201]},
                                            {'name': 'P2', 'success': True, 'xyz': [0,0,99]}]}}

    def test_height_differences_use_adjacent_rods_and_reverse_project_numbering(self):
        result = trajectory.production_rack_values(self.snapshot(), 1)
        self.assertFalse(result['detection_only'])
        self.assertEqual(result['z_compensations'], [-1, 2, -1, 0, 0])
        self.assertEqual(result['trajectory_calculation']['calculated_heights'], [0,99,201,300])
        self.assertEqual(result['trajectory_rack_slot'], 1)
        self.assertFalse(result.get('fallback_used', False))

    def test_independent_endpoints_survive_save_and_reach_next_capture(self):
        data = copy.deepcopy(self.data)
        data['rows_bottom_up'][0][0] = '10'
        data['rows_bottom_up'][-1][0] = '320'
        response = self.client.post('/devices/robot-trajectory-recipe/',
            {**data, 'action': 'save'}, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        response = self.client.get('/devices/robot-trajectory-recipe/')
        self.assertEqual(response.context['initial']['rows_bottom_up'], data['rows_bottom_up'])
        for slot in (1, 2):
            result = trajectory.production_rack_values(self.snapshot(slot), slot)
            self.assertEqual(result['trajectory_calculation']['calculated_heights'], [10,99,201,320])
            self.assertEqual(result['z_compensations'], [-11,2,-1,0,0])

    def test_preview_modes_use_real_heights_and_reject_missing_endpoints(self):
        data = copy.deepcopy(self.data)
        data['rows_bottom_up'][0][0] = '10'
        data['rows_bottom_up'][-1][0] = '320'
        for photo in (False, True):
            with self.subTest(photo=photo):
                if photo:
                    data['rows_bottom_up'][1][2] = '99'
                    data['rows_bottom_up'][2][2] = '201'
                    data['rows_bottom_up'][1][0] = '999'
                response = self.client.post('/devices/robot-trajectory-recipe/',
                    {**data, 'action': 'calculate'}, content_type='application/json')
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(response.json()['result']['robot_deviation'], [-11,2,-1])
        for invalid in ('', 'nan', 'inf'):
            data['rows_bottom_up'][0][0] = invalid
            with patch('apps.devices.trajectory_recipe.write_recipe') as write:
                response = self.client.post('/devices/robot-trajectory-recipe/',
                    {**data, 'action': 'rewrite_ng'}, content_type='application/json')
                self.assertEqual(response.status_code, 400)
                write.assert_not_called()

    def test_screenshot_2140_to_2200_uses_each_independent_input(self):
        for actual, standard, expected in ((2140,2140,88), (2200,2200,88),
                                            (2200,2140,88), (2140,2200,88)):
            with self.subTest(actual=actual, standard=standard):
                data = {'action': 'calculate', 'rack_slot': 1,
                        'photo_shifts': {'1': '518', '2': '467'},
                        'rows_bottom_up': [['200','200',''], ['659','700','141'],
                            ['1138','1200','620'], ['1612','1700','1094'],
                            [str(actual),str(standard),'']]}
                response = self.client.post('/devices/robot-trajectory-recipe/',
                    data, content_type='application/json')
                self.assertEqual(response.status_code, 200)
                result = response.json()['result']
                self.assertEqual(result['calculated_heights'][-1], actual)
                self.assertEqual(result['theoretical_heights'][-1], standard)
                self.assertEqual(result['robot_deviation'], [-41,-21,-26,expected])

    def test_2140_correction_reaches_both_plc_regions_once(self):
        data = {'plc_db': 2, 'photo_shifts': {'1': '518', '2': '518'},
                'rows_bottom_up': [['200','200',''], ['659','700','141'],
                    ['1138','1200','620'], ['1612','1700','1094'], ['2140','2140','']]}
        row = RobotTrajectory.objects.get()
        row.values = data
        row.save()
        for slot, offset in ((1,102), (2,122)):
            snapshot = self.snapshot(slot)
            snapshot['recipe_config']['rack_layers'] = 4
            snapshot['robot_result']['points'] = [
                {'name': f'P{i}', 'success': True, 'xyz': [0,0,z]}
                for i,z in enumerate((1094,620,141),1)]
            result = trajectory.production_rack_values(snapshot, slot)
            self.assertEqual(result['z_compensations'], [-41,-21,-26,88,0])
            calculation = result['trajectory_calculation']
            self.assertEqual(calculation['base_robot_deviation'], [-41,-21,-26,88])
            adapter = PLCAdapter(MemoryPLCTransport())
            for repeat in range(2):
                written = trajectory.write_recipe({**data, 'rack_slot': slot}, calculation, adapter=adapter)
                self.assertEqual(written['values'], [-41,-21,-26,88,0])
                self.assertEqual(struct.unpack('>f', adapter.transport.read(2,offset+12,4))[0], 88)
            with patch('apps.devices.services.get_plc_adapter', return_value=adapter):
                response = self.client.post('/devices/robot-trajectory-recipe/',
                    {**data, 'rack_slot': slot, 'action': 'rewrite_ng'}, content_type='application/json')
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()['written']['values'], [-41,-21,-26,88,0])

    def test_general_top_correction_all_layers_modes_slots_and_plc(self):
        for layers in (2,3,4,5):
            for pitch in (375,500):
                bottom = 200
                reference = bottom + layers*pitch
                for adjustment in (-60,0,80):
                    top = reference + adjustment
                    actual = [bottom] + [bottom+i*pitch-10 for i in range(1,layers)] + [top]
                    standard = [bottom+i*pitch for i in range(layers)] + [top]
                    data = {'plc_db': 2, 'photo_shifts': {'1': '50', '2': '50'},
                            'rows_bottom_up': [[str(x),str(y),str(x-50) if 0<i<layers else '']
                                for i,(x,y) in enumerate(zip(actual,standard))]}
                    expected = [-10] + [0]*(layers-2) + [10]
                    padded = expected + [0]*(5-layers)
                    saved = RobotTrajectory.objects.get()
                    saved.values = data
                    saved.save()
                    for slot, offset in ((1,102),(2,122)):
                        with self.subTest(layers=layers,pitch=pitch,adjustment=adjustment,slot=slot):
                            snapshot = self.snapshot(slot)
                            snapshot['recipe_config']['rack_layers'] = layers
                            snapshot['robot_result']['points'] = [
                                {'name': f'P{i}', 'success': True, 'xyz': [0,0,actual[layers-i]-50]}
                                for i in range(1,layers)]
                            result = trajectory.production_rack_values(snapshot,slot)
                            self.assertEqual(result['z_compensations'], expected + [0]*(5-layers))
                            calculation = result['trajectory_calculation']
                            self.assertEqual(calculation['reference_top'], reference)
                            self.assertEqual(calculation['standard_pitch'], pitch)
                            self.assertEqual(calculation['recipe_correction'], [0]*layers)
                            adapter = PLCAdapter(MemoryPLCTransport())
                            adapter._ensure_connected()
                            adapter.transport.write(2, offset, struct.pack('>5f', *([999]*5)))
                            automatic = trajectory.write_recipe(
                                {**data, 'rack_slot': slot},
                                {'robot_deviation': result['z_compensations']}, adapter=adapter)
                            self.assertEqual(automatic['values'], expected + [0]*(5-layers))
                            self.assertEqual(list(struct.unpack('>5f', adapter.transport.read(2, offset, 20))),
                                             expected + [0]*(5-layers))
                            for action in ('calculate','rewrite_ng'):
                                with patch('apps.devices.services.get_plc_adapter',return_value=adapter):
                                    response = self.client.post('/devices/robot-trajectory-recipe/',
                                        {**data,'rack_slot':slot,'action':action},content_type='application/json')
                                self.assertEqual(response.status_code,200,response.content)
                                self.assertEqual(response.json()['result']['robot_deviation'],expected)
                            self.assertEqual(response.json()['written']['values'],padded)
                            adapter._ensure_connected()
                            self.assertEqual(list(struct.unpack('>5f',adapter.transport.read(2,offset,20))),padded)

    def test_adjusted_standard_top_1400_and_invalid_lower_spacing(self):
        data = {'photo_shift':'518', 'rows_bottom_up': [['200','200',''],
            ['659','700','141'], ['1138','1200','620'], ['1612','1700','1094'],
            ['2140','1400','']]}
        result = trajectory.compute(trajectory.normalize(data))
        self.assertEqual(result['recipe_correction'],[0,0,0,0])
        self.assertEqual(result['base_robot_deviation'][-1],828)
        self.assertEqual(result['robot_deviation'],[-41,-21,-26,88])
        data['rows_bottom_up'][2][1] = '1205'
        with self.assertRaisesRegex(ValueError,'等间距'):
            trajectory.compute(trajectory.normalize(data))
        data['rows_bottom_up'][2][1] = '1200'
        data['rows_bottom_up'][-1][0] = '1400'
        with self.assertRaisesRegex(ValueError,'横杆对应关系'):
            trajectory.compute(trajectory.normalize(data))

    def test_two_three_layer_top_uses_independent_ruler_value(self):
        for layers in (2,3):
            for delta in (-60,0,60):
                top = 200+500*layers
                for photo in (False,True):
                    data = {'photo_shift':'50', 'rows_bottom_up': [
                        [str(200+500*i),str(200+500*i),str(150+500*i) if photo and 0<i<layers else '']
                        for i in range(layers+1)]}
                    data['rows_bottom_up'][-1][0] = str(top+delta)
                    result = trajectory.compute(trajectory.normalize(data))
                    self.assertEqual(result['robot_deviation'], [0]*layers)
                    self.assertEqual(result['top_rule'], 'p1_standard_minus_ruler')

    def test_four_layer_shifts_save_reload_and_route_by_trigger_slot(self):
        data = {**self.data, 'photo_shifts': {'1': '10', '2': '20'},
                'rows_bottom_up': [[str(i*100), str(i*100), ''] for i in range(5)]}
        response = self.client.post('/devices/robot-trajectory-recipe/',
            {**data, 'action': 'save'}, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        response = self.client.get('/devices/robot-trajectory-recipe/')
        self.assertEqual(response.context['initial']['photo_shifts'], {'1': '10', '2': '20'})
        recipes = trajectory.layer_recipes(RobotTrajectory.objects.get().values)
        self.assertIn('3', recipes)
        self.assertEqual(recipes['4']['photo_shifts'], {'1': '10', '2': '20'})
        for slot, shift, offset in ((1, 10, 102), (2, 20, 122)):
            snapshot = self.snapshot(slot)
            snapshot['recipe_config']['rack_layers'] = 4
            snapshot['robot_result']['points'] = [
                {'name': f'P{i}', 'success': True, 'xyz': [0, 0, (4-i)*100]}
                for i in range(1, 4)]
            result = trajectory.production_rack_values(snapshot, slot)
            self.assertEqual(result['z_compensations'], [shift, 0, 0, -shift, 0])
            adapter = PLCAdapter(MemoryPLCTransport())
            written = trajectory.write_recipe({**data, 'rack_slot': slot},
                result['trajectory_calculation'], adapter=adapter)
            self.assertEqual(written['offsets'][0], offset)
            self.assertEqual(written['values'], [shift, 0, 0, -shift, 0])

    def test_saved_recipe_is_used_by_next_capture_without_restart(self):
        snapshot = self.snapshot()
        self.assertEqual(trajectory.production_rack_values(snapshot, 1)['z_compensations'], [-1, 2, -1, 0, 0])
        updated = {**self.data, 'photo_shifts': {'1': '10', '2': '20'},
                   'rows_bottom_up': [['0', '0', ''], ['88', '105', '999'],
                                      ['222', '210', '888'], ['300', '300', '']]}
        response = self.client.post('/devices/robot-trajectory-recipe/',
            {**updated, 'action': 'save'}, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        for slot, expected in ((1, [4, -3, -1, 0, 0]), (2, [14, -3, -11, 0, 0])):
            result = trajectory.production_rack_values(self.snapshot(slot), slot)
            self.assertEqual(result['z_compensations'], expected)
            self.assertEqual(result['trajectory_calculation']['theoretical_heights'], [0, 105, 210, 300])
        response = self.client.get('/devices/robot-trajectory-recipe/')
        self.assertEqual(response.context['initial']['photo_shifts'], {'1': '10', '2': '20'})

    def test_manual_photo_preview_uses_selected_rack_without_writes_or_logs(self):
        from .models import PLCListenerLog
        saved = copy.deepcopy(RobotTrajectory.objects.get().values)
        payload = {**self.data, 'action': 'photo', 'photo_shifts': {'1': '10', '2': '20'},
                   'rows_bottom_up': [['0', '0', ''], ['999', '100', '99'],
                                      ['999', '200', '201'], ['300', '300', '']]}
        log_count = PLCListenerLog.objects.count()
        with patch('apps.devices.trajectory_recipe.write_recipe') as write, patch('apps.devices.listener_logs.event') as event:
            for slot, expected in ((1, [9, 2, -11]), (2, [19, 2, -21])):
                response = self.client.post('/devices/robot-trajectory-recipe/',
                    {**payload, 'rack_slot': slot}, content_type='application/json')
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(response.json()['result']['robot_deviation'], expected)
            payload['rows_bottom_up'][1][2] = ''
            response = self.client.post('/devices/robot-trajectory-recipe/', payload, content_type='application/json')
            self.assertEqual(response.status_code, 400)
            write.assert_not_called()
            event.assert_not_called()
        self.assertEqual(RobotTrajectory.objects.get().values, saved)
        self.assertEqual(PLCListenerLog.objects.count(), log_count)

    def test_legacy_shift_initializes_both_racks_and_missing_new_shift_never_reuses_other(self):
        legacy = trajectory.normalize({**self.data, 'photo_shift': '12'})
        self.assertEqual(legacy['photo_shifts'], {'1': '12', '2': '12'})
        row = RobotTrajectory.objects.get()
        row.values = {**self.data, 'photo_shift': '999', 'photo_shifts': {'1': '0', '2': ''}}
        row.save()
        self.assertEqual(trajectory.production_rack_values(self.snapshot(1), 1)['z_compensations'], [-1, 2, -1, 0, 0])
        with self.assertRaisesRegex(ValueError, '料架2换算差值'):
            trajectory.production_rack_values(self.snapshot(2), 2)

    def test_fallback_uses_only_corresponding_rack_and_layer(self):
        for slot, expected in [(1, [-1,2,-1,0,0]), (2, [-2,4,-2,0,0])]:
            with self.subTest(slot=slot):
                snapshot = {**self.snapshot(slot), 'is_success': False, 'error_code': 'RIVET_INVALID',
                            'error_message': 'missing depth'}
                with self.assertRaisesRegex(ValueError, 'missing depth'):
                    trajectory.production_rack_values(snapshot, slot)

    def test_camera_calibration_and_slot_errors_cannot_use_fallback(self):
        for code in ('ROBOT_CALIBRATION', 'CAMERA_ERROR'):
            snapshot = {**self.snapshot(), 'is_success': False, 'error_code': code, 'error_message': code}
            with self.subTest(code=code), self.assertRaisesRegex(ValueError, code):
                trajectory.production_rack_values(snapshot, 1)
        with self.assertRaisesRegex(ValueError, '料架不一致'):
            trajectory.production_rack_values(self.snapshot(2), 1)

    def test_missing_fallback_never_fabricates_success(self):
        row = RobotTrajectory.objects.get()
        row.values['fallback_z']['1'] = ['', '99']
        row.save()
        snapshot = {**self.snapshot(), 'is_success': False, 'error_code': 'RIVET_INVALID'}
        with self.assertRaisesRegex(ValueError, '3D 计算失败'):
            trajectory.production_rack_values(snapshot, 1)

    def test_manual_ng_rewrite_requires_heights_and_routes_each_rack(self):
        for slot, offset in ((1, 102), (2, 122)):
            adapter = PLCAdapter(MemoryPLCTransport())
            payload = {**self.data, 'action': 'rewrite_ng', 'rack_slot': slot,
                       'rows_bottom_up': [['0','0',''], ['99','100','9999'],
                                          ['201','200','9999'], ['300','300','']]}
            with patch('apps.devices.services.get_plc_adapter', return_value=adapter):
                response = self.client.post('/devices/robot-trajectory-recipe/', payload,
                                            content_type='application/json')
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()['written']['offsets'], list(range(offset, offset+20, 4)))
            self.assertEqual(response.json()['written']['values'], [-1, 2, -1, 0, 0])
            payload['rows_bottom_up'][1][0] = ''
            with patch('apps.devices.trajectory_recipe.write_recipe') as write:
                response = self.client.post('/devices/robot-trajectory-recipe/', payload,
                                            content_type='application/json')
            self.assertEqual(response.status_code, 400)
            write.assert_not_called()

    def test_manual_rewrite_audit_success_rejection_and_transport_failure(self):
        from .models import PLCListenerLog
        payload = {**self.data, 'action': 'rewrite_ng', 'rack_slot': 2}
        adapter = PLCAdapter(MemoryPLCTransport())
        with patch('apps.devices.services.get_plc_adapter', return_value=adapter):
            response = self.client.post('/devices/robot-trajectory-recipe/', payload, content_type='application/json')
        self.assertEqual(response.status_code, 200)
        success = PLCListenerLog.objects.get(event_code='plc.write_verified')
        self.assertEqual(success.context['address_range'], 'DB2.DBD122～138')
        self.assertTrue(success.context['readback']['verified'])
        self.assertEqual(PLCListenerLog.objects.filter(trace_id=success.trace_id).count(), 5)
        with patch('apps.devices.trajectory_recipe.write_recipe', side_effect=RuntimeError('readback mismatch')):
            response = self.client.post('/devices/robot-trajectory-recipe/', payload, content_type='application/json')
        self.assertEqual(response.status_code, 502)
        self.assertIn('readback mismatch', PLCListenerLog.objects.get(event_code='plc.batch_write_failed').outcome)
        payload['rows_bottom_up'][1][0] = ''
        response = self.client.post('/devices/robot-trajectory-recipe/', payload, content_type='application/json')
        self.assertEqual(response.status_code, 400)
        self.assertTrue(PLCListenerLog.objects.filter(event_code='plc.ng_rewrite.rejected', level='ERROR').exists())

    def test_ng_signals_follow_verified_z_write(self):
        adapter = PLCAdapter(MemoryPLCTransport())
        with patch.object(adapter, 'write_point', wraps=adapter.write_point) as write:
            result = trajectory.write_recipe(self.data, {'robot_deviation': [1,2,3]},
                                             adapter=adapter, acknowledge=True)
        self.assertTrue(result['acknowledged'])
        self.assertEqual([c.args for c in write.call_args_list], [('position_success', True), ('position_done', True)])
        with patch.object(adapter.transport, 'read', return_value=bytes(20)), patch.object(adapter, 'write_point') as write:
            with self.assertRaises(RuntimeError):
                trajectory.write_recipe(self.data, {'robot_deviation': [1,2,3]}, adapter=adapter, acknowledge=True)
            write.assert_not_called()

    def test_invalid_height_inputs_and_plc_values_rejected(self):
        for heights in ([0,100,90], [0,float('nan'),300], [0,True,300]):
            with self.subTest(heights=heights), self.assertRaises(ValueError):
                trajectory.calculate_heights(heights, [0,100,300])
        for values in ([float('inf')], [True], [1]*6, [1e100]):
            with self.subTest(values=values), self.assertRaises(ValueError):
                trajectory.write_recipe(self.data, {'robot_deviation': values}, adapter=Mock())

    def test_plc_batch_truncates_toward_zero_pads_and_reads_back(self):
        adapter = PLCAdapter(MemoryPLCTransport())
        with patch.object(adapter.transport, 'write', wraps=adapter.transport.write) as write:
            result = trajectory.write_recipe(self.data, {'robot_deviation': [1.9,-2.9,3.1]}, adapter=adapter)
        self.assertTrue(result['verified'])
        self.assertEqual(result['values'], [1,-2,3,0,0])
        write.assert_called_once_with(2, 102, struct.pack('>5f', 1,-2,3,0,0))

    def test_plc_readback_mismatch_is_failure(self):
        adapter = PLCAdapter(MemoryPLCTransport())
        with patch.object(adapter.transport, 'read', return_value=bytes(20)), self.assertRaisesRegex(RuntimeError, '回读不一致'):
            trajectory.write_recipe(self.data, {'robot_deviation': [1,2,3]}, adapter=adapter)

    def test_production_capture_converts_absolute_result_to_height_recipe(self):
        from .plc_position_debug import capture_position
        with patch('apps.devices.plc_position_debug._capture_position', return_value=self.snapshot()):
            result = capture_position(1, 1, is_production=True, rack_slot=1)
        self.assertEqual(result['z_compensations'], [-1,2,-1,0,0])
        self.assertEqual(VisionTask.objects.latest('pk').status, 'SUCCESS')

    def test_workflow_height_recipe_writes_verified_batch_before_success_feedback(self):
        from apps.workflow.station_service import StationWorkflowService, ExistingVisionGateway
        task = VisionTask.objects.create(job_id='height-recipe', status='SUCCESS')
        result = trajectory.production_rack_values(self.snapshot(), 1)
        future = Future(); future.set_result(result)
        service = object.__new__(StationWorkflowService)
        service.vision = ExistingVisionGateway(service=object())
        service._position_futures = {task.job_id: future}
        service.plc = PLCAdapter(MemoryPLCTransport())
        service._accept = Mock(return_value={'position_job_id': task.job_id, 'data': {'rack_slot': 1}})
        service._save_io = Mock(); service._set_phase = Mock()
        service._write = Mock(side_effect=lambda name, value, offset: service.plc.write_point(name, value))
        cycle = SimpleNamespace(pk=1, io_state={}, save=Mock())
        with patch('apps.workflow.station_service.record'), patch('apps.workflow.station_service.event'):
            self.assertTrue(service._position_trigger(cycle, {}))
        self.assertEqual(struct.unpack('>5f', service.plc.transport.read(2,102,20)), (-1,2,-1,0,0))
        self.assertEqual([c.args[:2] for c in service._write.call_args_list],
                         [('position_success', True), ('position_done', True)])

    def test_each_saved_rack_shift_reaches_only_its_plc_region(self):
        from apps.workflow.station_service import StationWorkflowService, ExistingVisionGateway
        adapter = PLCAdapter(MemoryPLCTransport())
        adapter._ensure_connected()
        # Change only rack 1, then only rack 2, without restarting the workflow.
        for revision, shifts in enumerate(({'1': '10', '2': '20'},
                                            {'1': '30', '2': '20'},
                                            {'1': '30', '2': '40'})):
            response = self.client.post('/devices/robot-trajectory-recipe/',
                {**self.data, 'photo_shifts': shifts, 'action': 'save'}, content_type='application/json')
            self.assertEqual(response.status_code, 200, response.content)
            for slot, offset, other_offset in ((1, 102, 122), (2, 122, 102)):
                with self.subTest(revision=revision, slot=slot):
                    other_before = adapter.transport.read(2, other_offset, 20)
                    shift = int(shifts[str(slot)])
                    expected = (shift - 1, 2, -1-shift, 0, 0)
                    with patch('apps.devices.plc_position_debug._capture_position', return_value=self.snapshot(slot)):
                        from .plc_position_debug import capture_position
                        result = capture_position(1, 1, is_production=True, rack_slot=slot)
                    task = VisionTask.objects.create(job_id=f'shift-{revision}-{slot}', status='SUCCESS')
                    future = Future()
                    future.set_result(ExistingVisionGateway._extract_position_values(result))
                    service = object.__new__(StationWorkflowService)
                    service.vision = ExistingVisionGateway(service=object())
                    service._position_futures = {task.job_id: future}
                    service.plc = adapter
                    service._accept = Mock(return_value={'position_job_id': task.job_id, 'data': {'rack_slot': slot}})
                    service._save_io = Mock(); service._set_phase = Mock()
                    service._write = Mock(side_effect=lambda name, value, offset: adapter.write_point(name, value))
                    cycle = SimpleNamespace(pk=1, io_state={}, save=Mock())
                    with patch('apps.workflow.station_service.record'), patch('apps.workflow.station_service.event') as event:
                        self.assertTrue(service._position_trigger(cycle, {}))
                    self.assertEqual(struct.unpack('>5f', adapter.transport.read(2, offset, 20)), expected)
                    self.assertEqual(adapter.transport.read(2, other_offset, 20), other_before)
                    verified = [c for c in event.call_args_list if c.kwargs.get('event_code') == 'plc.write_verified']
                    self.assertEqual(len(verified), 1)
                    self.assertEqual(verified[0].kwargs['address_range'], f'DB2.DBD{offset}～{offset+16}')
                    self.assertEqual(verified[0].kwargs['rack_slot'], slot)

    def test_layer_recipes_are_preserved_independently(self):
        response = self.client.post('/devices/robot-trajectory-recipe/',
            data={**self.data, 'action': 'save'}, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        two = {**self.data, 'rows_bottom_up': [['0','0',''], ['100','100',''], ['300','300','']],
               'fallback_z': {'1': ['100'], '2': ['101']}}
        response = self.client.post('/devices/robot-trajectory-recipe/',
            data={**two, 'action': 'save'}, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        recipes = trajectory.layer_recipes(RobotTrajectory.objects.get().values)
        self.assertEqual(set(recipes), {'2', '3'})
        self.assertNotIn('fallback_z', recipes['3'])


class AbsoluteCoordinateValidationTests(TestCase):
    def test_transform_rejects_non_rigid_matrices_units_and_point_numbering(self):
        measurement = {'success': True, 'coordinateSystem': 'camera', 'unit': 'mm',
                       'points': [{'name': 'P1', 'success': True, 'xyz': [1,2,3]}]}
        context = {'T_base_flange': np.eye(4).tolist(), 'T_flange_camera': np.eye(4).tolist()}
        config = {'algorithm': 'rivet', 'rack_layers': 2}
        invalid_matrix = copy.deepcopy(context); invalid_matrix['T_flange_camera'][0][0] = 2
        for current, matrices in [({**measurement, 'unit': 'm'}, context),
                ({**measurement, 'points': measurement['points']*2}, context),
                (measurement, invalid_matrix)]:
            with self.subTest(current=current, matrices=matrices), self.assertRaises(ValueError):
                transform_points(current, matrices, config)

    def test_invalid_calibration_blocks_fallback_even_when_rivets_are_missing(self):
        from apps.vision.rack_cloud_service import evaluate_cloud
        recipe = RackLocationRecipe.objects.create(recipe_name='invalid calibration', layer_count=3)
        RobotTrajectory.objects.create(rack_type='rack_height_calculator', values={
            'photo_shift': '0', 'rows_bottom_up': [['0','0',''], ['100','100',''],
                ['200','200',''], ['300','300','']], 'fallback_z': {'1': ['201','99'], '2': ['201','99']}})
        measured = {'success': False, 'coordinateSystem': 'camera', 'unit': 'mm',
                    'errorCode': 'RIVET_INVALID', 'errorMessage': 'missing rivets',
                    'points': [{'name': f'P{i}', 'success': False, 'xyz': None} for i in (1,2)]}
        with patch('apps.vision.rack_rivet.measure', return_value=measured), patch(
                'apps.vision.rack_robot_points.workspace_context', side_effect=ValueError('invalid calibration')):
            result = evaluate_cloud(recipe, np.zeros((2,2,3)), {}, camera_image=np.zeros((2,2)))
        self.assertEqual(result['error_code'], 'ROBOT_CALIBRATION')
        self.assertIn('invalid calibration', result['error_message'])
        self.assertFalse(result['is_success'])


class PositionTriggerLogTests(TestCase):
    def test_capture_and_plc_logs_name_the_trigger(self):
        from apps.devices.listener_logs import event
        for slot in (1, 2):
            for category, context in [('3d', {}), ('plc', {'z_values': {'z': 1}})]:
                with self.subTest(slot=slot, category=category):
                    row = event(category, '计算完成', '回写', '成功', rack_slot=slot, **context)
                    self.assertIn(f'3D定位触发{slot}', row.message)
                    self.assertIn(f'3D定位触发{slot}', row.cause)
                    self.assertNotIn(f'3D定位触发{3-slot}', row.message)
