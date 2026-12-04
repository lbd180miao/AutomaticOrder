import ast
from pathlib import Path
from textwrap import dedent, indent

def replace_method(path, name, source):
    p = Path(path)
    text = p.read_text(encoding='utf-8')
    nodes = [n for n in ast.walk(ast.parse(text)) if isinstance(n, ast.FunctionDef) and n.name == name]
    assert len(nodes) == 1, (path, name)
    node = nodes[0]
    lines = text.splitlines(keepends=True)
    lines[node.lineno-1:node.end_lineno] = [indent(dedent(source).strip(), ' '*node.col_offset)+'\n']
    p.write_text(''.join(lines), encoding='utf-8')

def edit(path, old, new):
    p = Path(path)
    text = p.read_text(encoding='utf-8')
    assert old in text, (path, old)
    p.write_text(text.replace(old, new), encoding='utf-8')

path = 'apps/vision/tests_rack_rivet.py'
edit(path, "self.context = {'T_flange_camera':", "self.context = {'capture_pose_slot': 1, 'T_flange_camera':")
replace_method(path, 'test_template_detection_service_and_both_plc_groups', '''
def test_current_coordinates_include_rotation_translation_and_block_plc(self):
    from apps.devices.plc_position_debug import dual_group_position
    recipe = SimpleNamespace(pk=1, enabled=True, capture_pose_slot=1, layer_count=3,
        roi_config={'cloud_center_config': self.config})
    moved = self.xyz + [[1, 2, 3], [-4, 5, -6]]
    with patch.object(rack_rivet, 'detect_rows', side_effect=self.detector), patch.object(
            rack_rivet, 'measure_with_fallback', side_effect=[{'xyz_mm': p.tolist(), 'status': 'OK_ESTIMATE'} for p in moved]), patch(
            'apps.vision.rack_robot_points.workspace_context', return_value=self.context):
        result = evaluate_cloud(recipe, self.cloud, self.metadata, camera_image=self.image)
    self.assertTrue(result['is_success'], result['error_message'])
    np.testing.assert_allclose(result['robot_result']['current'], [[88, 221, 1303], [45, 216, 1294]])
    self.assertIsNone(result['reference'])
    self.assertFalse(result['plc_publish_allowed'])
    self.assertFalse(dual_group_position(result, recipe)['is_success'])
''')
edit(path, "recipe = RackLocationRecipe.objects.create(recipe_name='rivet-test')", "recipe = RackLocationRecipe.objects.create(recipe_name='rivet-test', roi_config={'cloud_center_config': fixture.config})")
edit(path, "self.assertEqual(saved.status_code, 200, saved.content)", "self.assertEqual(saved.status_code, 400, saved.content)")
edit(path, "self.assertEqual(PlcVisionResultWriter()._revalidate_offsets(record), '')", "self.assertFalse(PlcVisionResultWriter().write(record)['success'])")
edit(path, "self.assertIsNone(history['compensation_matrix'])\n            self.assertEqual(history['plc_payload']['compensation_z2'], 0)", "self.assertEqual(history['output_mode'], 'robot_absolute_xyz')\n            self.assertFalse(history['plc_payload']['plc_publish_allowed'])\n            np.testing.assert_allclose(history['robot_result']['current'], [[90, 220, 1300], [50, 220, 1300]])")
replace_method(path, 'test_layouts_save_summary_and_write_robot_differences', '''
def test_layouts_save_absolute_coordinates_and_reject_direct_plc_writes(self):
    from unittest.mock import Mock
    from .models import RackLocationRecipe
    from .rack_cloud_service import save_result
    from .rack_location import PlcVisionResultWriter
    fixture = RivetTests(); fixture.setUp()
    for layers, unloading in [(3, False), (2, False), (2, True)]:
        with self.subTest(layers=layers, unloading=unloading):
            config = {**fixture.config, 'rack_layers': layers}
            if unloading:
                config['rack_layout'] = 'unloading'
            recipe = RackLocationRecipe.objects.create(recipe_name=f'{layers}-{unloading}',
                layer_count=layers, roi_config={'cloud_center_config': config})
            with patch('apps.vision.rack_robot_points.workspace_context', return_value=fixture.context), patch.object(
                    rack_rivet, 'detect_rows', side_effect=fixture.detector), patch.object(
                    rack_rivet, 'measure_with_fallback', side_effect=[{'xyz_mm': p.tolist(), 'status': 'OK_ESTIMATE'} for p in fixture.xyz[:layers-1]]):
                summary = rack_rivet.recipe_summary(recipe)
                self.assertTrue(summary['ready'], summary)
                self.assertFalse(summary['template_required'])
                payload = evaluate_cloud(recipe, fixture.cloud, fixture.metadata, camera_image=fixture.image)
            self.assertTrue(payload['is_success'], payload)
            np.testing.assert_allclose(payload['robot_result']['current'], [[90,220,1300], [50,220,1300]][:layers-1])
            record = save_result(recipe, payload, layer_no=1)
            device = Mock()
            self.assertFalse(PlcVisionResultWriter(device_service=device).write(record)['success'])
            device.adapter.send_rack_offsets.assert_not_called()
''')
edit(path, "self.assertFalse(rack_rivet.recipe_summary(recipe)['template_ready'])", "self.assertFalse(rack_rivet.recipe_summary(recipe)['template_required'])\n        self.assertEqual(recipe.roi_config['cloud_center_config']['rack_layers'], 2)")
edit(path, "self.assertEqual(len(detail['rivet_template']['points']),2)", "self.assertFalse(detail['rivet_template']['template_required'])\n        self.assertEqual(detail['rivet_template']['point_names'], ['P1'])")
replace_method(path, 'test_three_crossbar_offsets_publish_all_three_groups', '''
def test_three_crossbars_preserve_absolute_coordinates_and_reject_plc(self):
    from unittest.mock import Mock
    from .rack_cloud_service import save_result
    from .rack_location import PlcVisionResultWriter
    with patch('apps.vision.rack_robot_points.workspace_context', return_value=self.fixture.context):
        self.assertTrue(rack_rivet.recipe_summary(self.recipe)['ready'])
    payload = self.evaluate()
    self.assertTrue(payload['is_success'], payload)
    self.assertEqual([p['name'] for p in payload['robot_points']], ['P1', 'P2', 'P3'])
    np.testing.assert_allclose(payload['robot_result']['current'], [[88,221,1303], [45,216,1294], [18,227,1309]])
    self.assertNotIn('robot_groups', payload)
    self.assertFalse(payload['plc_publish_allowed'])
    record = save_result(self.recipe, payload, layer_no=4)
    record.refresh_from_db()
    self.assertEqual(record.result_data['robot_points'], payload['robot_points'])
    device = Mock()
    self.assertFalse(PlcVisionResultWriter(device_service=device).write(record)['success'])
    device.adapter.send_rack_offsets.assert_not_called()
''')
replace_method(path, 'test_third_crossbar_limit_is_checked', '''
def test_absolute_position_is_not_compared_to_retired_offset_limit(self):
    payload = self.evaluate([[0,0,0], [0,0,0], [0,0,11]])
    self.assertTrue(payload['is_success'], payload)
    self.assertEqual(payload['robot_points'][2]['xyz'], [10., 220., 1311.])
    self.assertFalse(payload['plc_publish_allowed'])
''')
edit(path, "self.assertIsNone(payload['result']['delta_camera_mm'][missing])\n                self.assertIsNone(payload['robot_result']['offsets'][missing])\n                self.assertNotIn('ABC'[missing], payload['robot_groups'])\n                self.assertTrue(payload['plc_publish_allowed'])\n                expected_z = [0.0, 3.0, 3.0, 3.0, 0.0]\n                expected_z[missing + 1] = 0.0\n                self.assertEqual(payload['plc_payload']['z_compensations'], expected_z)", "self.assertIsNone(payload['robot_result']['current'][missing])\n                self.assertFalse(payload['robot_points'][missing]['success'])\n                self.assertEqual(payload['robot_points'][missing]['name'], f'P{missing+1}')\n                self.assertFalse(payload['plc_publish_allowed'])")
edit(path, "np.testing.assert_allclose(payload['robot_result']['offsets'][i], [-2, 1, 3])", "np.testing.assert_allclose(payload['robot_result']['current'][i], [88 - i*40, 221, 1303])")
replace_method(path, 'test_partial_template_compares_only_matching_valid_points', '''
def test_retired_partial_template_does_not_limit_current_coordinates(self):
    for valid_indexes in ((0, 1), (0,), ()):
        with self.subTest(valid_indexes=valid_indexes):
            reference = copy.deepcopy(self.reference)
            for i, point in enumerate(reference['measurement']['points']):
                if i not in valid_indexes:
                    point.update(success=False, xyz=None)
            self.recipe.roi_config['cloud_center_reference'] = reference
            self.recipe.save(update_fields=['roi_config'])
            with patch('apps.vision.rack_robot_points.workspace_context', return_value=self.fixture.context):
                self.assertTrue(rack_rivet.recipe_summary(self.recipe)['ready'])
            payload = self.evaluate([[1,2,3]] * 3)
            self.assertTrue(payload['is_success'], payload)
            np.testing.assert_allclose(payload['robot_result']['current'], [[88,221,1303], [48,221,1303], [8,221,1303]])
            self.recipe.refresh_from_db()
            self.assertEqual(self.recipe.roi_config['cloud_center_reference'], reference)
''')
edit(path, "measurement = response.json()['reference']['measurement']\n                self.assertEqual(measurement['points'], points)\n                if count:\n                    np.testing.assert_allclose(measurement['center_xyz'], self.fixture.xyz[:count].mean(axis=0))\n                else:\n                    self.assertIsNone(measurement['center_xyz'])", "self.assertIsNone(response.json()['reference'])\n                self.assertEqual(response.json()['config']['rack_layers'], 4)\n                self.recipe.refresh_from_db()\n                self.assertEqual(self.recipe.roi_config['cloud_center_reference']['measurement']['points'], points)")
edit(path, "self.assertEqual(calculation['skipped_points'], [f'P{i+1}' for i in missing])\n                self.assertIsNone(calculation['points'][2]['robot_offset_mm'])\n                self.assertEqual(calculation['points'][2]['status'], '三维取点未通过：NO_DEPTH')", "self.assertEqual([p['name'] for p in calculation['points'] if not p['success']], [f'P{i+1}' for i in missing])\n                self.assertIsNone(calculation['points'][2]['robot_xyz_mm'])\n                self.assertEqual(calculation['points'][2]['status'], 'NO_DEPTH')")
edit(path, "self.assertEqual(calculation['points'][0]['robot_offset_mm'], {'x': -2., 'y': 1., 'z': 3.})", "self.assertEqual(calculation['points'][0]['robot_xyz_mm'], [88., 221., 1303.])")
edit(path, "log = PLCListenerLog.objects.filter(event_code='vision.local_calculation_completed').latest('pk')\n                self.assertEqual(log.context['result_id'], record.pk)\n                self.assertEqual(log.context['task_id'], record.vision_task_id)\n                self.assertEqual(log.context['local_calculation'], calculation)\n                self.assertIn('本步骤未写 PLC', log.message)", "log = PLCListenerLog.objects.filter(event_code='vision.result').latest('pk')\n                self.assertEqual(log.context['recipe_id'], self.recipe.pk)\n                self.assertEqual(log.context['robot_points'], payload['robot_points'])\n                self.assertEqual(log.level, 'INFO' if len(missing) == 1 else 'ERROR')")
edit(path, "self.assertFalse(result['detection_only'])\n            self.assertFalse(result['plc_partial_groups'])\n            self.assertEqual(result['local_only_groups'], [])\n            self.assertTrue(result['plc_publish_allowed'])\n            self.assertIn('层高 Z 补偿', result['plc_note'])\n            self.assertEqual(len(result['robot_result']['offsets']),3)", "self.assertTrue(result['detection_only'])\n            self.assertFalse(result['plc_publish_allowed'])\n            self.assertIn('不写入 PLC', result['plc_note'])\n            self.assertEqual(len(result['robot_points']), 3)")
edit(path, "self.assertTrue(payload['plc_publish_allowed'], payload['plc_block_reason'])\n        self.assertEqual(set(payload['robot_groups']), {'A', 'B', 'C'})\n        self.assertEqual(payload['local_calculation']['skipped_points'], [])\n        np.testing.assert_allclose(payload['robot_result']['offsets'], [[-2, 1, 3], [-5, -4, -6], [8, 7, 9]])", "self.assertFalse(payload['plc_publish_allowed'])\n        self.assertTrue(all(p['success'] for p in payload['robot_points']))\n        np.testing.assert_allclose(payload['robot_result']['current'], [[88,221,1303], [45,216,1294], [18,227,1309]])")

