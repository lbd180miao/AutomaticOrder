import copy
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from django.test import TestCase

from . import rack_rivet
from .rack_robot_points import robot_point_difference
from .rack_cloud_service import evaluate_cloud


class RivetTests(TestCase):
    def setUp(self):
        self.cloud = np.zeros((60, 60, 3))
        self.image = np.zeros((60, 60), np.uint8)
        self.config = {'algorithm': 'rivet', 'selection_mode': rack_rivet.MODE, 'selected_row': 'bottom', 'rack_slot': 1, 'rack_layers': 3, 'imageSize': [60, 60],
                       'rois': []}
        self.metadata = {'source': 'rvc_camera', 'camera': {'pointcloud_unit': 'mm', 'sn': 'test'}}
        self.xyz = np.array([[20., 10., 1000.], [20., 50., 1000.]])
        self.context = {'capture_pose_slot': 1, 'T_flange_camera': np.eye(4).tolist(),
                        'T_base_flange': [[0,-1,0,100], [1,0,0,200], [0,0,1,300], [0,0,0,1]]}

    def measurement(self, xyz):
        return {'success': True, 'coordinateSystem': 'camera', 'unit': 'mm',
                'points': [dict(name=f'P{i+1}', xyz=p.tolist(), success=True) for i,p in enumerate(xyz)]}

    def detector(self, gray, rack_layers=4, **kwargs):
        rows = {row: [dict(u=10.+i*20, v=y, ranking_score=90., score=90., radius_px=5.)
                      for i in range(rack_layers-1)] for row, y in [('top', 5.), ('bottom', 10.)]}
        return dict(success=True, rows=rows, counts={}, error='')

    def test_crossbar_rivets_use_same_centers_as_preview(self):
        def measurement(cloud, hit):
            index = int(hit['u'] // 20)
            return {'xyz_mm': self.xyz[index].tolist(), 'status': 'OK_ESTIMATE'}
        with patch.object(rack_rivet, 'detect_rows', side_effect=self.detector) as detect, patch.object(
                rack_rivet, 'measure_with_fallback', side_effect=measurement) as take_point:
            previews = [rack_rivet.measure(self.cloud, self.image, self.config, self.metadata, preview_target=target)
                        for target in rack_rivet.TARGETS[:2]]
            detect.reset_mock()
            take_point.reset_mock()
            result = rack_rivet.measure(self.cloud, self.image, self.config, self.metadata)
            self.assertEqual(detect.call_count, 1)
            self.assertEqual(take_point.call_count, 2)
        self.assertTrue(result['success'])
        for point, preview in zip(result['points'], previews):
            self.assertEqual(point['pixel'], preview['points'][0]['pixel'])
            self.assertEqual(point['xyz'], preview['points'][0]['xyz'])
        self.assertNotIn('relative_vectors', result)

    def test_unloading_preview_and_reference(self):
        self.config['rack_layers'] = 2
        self.config['rack_layout'] = 'unloading'
        with patch.object(rack_rivet, 'detect_rows', side_effect=self.detector), patch.object(
                rack_rivet, 'measure_with_fallback', side_effect=[
                    {'xyz_mm': self.xyz[i].tolist()} for i in (0, 0)]):
            preview = rack_rivet.measure(self.cloud, self.image, self.config, self.metadata, preview_target='P1_rivet')
            self.assertEqual(preview['pixels'], [[10., 10.]])
            reference = rack_rivet.build_template(self.cloud, self.config, self.metadata, self.image)
        self.assertNotIn('reference_point', reference)
        offsets = robot_point_difference(reference['measurement'], reference, self.context)['offsets']
        np.testing.assert_allclose(offsets, [[0, 0, 0]])

    def test_preview_rejects_ambiguous_rows_without_measuring(self):
        detection = dict(success=False, rows={}, counts={}, error='存在多组相近铆钉排列')
        with patch.object(rack_rivet, 'detect_rows', return_value=detection), patch.object(
                rack_rivet, 'measure_with_fallback') as measure:
            preview = rack_rivet.measure(self.cloud, self.image, self.config, self.metadata, preview_target='P1_rivet')
        self.assertFalse(preview['success'])
        self.assertEqual(preview['pixels'], [None])
        measure.assert_not_called()

    def test_preview_returns_only_requested_row_point(self):
        with patch.object(rack_rivet, 'detect_rows', side_effect=self.detector), patch.object(
                rack_rivet, 'measure_with_fallback', return_value={'xyz_mm': [1, 2, 3]}) as measure:
            preview = rack_rivet.measure(self.cloud, self.image, self.config, self.metadata, preview_target='P2_rivet')
        self.assertEqual(preview['pixels'], [[30., 10.]])
        measure.assert_called_once()

    def test_preview_retains_candidate_but_rejects_unstable_depth(self):
        measurement = dict(xyz_mm=None, status='UNSTABLE_DEPTH',
                           depth_spread_mm=13.93247, valid_count=206, sample_count=211)
        with patch.object(rack_rivet, 'detect_rows', side_effect=self.detector), patch.object(
                rack_rivet, 'measure_with_fallback', return_value=measurement):
            result = rack_rivet.measure(self.cloud, self.image, self.config, self.metadata, preview_target='P1_rivet')
        self.assertFalse(result['success'])
        self.assertEqual(result['pixels'], [[10., 10.]])
        self.assertEqual(result['detections'][0]['measurement'], measurement)
        self.assertIn('13.93 mm', result['errorMessage'])
        self.assertIn('206/211', result['errorMessage'])

    def test_large_bright_head_uses_boundary_despite_texture_proposal(self):
        import cv2
        from .rack_rivet_detection import detect_image
        for center, radius in [((40, 45), 15), ((65, 55), 18)]:
            image = np.full((100, 120), 30, np.uint8)
            cv2.circle(image, center, radius, 230, -1)
            with patch('apps.vision.rack_rivet_detection.appearance_detect') as appearance:
                hits, counts = detect_image(image, (0, 0, 120, 100))
            appearance.assert_not_called()
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]['center_method'], 'boundary_circle_fit')
            np.testing.assert_allclose([hits[0]['u'], hits[0]['v']], center, atol=1.)
            self.assertAlmostEqual(hits[0]['radius_px'], radius, delta=1.)

    def test_displacement_includes_whole_rack_translation(self):
        reference = {'measurement': self.measurement(self.xyz)}
        moved = self.xyz + [100, 200, 300]
        moved[0] += [1, 2, 3]
        moved[1] += [-4, 5, -6]
        result = robot_point_difference(self.measurement(moved), reference, self.context)
        np.testing.assert_allclose(result['offsets'], [[-202, 101, 303], [-205, 96, 294]])
        fixed = robot_point_difference(self.measurement(self.xyz+[10,20,30]), reference, self.context)
        np.testing.assert_allclose(fixed['offsets'], [[-20, 10, 30], [-20, 10, 30]])

    def test_dark_ring_center_replaces_its_crescent_highlight_only(self):
        from . import rack_rivet_detection as detection
        head = dict(u=50., v=50., radius_px=15., ranking_score=60.,
                    center_method='dark_core_radial_rim')
        crescent = dict(u=37., v=42., radius_px=7., ranking_score=130.,
                        center_method='stable_ellipse')
        other = dict(u=90., v=90., radius_px=7., ranking_score=120.,
                     center_method='stable_ellipse')
        with patch.object(detection.rivet_test, 'detect', return_value=[crescent, other]), patch.object(
                detection, '_annular_heads', return_value=[]), patch.object(
                detection, '_dark_heads', return_value=[head]):
            hits, _ = detection.detect_image(self.image, (0, 0, 60, 60))
        self.assertNotIn(crescent, hits)
        self.assertIn(head, hits)
        self.assertIn(other, hits)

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

    def test_legacy_reference_template_is_rejected_and_preserved(self):
        legacy = {'version': 'rivet_relative_v1', 'reference_point': 'P3'}
        original = copy.deepcopy(legacy)
        with self.assertRaisesRegex(ValueError, '旧参考点模板'):
            rack_rivet.match_template(self.cloud, self.metadata, legacy, self.image)
        self.assertEqual(legacy, original)

    def test_each_rack_uses_its_own_standard(self):
        current = self.measurement(self.xyz + [2, 3, 4])
        left = {'measurement': self.measurement(self.xyz)}
        right = {'measurement': self.measurement(self.xyz + [10, 20, 30])}
        np.testing.assert_allclose(robot_point_difference(current, left, self.context)['offsets'],
                                   [[-3, 2, 4], [-3, 2, 4]])
        np.testing.assert_allclose(robot_point_difference(current, right, self.context)['offsets'],
                                   [[17, -8, -26], [17, -8, -26]])

    def test_missing_ambiguous_or_bad_depth_rejects_template(self):
        for detection in [dict(success=False, rows={}, counts={}, error='未找到上下排'),
                          dict(success=False, rows={}, counts={}, error='多组相近排列'), self.detector(self.image)]:
            with self.subTest(detection=detection), patch.object(rack_rivet, 'detect_rows', return_value=detection), patch.object(
                    rack_rivet, 'measure_with_fallback', return_value={'xyz_mm': None, 'status': 'NO_DEPTH'}):
                with self.assertRaises(ValueError):
                    rack_rivet.build_template(self.cloud, self.config, self.metadata, self.image)

    def test_duplicate_measurement_point_is_rejected(self):
        current = self.measurement(self.xyz)
        current['points'].append(copy.deepcopy(current['points'][0]))
        with self.assertRaisesRegex(ValueError, '参考点坐标无效'):
            robot_point_difference(current, {'measurement': self.measurement(self.xyz)}, self.context)

    def test_old_template_missing_image_and_changed_pose_rejected(self):
        with self.assertRaises(ValueError):
            rack_rivet.match_template(self.cloud, self.metadata, {'version':'cloud_match_v1'}, self.image)
        with self.assertRaises(ValueError):
            rack_rivet.measure(self.cloud, None, self.config, self.metadata)
        reference = {'measurement': self.measurement(self.xyz)}
        reference['measurement']['robot_transform_context'] = copy.deepcopy(self.context)
        reference['measurement']['robot_transform_context']['T_base_flange'] = np.eye(4).tolist()
        result = robot_point_difference(self.measurement(self.xyz), reference, self.context)
        np.testing.assert_allclose(result['offsets'], [[70, 210, 300], [30, 170, 300]])


from django.test import TestCase, override_settings


@override_settings(MIDDLEWARE=[])
class RivetEndpointTests(TestCase):
    def test_save_reload_evaluate_and_history(self):
        import json
        import tempfile
        from pathlib import Path
        import cv2
        from django.urls import reverse
        from .models import RackLocationRecipe, RackLocationResult
        from .rack_location import result_payload, PlcVisionResultWriter
        fixture = RivetTests(); fixture.setUp()
        with tempfile.TemporaryDirectory() as folder, override_settings(MEDIA_ROOT=folder), patch.object(
                rack_rivet, 'detect_rows', side_effect=fixture.detector), patch.object(
                rack_rivet, 'measure_with_fallback', side_effect=[{'xyz_mm': p.tolist(), 'status': 'OK_ESTIMATE'}
                    for p in list(fixture.xyz)*2]), patch('apps.vision.rack_robot_points.workspace_context', return_value=fixture.context), patch(
                'apps.vision.rack_cloud_service.archive_history'):
            root = Path(folder)
            np.save(root/'frame.npy', fixture.cloud)
            cv2.imwrite(str(root/'frame_image2d.png'), fixture.image)
            (root/'frame.units.json').write_text(json.dumps({'unit':'mm', 'capture_metadata':fixture.metadata}))
            recipe = RackLocationRecipe.objects.create(recipe_name='rivet-test', roi_config={'cloud_center_config': fixture.config})
            base = {'recipe_id':recipe.pk, 'pointcloud_token':'frame.npy', 'algorithm':'rivet'}
            def post(name, body):
                return self.client.post(reverse('vision:rack_dual_point_'+name), json.dumps(body), content_type='application/json')
            prepared = post('prepare', base)
            self.assertEqual(prepared.status_code, 200, prepared.content)
            body = {**base, **{key:prepared.json()[key] for key in ('image_token','cloud_token')}, 'config':fixture.config}
            saved = post('cloud_match', {**body,'action':'save_template'})
            self.assertEqual(saved.status_code, 400, saved.content)
            self.assertEqual(post('prepare', base).status_code, 200)
            evaluated = post('cloud_match', body)
            self.assertEqual(evaluated.status_code, 200, evaluated.content)
            self.assertTrue(evaluated.json()['is_success'], evaluated.content)
            record = RackLocationResult.objects.get(pk=evaluated.json()['result_id'])
            self.assertFalse(PlcVisionResultWriter().write(record)['success'])
            history = result_payload(record)
            self.assertEqual(history['output_mode'], 'robot_absolute_xyz')
            self.assertFalse(history['plc_payload']['plc_publish_allowed'])
            np.testing.assert_allclose(history['robot_result']['current'], [[90, 220, 1300], [50, 220, 1300]])
            # A layer-three recipe cannot silently become a two-layer recipe
            # while retaining detection layer three, via either save entry point.
            recipe.layer_no = 3
            recipe.save(update_fields=['layer_no'])
            two = copy.deepcopy(fixture.config)
            two['rack_layers'] = 2
            for endpoint, extra in [('save', {}), ('cloud_match', {'action': 'save_template'})]:
                with patch.object(rack_rivet, 'build_template', return_value={'measurement': {}}):
                    rejected = post(endpoint, {**body, 'config': two, **extra})
                self.assertEqual(rejected.status_code, 400, rejected.content)
                recipe.refresh_from_db()
                self.assertEqual(recipe.layer_count, 3)
                self.assertEqual(recipe.layer_no, 3)
                self.assertEqual(recipe.roi_config['cloud_center_config'], fixture.config)