edit('apps/devices/tests_plc_points_settings.py', "adapter.read_point('layer_delta_z1_1'), 2.0", "adapter.read_point('layer_delta_z1_1'), 2.75")
edit('apps/vision/tests_visual_recipe_color.py', "self.assertEqual(recipe.roi_config,{'keep':1})", "self.assertEqual(recipe.roi_config['keep'], 1)\n        self.assertEqual(recipe.roi_config['cloud_center_config']['rack_layers'], recipe.layer_count)")
edit('apps/workflow/tests_dual_rack.py', "binding1.save(update_fields=['product_codes'])", "binding1.manual_product_codes = ['PROD002']\n        binding1.save(update_fields=['product_codes', 'manual_product_codes'])")
edit('apps/workflow/tests_dual_rack.py', "[0.0, 3.0, 0.0, 0.0, 0.0]", "[0.0, 3.5, 0.0, 0.0, 0.0]")
edit('apps/workflow/tests_dual_rack.py', "[0.0, 6.0, 0.0, 0.0, 0.0]", "[0.0, 6.5, 0.0, 0.0, 0.0]")
edit('apps/workflow/tests_dual_rack.py', "rack_z_point_names(slot)], [999.0] * 5", "rack_z_point_names(slot)], [12.5] * 5")

path = 'apps/devices/tests_four_layer_local.py'
replace_method(path, 'test_preflight_allows_four_layers_and_still_checks_calibration', '''
def test_preflight_allows_four_layers_and_still_checks_calibration(self):
    import numpy as np
    from apps.vision.models import RackLocationRecipe
    from apps.vision.recipe_readiness import validate_automatic_recipe
    actual = RackLocationRecipe.objects.create(recipe_name='four', layer_count=4)
    context = {'capture_pose_slot': 1, 'T_base_flange': np.eye(4).tolist(), 'T_flange_camera': np.eye(4).tolist()}
    with patch('apps.vision.rack_robot_points.workspace_context', return_value=context) as validate:
        validate_automatic_recipe(actual)
        validate.assert_called_once()
        validate.side_effect = ValueError('invalid calibration')
        with self.assertRaisesRegex(ValueError, 'invalid calibration'):
            validate_automatic_recipe(actual)
''')
replace_method(path, 'test_debug_writes_z_compensations_on_ok_and_999_on_ng', '''
def test_debug_reports_ok_or_ng_without_plc_writes_and_consumes_trigger_once(self):
    for passed in (True, False):
        with self.subTest(passed=passed):
            plc = Mock()
            plc.read_point.return_value = True
            capture = Mock(return_value={'is_success': passed, 'robot_points': [],
                                        'error_message': '' if passed else 'no depth'})
            state = dict(phase='WAIT_TRIGGER', recipe_id=1, layer_no=4, rack_slot=1)
            step(state, plc, capture)
            step(state, plc, capture)
            self.assertEqual(state['ok'], passed)
            self.assertTrue(state['done'])
            capture.assert_called_once()
            plc.write_point.assert_not_called()
            plc.read_point.return_value = False
            step(state, plc, capture)
            self.assertEqual(state['phase'], 'WAIT_TRIGGER')
''')
replace_method(path, 'test_capture_persists_actual_ok_or_ng_and_allows_first_two_groups_for_plc', '''
def test_manual_capture_retains_absolute_result_without_publication(self):
    for passed in (True, False):
        data = {'is_success': passed, 'detection_only': True, 'plc_publish_allowed': False,
                'output_mode': 'robot_absolute_xyz', 'robot_points': [],
                'error_message': '' if passed else 'no calibration'}
        with patch('apps.vision.models.RackLocationRecipe.objects.get', return_value=recipe()), patch(
                'apps.vision.rack_location.Rack3DLocator.capture', return_value={}), patch(
                'apps.vision.rack_location.RackLocationService.calculate_workbench', return_value=data):
            output = capture_position(1, 4)
        self.assertEqual(output, data)
        self.assertEqual(VisionTask.objects.latest('pk').status, 'SUCCESS' if passed else 'FAILED')
''')
edit(path, "'layer_delta_z2_0': 10.0, 'layer_delta_z2_1': 23.0, 'layer_delta_z2_2': 36.0,\n             'layer_delta_z2_3': 49.0, 'layer_delta_z2_4': 50.0", "'layer_delta_z2_0': 0.0, 'layer_delta_z2_1': 3.0, 'layer_delta_z2_2': 6.0,\n             'layer_delta_z2_3': 9.0, 'layer_delta_z2_4': 0.0")