class RivetRecipeContractTests(TestCase):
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

    def test_2d_endpoints_retired_and_data_preserved(self):
        from .models import VisionRecipe
        original=VisionRecipe.objects.create(name='historical',recipe_type='FOAM_2D')
        for url in ['/vision/api/recipes/','/vision/api/recipes/foam-2d/create/','/vision/api/foam/rack-specs/']:
            self.assertEqual(self.client.post(url).status_code,410)
        self.assertTrue(VisionRecipe.objects.filter(pk=original.pk).exists())
        page=self.client.get('/vision/recipes/')
        self.assertContains(page,'视觉配方管理')
        self.assertNotContains(page,'泡棉检测配方')
        self.assertNotContains(self.client.get('/vision/foam-inspector/?legacy=1'),'单图 / 原配方示教')

    def test_layer_changes_sync_configuration_and_preserve_historical_template(self):
        import json
        from .models import RackLocationRecipe
        fixture=RivetTests();fixture.setUp()
        with patch.object(rack_rivet,'detect_rows',side_effect=fixture.detector),patch.object(rack_rivet,'measure_with_fallback',side_effect=[dict(xyz_mm=p.tolist(),status='OK_ESTIMATE') for p in fixture.xyz]):
            ref=rack_rivet.build_template(fixture.cloud,fixture.config,fixture.metadata,fixture.image)
        recipe=RackLocationRecipe.objects.create(recipe_name='layers',layer_count=3,roi_config={'cloud_center_config':fixture.config,'cloud_center_reference':ref})
        response=self.client.patch('/vision/api/vision/3d/recipes/',json.dumps({'id':recipe.pk,'layer_count':2}),content_type='application/json')
        self.assertEqual(response.status_code,200,response.content)
        recipe.refresh_from_db()
        self.assertFalse(rack_rivet.recipe_summary(recipe)['template_required'])
        self.assertEqual(recipe.roi_config['cloud_center_config']['rack_layers'], 2)
        self.assertEqual(recipe.roi_config['cloud_center_reference'],ref)
        detail=self.client.get(f'/vision/api/vision/3d/recipes/?id={recipe.pk}').json()['recipes'][0]
        self.assertFalse(detail['rivet_template']['template_required'])
        self.assertEqual(detail['rivet_template']['point_names'], ['P1'])


class FourLayerRivetTests(TestCase):
    def setUp(self):
        from .models import RackLocationRecipe
        fixture = RivetTests(); fixture.setUp()
        self.fixture = fixture
        fixture.config['rack_layers'] = 4
        fixture.xyz = np.vstack([fixture.xyz, [20., 90., 1000.]])
        with patch.object(rack_rivet, 'detect_rows', side_effect=fixture.detector), patch.object(
                rack_rivet, 'measure_with_fallback', side_effect=self.measures(fixture.xyz)):
            self.reference = rack_rivet.build_template(fixture.cloud, fixture.config, fixture.metadata, fixture.image)
        self.recipe = RackLocationRecipe.objects.create(recipe_name='four-crossbars', layer_count=4,
            layer_no=4, roi_config={'cloud_center_config': fixture.config,
                                   'cloud_center_reference': self.reference})

    def measures(self, xyz):
        return [dict(xyz_mm=p.tolist(), status='OK_ESTIMATE') for p in xyz]

    def evaluate(self, shift=None):
        f = self.fixture
        moved = f.xyz + (np.asarray(shift) if shift is not None else [[1,2,3], [-4,5,-6], [7,-8,9]])
        with patch.object(rack_rivet, 'detect_rows', side_effect=f.detector), patch.object(
                rack_rivet, 'measure_with_fallback', side_effect=self.measures(moved)), patch(
                'apps.vision.rack_robot_points.workspace_context', return_value=f.context):
            return evaluate_cloud(self.recipe, f.cloud, f.metadata, camera_image=f.image, layer_no=4)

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

    def test_absolute_position_is_not_compared_to_retired_offset_limit(self):
        payload = self.evaluate([[0,0,0], [0,0,0], [0,0,11]])
        self.assertTrue(payload['is_success'], payload)
        self.assertEqual(payload['robot_points'][2]['xyz'], [10., 220., 1311.])
        self.assertFalse(payload['plc_publish_allowed'])

    def test_any_two_rivets_continue_local_calculation_without_reindexing(self):
        f = self.fixture
        for missing in (0, 1, 2):
            with self.subTest(missing=missing):
                samples = self.measures(f.xyz + [1, 2, 3])
                samples[missing] = dict(xyz_mm=None, status='NO_DEPTH')
                with patch.object(rack_rivet, 'detect_rows', side_effect=f.detector), patch.object(
                        rack_rivet, 'measure_with_fallback', side_effect=samples), patch(
                        'apps.vision.rack_robot_points.workspace_context', return_value=f.context):
                    payload = evaluate_cloud(self.recipe, f.cloud, f.metadata, camera_image=f.image)
                self.assertTrue(payload['is_success'], payload['error_message'])
                self.assertIsNone(payload['robot_result']['current'][missing])
                self.assertFalse(payload['robot_points'][missing]['success'])
                self.assertEqual(payload['robot_points'][missing]['name'], f'P{missing+1}')
                self.assertFalse(payload['plc_publish_allowed'])
                for i in set(range(3)) - {missing}:
                    np.testing.assert_allclose(payload['robot_result']['current'][i], [88 - i*40, 221, 1303])

    def test_only_one_valid_rivet_is_ng_and_partial_template_is_saved(self):
        f = self.fixture
        samples = self.measures(f.xyz)
        samples[2] = dict(xyz_mm=None, status='NO_DEPTH')
        with patch.object(rack_rivet, 'detect_rows', side_effect=f.detector), patch.object(
                rack_rivet, 'measure_with_fallback', side_effect=samples):
            reference = rack_rivet.build_template(f.cloud, f.config, f.metadata, f.image)
            self.assertTrue(reference['measurement']['success'])
            self.assertIsNone(reference['measurement']['points'][2]['xyz'])
        samples[1] = dict(xyz_mm=None, status='NO_DEPTH')
        with patch.object(rack_rivet, 'detect_rows', side_effect=f.detector), patch.object(
                rack_rivet, 'measure_with_fallback', side_effect=samples):
            payload = evaluate_cloud(self.recipe, f.cloud, f.metadata, camera_image=f.image)
        self.assertFalse(payload['is_success'])
        self.assertFalse(payload['plc_publish_allowed'])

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

    def test_canvas_ignores_partial_reference_without_erasing_it(self):
        import json
        import tempfile
        from pathlib import Path
        from django.urls import reverse
        from . import rack_dual_point_views as views
        for count in (2, 1, 0):
            with self.subTest(valid_points=count), tempfile.TemporaryDirectory() as folder:
                points = copy.deepcopy(self.reference['measurement']['points'])
                for point in points[count:]:
                    point.update(success=False, xyz=None, status='NO_DEPTH')
                self.recipe.roi_config['cloud_center_reference']['measurement']['points'] = points
                self.recipe.save(update_fields=['roi_config'])
                path = Path(folder) / 'frame.npy'
                path.write_bytes(b'frame')
                with patch.object(views, '_original_image', return_value=path), patch.object(
                        views, '_read_image', return_value=self.fixture.image), patch.object(
                        views, '_cloud_path', return_value=path):
                    response = self.client.post(reverse('vision:rack_dual_point_prepare'),
                        json.dumps({'recipe_id': self.recipe.pk}), content_type='application/json')
                self.assertEqual(response.status_code, 200, response.content)
                self.assertIsNone(response.json()['reference'])
                self.assertEqual(response.json()['config']['rack_layers'], 4)
                self.recipe.refresh_from_db()
                self.assertEqual(self.recipe.roi_config['cloud_center_reference']['measurement']['points'], points)

    def test_local_partial_calculation_persists_data_and_linked_log(self):
        from apps.devices.models import PLCListenerLog
        from .models import RackLocationResult
        f = self.fixture
        for missing in ((2,), (1, 2)):
            with self.subTest(missing=missing):
                samples = self.measures(f.xyz + [1, 2, 3])
                for index in missing:
                    samples[index] = dict(xyz_mm=None, status='NO_DEPTH')
                with patch.object(rack_rivet, 'detect_rows', side_effect=f.detector), patch.object(
                        rack_rivet, 'measure_with_fallback', side_effect=samples), patch(
                        'apps.vision.rack_robot_points.workspace_context', return_value=f.context), patch(
                        'apps.vision.rack_cloud_service.save_history_images'), patch(
                        'apps.vision.rack_cloud_service.archive_history'):
                    payload = evaluate_cloud(self.recipe, f.cloud, f.metadata,
                                             camera_image=f.image, save_record=True)
                record = RackLocationResult.objects.get(pk=payload['result_id'])
                calculation = record.result_data['local_calculation']
                self.assertEqual(record.is_success, len(missing) == 1)
                self.assertEqual(calculation['valid_roi_count'], 3 - len(missing))
                self.assertEqual([p['name'] for p in calculation['points'] if not p['success']], [f'P{i+1}' for i in missing])
                self.assertIsNone(calculation['points'][2]['robot_xyz_mm'])
                self.assertEqual(calculation['points'][2]['status'], '三维取点未通过：NO_DEPTH')
                if len(missing) == 1:
                    self.assertEqual(calculation['points'][0]['robot_xyz_mm'], [88., 221., 1303.])
                log = PLCListenerLog.objects.filter(event_code='vision.result').latest('pk')
                self.assertEqual(log.context['recipe_id'], self.recipe.pk)
                self.assertEqual(log.context['robot_points'], payload['robot_points'])
                self.assertEqual(log.level, 'INFO' if len(missing) == 1 else 'ERROR')

    def test_automatic_rows_do_not_require_legacy_rois(self):
        from .rack_cloud_roi import config_status
        config = copy.deepcopy(self.fixture.config)
        config['rois'] = []
        self.assertTrue(config_status(config)['is_complete'])
        with patch.object(rack_rivet, 'detect_rows', side_effect=self.fixture.detector), patch.object(
                rack_rivet, 'measure_with_fallback', side_effect=self.measures(self.fixture.xyz)):
            self.assertTrue(rack_rivet.measure(self.fixture.cloud, self.fixture.image, config, self.fixture.metadata)['success'])

    def test_four_layer_recipe_create_and_copy(self):
        import json
        url = '/vision/api/vision/3d/recipes/'
        response = self.client.post(url, json.dumps({'recipe_name':'four-new', 'rack_type':'four',
            'layer_count':4, 'layer_no':4}), content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        response = self.client.post(url, json.dumps({'source_recipe_id':self.recipe.pk,
            'recipe_name':'four-copy', 'rack_type':'four-copy', 'layer_count':4}), content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)


    def test_workbench_returns_four_layer_absolute_coordinates_without_plc_output(self):
        import json
        import tempfile
        from pathlib import Path
        from django.urls import reverse
        import cv2
        f=self.fixture
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory), patch.object(
                rack_rivet,'detect_rows',side_effect=f.detector), patch.object(
                rack_rivet,'measure_with_fallback',side_effect=self.measures(f.xyz)), patch(
                'apps.vision.rack_robot_points.workspace_context',return_value=f.context), patch(
                'apps.vision.rack_cloud_service.archive_history'):
            root=Path(directory)
            np.save(root/'frame.npy',f.cloud)
            cv2.imwrite(str(root/'frame_image2d.png'),f.image)
            (root/'frame.units.json').write_text(json.dumps({'unit':'mm','capture_metadata':f.metadata}))
            data={'recipe_id':self.recipe.pk,'pointcloud_token':'frame.npy','algorithm':'rivet','layer_no':4}
            prepared=self.client.post(reverse('vision:rack_dual_point_prepare'),json.dumps(data),content_type='application/json')
            self.assertEqual(prepared.status_code,200,prepared.content)
            data.update({key:prepared.json()[key] for key in ('image_token','cloud_token')})
            response=self.client.post(reverse('vision:rack_dual_point_cloud_match'),json.dumps(data),content_type='application/json')
            self.assertEqual(response.status_code,200,response.content)
            result=response.json()
            self.assertTrue(result['is_success'],result)
            self.assertTrue(result['detection_only'])
            self.assertFalse(result['plc_publish_allowed'])
            self.assertIn('不写入 PLC', result['plc_note'])
            self.assertEqual(len(result['robot_points']), 3)

    def test_legacy_candidate_coordinates_do_not_replace_current_measurements(self):
        f = self.fixture
        legacy_ref = copy.deepcopy(self.reference)
        legacy_ref['measurement']['points'][1].update(success=False, xyz=None, status='UNSTABLE_DEPTH')
        legacy_ref['measurement']['detections'][1]['measurement'] = {
            'xyz_mm': None,
            'candidate_xyz_mm': f.xyz[1].tolist(),
            'status': 'UNSTABLE_DEPTH',
        }
        self.recipe.roi_config['cloud_center_reference'] = legacy_ref
        self.recipe.save(update_fields=['roi_config'])
        payload = self.evaluate([[1, 2, 3], [-4, 5, -6], [7, -8, 9]])
        self.assertTrue(payload['is_success'], payload['error_message'])
        self.assertFalse(payload['plc_publish_allowed'])
        self.assertTrue(all(p['success'] for p in payload['robot_points']))
        np.testing.assert_allclose(payload['robot_result']['current'], [[88,221,1303], [45,216,1294], [18,227,1309]])