path = 'apps/vision/tests_rivet_rows.py'
edit(path, "self.assertTrue(payload.get('teaching_only'),payload)", "self.assertFalse(payload['is_success'], payload)\n                self.assertEqual(payload['error_code'], 'ROBOT_CALIBRATION')\n                self.assertFalse(payload['plc_publish_allowed'])")
edit(path, "data.update(action='save_template',teach_token=payload['teach_token'])", "data.update(action='save_template')")
edit(path, "self.assertEqual(saved.status_code,200,saved.content)", "self.assertEqual(saved.status_code,400,saved.content)")
edit(path, "config=self.one.roi_config['cloud_center_config']\n        self.assertEqual(config['rois'],[])\n        self.assertEqual(config['selection_mode'],MODE)\n        self.assertEqual(self.one.roi_config['cloud_center_reference']['config']['selected_row'],'bottom')", "self.assertNotIn('cloud_center_reference', self.one.roi_config)")
edit(path, "self.assertEqual(plc.read_point('layer_delta_z2_1'),3)", "self.assertEqual(plc.read_point('layer_delta_z2_1'),0)")

edit('tools/verify_release_current.py', "'apps.devices.trajectory',", "'apps.devices.trajectory_recipe', 'apps.vision.rack_absolute', 'apps.mes.models',\n               'apps.mes.migrations.0012_localbinding_recovery_codes',")
edit('tools/verify_release_current.py', "'templates/devices/robot_trajectory.html'", "'templates/devices/trajectory_recipe.html', 'static/devices/trajectory_recipe.js',\n                     'staticfiles/devices/trajectory_recipe.js'")
edit('tools/smoke_release_pages.py', '''assert all(f'name="{code}_{slot}_{index}"' in trajectory_page.text
                       for code in ('2LayerRack', '3LayerRack', '4LayerRack', '5LayerRack')
                       for slot in (1, 2) for index in range(5))''', '''assert all(f'id="{name}"' in trajectory_page.text
                       for name in ('rack-layers', 'rack-rows', 'rack-fallback', 'rack-recipes'))
            trajectory_js = http.get(base + '/static/devices/trajectory_recipe.js', timeout=5)
            assert trajectory_js.status_code == 200 and 'rows_bottom_up' in trajectory_js.text''')
