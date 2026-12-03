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
        self.config = {'algorithm': 'rivet', 'rack_layers': 3, 'imageSize': [60, 60],
                       'rois': [dict(target=name, x=i*20, y=0, width=20, height=20)
                                for i, name in enumerate(rack_rivet.TARGETS[:2])]}
        self.metadata = {'source': 'rvc_camera', 'camera': {'pointcloud_unit': 'mm', 'sn': 'test'}}
        self.xyz = np.array([[20., 10., 1000.], [20., 50., 1000.]])
        self.context = {'T_flange_camera': np.eye(4).tolist(),
                        'T_base_flange': [[0,-1,0,100], [1,0,0,200], [0,0,1,300], [0,0,0,1]]}

    def measurement(self, xyz):
        return {'success': True, 'coordinateSystem': 'camera', 'unit': 'mm',
                'points': [dict(name=f'P{i+1}', xyz=p.tolist(), success=True) for i,p in enumerate(xyz)]}

    def detector(self, gray, roi, *args):
        return [dict(u=roi[0]+10., v=10., ranking_score=90., score=90.)], {}

    def test_crossbar_rivets_use_same_centers_as_single_roi_mode(self):
        def measurement(cloud, hit):
            index = int(hit['u'] // 20)
            return {'xyz_mm': self.xyz[index].tolist(), 'status': 'OK_ESTIMATE'}

        with patch.object(rack_rivet, 'detect_image', side_effect=self.detector) as detect, patch.object(
                rack_rivet, 'measure_with_fallback', side_effect=measurement) as take_point:
            previews = [rack_rivet.inspect_roi(self.cloud, self.image, self.config, self.metadata, target)
                        for target in rack_rivet.TARGETS[:2]]
            preview_calls = detect.call_args_list[:]
            detect.reset_mock()
            take_point.reset_mock()
            result = rack_rivet.measure(self.cloud, self.image, self.config, self.metadata)
            self.assertEqual(detect.call_count, 2)
            self.assertEqual(take_point.call_count, 2)
            for before, after in zip(preview_calls, detect.call_args_list):
                np.testing.assert_array_equal(before.args[0], after.args[0])
                self.assertEqual(before.args[1:], after.args[1:])
        self.assertTrue(result['success'])
        for point, detection, preview in zip(result['points'], result['detections'], previews):
            center = preview['rivets'][0]
            self.assertEqual(point['pixel'], center['pixel'])
            self.assertEqual(point['xyz'], center['measurement']['xyz_mm'])
            self.assertEqual(detection['measurement'], center['measurement'])
        self.assertNotIn('relative_vectors', result)

    def test_unloading_preview_and_reference(self):
        self.config['rack_layers'] = 2
        self.config['rack_layout'] = 'unloading'
        self.config['rois'].pop(1)
        with patch.object(rack_rivet, 'detect_image', side_effect=self.detector), patch.object(
                rack_rivet, 'measure_with_fallback', side_effect=[
                    {'xyz_mm': self.xyz[i].tolist()} for i in (0, 0)]):
            preview = rack_rivet.measure(self.cloud, self.image, self.config, self.metadata, preview_target='P1_rivet')
            self.assertEqual(preview['pixels'], [[10., 10.]])
            reference = rack_rivet.build_template(self.cloud, self.config, self.metadata, self.image)
        self.assertNotIn('reference_point', reference)
        offsets = robot_point_difference(reference['measurement'], reference, self.context)['offsets']
        np.testing.assert_allclose(offsets, [[0, 0, 0]])

    def test_preview_rejects_ambiguous_candidates_without_measuring(self):
        hits = [dict(u=10., v=10., ranking_score=90.),
                dict(u=16., v=10., ranking_score=89.)]
        with patch.object(rack_rivet, 'detect_image', return_value=(hits, {})), patch.object(
                rack_rivet, 'measure_with_fallback') as measure:
            preview = rack_rivet.inspect_roi(self.cloud, self.image, self.config, self.metadata, 'P1_rivet')
        self.assertFalse(preview['success'])
        self.assertEqual(preview['rivets'], [])
        self.assertIn('多个', preview['errorMessage'])
        measure.assert_not_called()

    def test_preview_returns_only_unique_winner(self):
        hits = [dict(u=16., v=10., ranking_score=30.),
                dict(u=10., v=10., ranking_score=90.)]
        with patch.object(rack_rivet, 'detect_image', return_value=(hits, {})), patch.object(
                rack_rivet, 'measure_with_fallback', return_value={'xyz_mm': [1, 2, 3]}) as measure:
            preview = rack_rivet.inspect_roi(self.cloud, self.image, self.config, self.metadata, 'P1_rivet')
        self.assertEqual(preview['pixels'], [[10., 10.]])
        measure.assert_called_once()

    def test_preview_retains_candidate_but_rejects_unstable_depth(self):
        hit = dict(u=10., v=10., ranking_score=90.)
        measurement = dict(xyz_mm=None, status='UNSTABLE_DEPTH',
                           depth_spread_mm=13.93247, valid_count=206, sample_count=211)
        with patch.object(rack_rivet, 'detect_image', return_value=([hit], {})), patch.object(
                rack_rivet, 'measure_with_fallback', return_value=measurement):
            result = rack_rivet.inspect_roi(self.cloud, self.image, self.config, self.metadata, 'P1_rivet')
        self.assertFalse(result['success'])
        self.assertEqual(result['pixels'], [[10., 10.]])
        self.assertEqual(result['rivets'][0]['measurement'], measurement)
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

    def test_template_detection_service_and_both_plc_groups(self):
        with patch.object(rack_rivet, 'detect_image', side_effect=self.detector), patch.object(
                rack_rivet, 'measure_with_fallback', side_effect=[{'xyz_mm': p.tolist(), 'status': 'OK_ESTIMATE'} for p in self.xyz]):
            reference = rack_rivet.build_template(self.cloud, self.config, self.metadata, self.image)
        self.assertNotIn('relative_vectors', reference)
        recipe = SimpleNamespace(roi_config={'cloud_center_config': self.config,
            'cloud_center_reference': reference}, max_offset_x=10, max_offset_y=10, max_offset_z=10, layer_count=3)
        moved = self.xyz.copy(); moved[0] += [1,2,3]; moved[1] += [-4,5,-6]
        with patch.object(rack_rivet, 'detect_image', side_effect=self.detector), patch.object(
                rack_rivet, 'measure_with_fallback', side_effect=[{'xyz_mm': p.tolist(), 'status': 'OK_ESTIMATE'} for p in moved]), patch(
                'apps.vision.rack_robot_points.workspace_context', return_value=self.context):
            result = evaluate_cloud(recipe, self.cloud, self.metadata, camera_image=self.image)
        self.assertTrue(result['plc_publish_allowed'], result['error_message'])
        from apps.devices.plc_position_debug import dual_group_position
        plc = dual_group_position(result, recipe)
        self.assertEqual([plc['compensation_'+a] for a in ('x','y','z','x2','y2','z2')], [-2,1,3,-5,-4,-6])
        recipe.max_offset_z = 2
        self.assertFalse(dual_group_position(result, recipe)['is_success'])
        with patch.object(rack_rivet, 'detect_image', return_value=([], {})):
            failed = evaluate_cloud(recipe, self.cloud, self.metadata, camera_image=self.image)
        self.assertFalse(failed['plc_publish_allowed'])
        self.assertEqual(failed['robot_groups'], {})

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
        for hits, measurement in [([], None),
                ([dict(u=10.,v=10.,ranking_score=90),dict(u=15.,v=10.,ranking_score=89)], None),
                ([dict(u=10.,v=10.,ranking_score=90)], {'xyz_mm': None, 'status': 'NO_DEPTH'})]:
            with self.subTest(hits=hits), patch.object(rack_rivet, 'detect_image', return_value=(hits, {})), patch.object(
                    rack_rivet, 'measure_with_fallback', return_value=measurement):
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
                rack_rivet, 'detect_image', side_effect=fixture.detector), patch.object(
                rack_rivet, 'measure_with_fallback', side_effect=[{'xyz_mm': p.tolist(), 'status': 'OK_ESTIMATE'}
                    for p in list(fixture.xyz)*2]), patch('apps.vision.rack_robot_points.workspace_context', return_value=fixture.context), patch(
                'apps.vision.rack_cloud_service.archive_history'):
            root = Path(folder)
            np.save(root/'frame.npy', fixture.cloud)
            cv2.imwrite(str(root/'frame_image2d.png'), fixture.image)
            (root/'frame.units.json').write_text(json.dumps({'unit':'mm', 'capture_metadata':fixture.metadata}))
            recipe = RackLocationRecipe.objects.create(recipe_name='rivet-test')
            base = {'recipe_id':recipe.pk, 'pointcloud_token':'frame.npy', 'algorithm':'rivet'}
            def post(name, body):
                return self.client.post(reverse('vision:rack_dual_point_'+name), json.dumps(body), content_type='application/json')
            prepared = post('prepare', base)
            self.assertEqual(prepared.status_code, 200, prepared.content)
            body = {**base, **{key:prepared.json()[key] for key in ('image_token','cloud_token')}, 'config':fixture.config}
            saved = post('cloud_match', {**body,'action':'save_template'})
            self.assertEqual(saved.status_code, 200, saved.content)
            self.assertEqual(post('prepare', base).status_code, 200)
            evaluated = post('cloud_match', body)
            self.assertEqual(evaluated.status_code, 200, evaluated.content)
            self.assertTrue(evaluated.json()['is_success'], evaluated.content)
            record = RackLocationResult.objects.get(pk=evaluated.json()['result_id'])
            self.assertEqual(PlcVisionResultWriter()._revalidate_offsets(record), '')
            history = result_payload(record)
            self.assertIsNone(history['compensation_matrix'])
            self.assertEqual(history['plc_payload']['compensation_z2'], 0)
            # A layer-three recipe cannot silently become a two-layer recipe
            # while retaining detection layer three, via either save entry point.
            recipe.layer_no = 3
            recipe.save(update_fields=['layer_no'])
            two = copy.deepcopy(fixture.config)
            two['rack_layers'] = 2
            two['rois'].pop(1)
            for endpoint, extra in [('save', {}), ('cloud_match', {'action': 'save_template'})]:
                with patch.object(rack_rivet, 'build_template', return_value={'measurement': {}}):
                    rejected = post(endpoint, {**body, 'config': two, **extra})
                self.assertEqual(rejected.status_code, 400, rejected.content)
                recipe.refresh_from_db()
                self.assertEqual(recipe.layer_count, 3)
                self.assertEqual(recipe.layer_no, 3)
                self.assertEqual(recipe.roi_config['cloud_center_config'], fixture.config)


class RivetRecipeContractTests(TestCase):
    def test_layouts_save_summary_and_write_robot_differences(self):
        from unittest.mock import Mock
        from .models import RackLocationRecipe, RackLocationResult
        from .rack_cloud_service import save_result
        from .rack_location import PlcVisionResultWriter
        from apps.devices.adapters.plc import PLCAdapter, MemoryPLCTransport
        from apps.devices.plc_position_debug import dual_group_position
        fixture=RivetTests(); fixture.setUp()
        for layers,unloading in [(3,False),(2,False),(2,True)]:
            with self.subTest(layers=layers,unloading=unloading):
                config=copy.deepcopy(fixture.config); config['rack_layers']=layers
                indexes=[0] if layers == 2 else [0,1]
                if unloading:
                    config['rack_layout']='unloading'
                if layers == 2:
                    config['rois'].pop(1)
                def measures(points):
                    return [dict(xyz_mm=p.tolist(),status='OK_ESTIMATE',valid_count=24,sample_count=30) for p in points]
                with patch.object(rack_rivet,'detect_image',side_effect=fixture.detector), patch.object(rack_rivet,'measure_with_fallback',side_effect=measures(fixture.xyz[indexes])):
                    reference=rack_rivet.build_template(fixture.cloud,config,fixture.metadata,fixture.image)
                recipe=RackLocationRecipe.objects.create(recipe_name=f'{layers}-{unloading}',layer_count=layers,
                    roi_config={'cloud_center_config':config,'cloud_center_reference':reference},max_offset_x=10,max_offset_y=10,max_offset_z=10)
                summary=rack_rivet.recipe_summary(recipe)
                self.assertTrue(summary['ready'],summary)
                self.assertEqual(summary['points'][0]['valid_count'],24)
                moved=fixture.xyz.copy();moved[0]+=[1,2,3];moved[1]+=[-4,5,-6]
                with patch.object(rack_rivet,'detect_image',side_effect=fixture.detector), patch.object(rack_rivet,'measure_with_fallback',side_effect=measures(moved[indexes])), patch('apps.vision.rack_robot_points.workspace_context',return_value=fixture.context):
                    payload=evaluate_cloud(recipe,fixture.cloud,fixture.metadata,camera_image=fixture.image)
                self.assertTrue(payload['is_success'],payload['error_message'])
                record=save_result(recipe,payload,layer_no=1)
                adapter=PLCAdapter(MemoryPLCTransport())
                device=Mock(adapter=adapter)
                response=PlcVisionResultWriter(device_service=device).write(record)
                self.assertTrue(response['success'])
                expected_z=[0.0,3.0,0.0,0.0,0.0] if layers == 2 else [0.0,3.0,-6.0,0.0,0.0]
                self.assertEqual([adapter.read_point(f'layer_delta_z1_{i}') for i in range(5)],expected_z)
                self.assertEqual(record.result_data['robot_groups']['A']['translation_mm'],{'x':-2,'y':1,'z':3})
                if layers == 3:
                    self.assertEqual(record.result_data['robot_groups']['B']['translation_mm'],{'x':-5,'y':-4,'z':-6})
                recipe.roi_config=copy.deepcopy(recipe.roi_config)
                recipe.roi_config['cloud_center_config']['rois'][0]['x']+=1
                self.assertFalse(dual_group_position(payload,recipe)['is_success'])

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

    def test_layer_changes_invalidate_template_without_erasing_coordinates(self):
        import json
        from .models import RackLocationRecipe
        fixture=RivetTests();fixture.setUp()
        with patch.object(rack_rivet,'detect_image',side_effect=fixture.detector),patch.object(rack_rivet,'measure_with_fallback',side_effect=[dict(xyz_mm=p.tolist(),status='OK_ESTIMATE') for p in fixture.xyz]):
            ref=rack_rivet.build_template(fixture.cloud,fixture.config,fixture.metadata,fixture.image)
        recipe=RackLocationRecipe.objects.create(recipe_name='layers',layer_count=3,roi_config={'cloud_center_config':fixture.config,'cloud_center_reference':ref})
        response=self.client.patch('/vision/api/vision/3d/recipes/',json.dumps({'id':recipe.pk,'layer_count':2}),content_type='application/json')
        self.assertEqual(response.status_code,200,response.content)
        recipe.refresh_from_db()
        self.assertFalse(rack_rivet.recipe_summary(recipe)['template_ready'])
        self.assertEqual(recipe.roi_config['cloud_center_reference'],ref)
        detail=self.client.get(f'/vision/api/vision/3d/recipes/?id={recipe.pk}').json()['recipes'][0]
        self.assertEqual(len(detail['rivet_template']['points']),2)


class FourLayerRivetTests(TestCase):
    def setUp(self):
        from .models import RackLocationRecipe
        fixture = RivetTests(); fixture.setUp()
        self.fixture = fixture
        fixture.config['rack_layers'] = 4
        fixture.config['rois'].append(dict(target='P3_rivet', x=40, y=0, width=20, height=20))
        fixture.xyz = np.vstack([fixture.xyz, [20., 90., 1000.]])
        with patch.object(rack_rivet, 'detect_image', side_effect=fixture.detector), patch.object(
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
        with patch.object(rack_rivet, 'detect_image', side_effect=f.detector), patch.object(
                rack_rivet, 'measure_with_fallback', side_effect=self.measures(moved)), patch(
                'apps.vision.rack_robot_points.workspace_context', return_value=f.context):
            return evaluate_cloud(self.recipe, f.cloud, f.metadata, camera_image=f.image, layer_no=4)

    def test_three_crossbar_offsets_publish_first_two_groups_only(self):
        from unittest.mock import Mock
        from .rack_cloud_service import save_result
        from .rack_location import PlcVisionResultWriter
        from apps.devices.plc_position_debug import dual_group_position
        summary = rack_rivet.recipe_summary(self.recipe)
        self.assertTrue(summary['ready'], summary)
        payload = self.evaluate()
        self.assertTrue(payload['is_success'], payload['error_message'])
        self.assertEqual([p['name'] for p in payload['result']['points']], ['P1', 'P2', 'P3'])
        np.testing.assert_allclose(payload['result']['delta_camera_mm'], [[1,2,3], [-4,5,-6], [7,-8,9]])
        np.testing.assert_allclose(payload['robot_result']['offsets'], [[-2,1,3], [-5,-4,-6], [8,7,9]])
        self.assertEqual(set(payload['robot_groups']), {'A', 'B', 'C'})
        self.assertTrue(payload['plc_publish_allowed'])
        self.assertFalse(payload['plc_partial_groups'])
        self.assertEqual(payload['local_only_groups'], [])
        self.assertEqual(payload['plc_written_groups'], ['A', 'B', 'C'])
        self.assertTrue(payload['plc_payload']['compensation_valid'])
        self.assertTrue(payload['robot_groups']['A']['plc_publish_allowed'])
        self.assertTrue(payload['robot_groups']['B']['plc_publish_allowed'])
        self.assertTrue(payload['robot_groups']['C']['plc_publish_allowed'])
        self.assertEqual(payload['plc_payload']['z_compensations'], [0.0, 3.0, -6.0, 9.0, 0.0])
        converted = dual_group_position(payload, self.recipe)
        self.assertTrue(converted['is_success'])
        self.assertEqual(converted['plc_omitted_groups'], [])
        self.assertEqual(converted['z_compensations'], [0.0, 3.0, -6.0, 9.0, 0.0])
        record = save_result(self.recipe, payload, layer_no=4)
        record.refresh_from_db()
        self.assertEqual(record.result_data['robot_groups']['C']['translation_mm'], {'x':8, 'y':7, 'z':9})
        device = Mock()
        device.adapter.send_rack_offsets.return_value = {'success': True}
        response = PlcVisionResultWriter(device_service=device).write(record)
        self.assertTrue(response['success'], response)
        sent = device.adapter.send_rack_offsets.call_args.args[0]
        self.assertEqual((sent['compensation_x'], sent['compensation_y'], sent['compensation_z']), (-2.0, 1.0, 3.0))
        self.assertEqual((sent['compensation_x2'], sent['compensation_y2'], sent['compensation_z2']), (-5.0, -4.0, -6.0))
        self.assertEqual((sent['compensation_x3'], sent['compensation_y3'], sent['compensation_z3']), (8.0, 7.0, 9.0))
        self.assertEqual(sent['z_compensations'], [0.0, 3.0, -6.0, 9.0, 0.0])

    def test_third_crossbar_limit_is_checked(self):
        payload = self.evaluate([[0,0,0], [0,0,0], [0,0,11]])
        self.assertFalse(payload['is_success'])
        self.assertIn('C组', payload['error_message'])
        self.assertFalse(payload['plc_publish_allowed'])

    def test_any_two_rivets_continue_local_calculation_without_reindexing(self):
        f = self.fixture
        for missing in (0, 1, 2):
            with self.subTest(missing=missing):
                samples = self.measures(f.xyz + [1, 2, 3])
                samples[missing] = dict(xyz_mm=None, status='NO_DEPTH')
                with patch.object(rack_rivet, 'detect_image', side_effect=f.detector), patch.object(
                        rack_rivet, 'measure_with_fallback', side_effect=samples), patch(
                        'apps.vision.rack_robot_points.workspace_context', return_value=f.context):
                    payload = evaluate_cloud(self.recipe, f.cloud, f.metadata, camera_image=f.image)
                self.assertTrue(payload['is_success'], payload['error_message'])
                self.assertIsNone(payload['result']['delta_camera_mm'][missing])
                self.assertIsNone(payload['robot_result']['offsets'][missing])
                self.assertNotIn('ABC'[missing], payload['robot_groups'])
                self.assertTrue(payload['plc_publish_allowed'])
                expected_z = [0.0, 3.0, 3.0, 3.0, 0.0]
                expected_z[missing + 1] = 0.0
                self.assertEqual(payload['plc_payload']['z_compensations'], expected_z)
                for i in set(range(3)) - {missing}:
                    np.testing.assert_allclose(payload['robot_result']['offsets'][i], [-2, 1, 3])

    def test_only_one_valid_rivet_is_ng_and_partial_template_is_saved(self):
        f = self.fixture
        samples = self.measures(f.xyz)
        samples[2] = dict(xyz_mm=None, status='NO_DEPTH')
        with patch.object(rack_rivet, 'detect_image', side_effect=f.detector), patch.object(
                rack_rivet, 'measure_with_fallback', side_effect=samples):
            reference = rack_rivet.build_template(f.cloud, f.config, f.metadata, f.image)
            self.assertTrue(reference['measurement']['success'])
            self.assertIsNone(reference['measurement']['points'][2]['xyz'])
        samples[1] = dict(xyz_mm=None, status='NO_DEPTH')
        with patch.object(rack_rivet, 'detect_image', side_effect=f.detector), patch.object(
                rack_rivet, 'measure_with_fallback', side_effect=samples):
            payload = evaluate_cloud(self.recipe, f.cloud, f.metadata, camera_image=f.image)
        self.assertFalse(payload['is_success'])
        self.assertFalse(payload['plc_publish_allowed'])

    def test_partial_template_compares_only_matching_valid_points(self):
        f = self.fixture
        for valid_indexes in ((0, 1), (0,), ()):
            samples = [dict(xyz_mm=p.tolist(), status='OK_ESTIMATE') if i in valid_indexes
                       else dict(xyz_mm=None, status='NO_DEPTH') for i, p in enumerate(f.xyz)]
            with patch.object(rack_rivet, 'detect_image', side_effect=f.detector), patch.object(
                    rack_rivet, 'measure_with_fallback', side_effect=samples):
                if not valid_indexes:
                    with self.assertRaisesRegex(ValueError, '没有有效'):
                        rack_rivet.build_template(f.cloud, f.config, f.metadata, f.image)
                    continue
                reference = rack_rivet.build_template(f.cloud, f.config, f.metadata, f.image)
            self.recipe.roi_config['cloud_center_reference'] = reference
            self.recipe.save(update_fields=['roi_config'])
            self.recipe.refresh_from_db()
            self.assertEqual(rack_rivet.recipe_summary(self.recipe)['ready'], len(valid_indexes) >= 2)
            payload = self.evaluate([[1, 2, 3]] * 3)
            self.assertEqual(payload['is_success'], len(valid_indexes) >= 2)
            self.assertIsNone(payload['result']['delta_camera_mm'][2])
            self.assertIn('P3', payload['local_calculation']['skipped_points'])
            if len(valid_indexes) >= 2:
                self.assertEqual(set(payload['robot_groups']), {'A', 'B'})
                self.assertEqual(payload['robot_result']['offsets'], [[-2., 1., 3.], [-2., 1., 3.], None])
                # Two current points alone are insufficient if only one matches the template.
                current = f.measurement(f.xyz)
                current['points'][0].update(success=False, xyz=None)
                with self.assertRaisesRegex(ValueError, '同编号'):
                    robot_point_difference(current, reference, f.context)

    def test_canvas_loads_partial_template_without_converting_missing_coordinates(self):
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
                measurement = response.json()['reference']['measurement']
                self.assertEqual(measurement['points'], points)
                if count:
                    np.testing.assert_allclose(measurement['center_xyz'], self.fixture.xyz[:count].mean(axis=0))
                else:
                    self.assertIsNone(measurement['center_xyz'])

    def test_local_partial_calculation_persists_data_and_linked_log(self):
        from apps.devices.models import PLCListenerLog
        from .models import RackLocationResult
        f = self.fixture
        for missing in ((2,), (1, 2)):
            with self.subTest(missing=missing):
                samples = self.measures(f.xyz + [1, 2, 3])
                for index in missing:
                    samples[index] = dict(xyz_mm=None, status='NO_DEPTH')
                with patch.object(rack_rivet, 'detect_image', side_effect=f.detector), patch.object(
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
                self.assertEqual(calculation['skipped_points'], [f'P{i+1}' for i in missing])
                self.assertIsNone(calculation['points'][2]['robot_offset_mm'])
                self.assertEqual(calculation['points'][2]['status'], '三维取点未通过：NO_DEPTH')
                if len(missing) == 1:
                    self.assertEqual(calculation['points'][0]['robot_offset_mm'], {'x': -2., 'y': 1., 'z': 3.})
                log = PLCListenerLog.objects.filter(event_code='vision.local_calculation_completed').latest('pk')
                self.assertEqual(log.context['result_id'], record.pk)
                self.assertEqual(log.context['task_id'], record.vision_task_id)
                self.assertEqual(log.context['local_calculation'], calculation)
                self.assertIn('本步骤未写 PLC', log.message)

    def test_missing_third_roi_is_not_complete(self):
        from .rack_cloud_roi import config_status
        config = copy.deepcopy(self.fixture.config)
        config['rois'].pop()
        self.assertFalse(config_status(config)['is_complete'])
        with self.assertRaisesRegex(ValueError, '横杆铆钉'):
            rack_rivet.measure(self.fixture.cloud, self.fixture.image, config, self.fixture.metadata)

    def test_four_layer_recipe_create_and_copy(self):
        import json
        url = '/vision/api/vision/3d/recipes/'
        response = self.client.post(url, json.dumps({'recipe_name':'four-new', 'rack_type':'four',
            'layer_count':4, 'layer_no':4}), content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        response = self.client.post(url, json.dumps({'source_recipe_id':self.recipe.pk,
            'recipe_name':'four-copy', 'rack_type':'four-copy', 'layer_count':4}), content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)


    def test_workbench_response_marks_four_layer_partial_plc_output(self):
        import json
        import tempfile
        from pathlib import Path
        from django.urls import reverse
        import cv2
        f=self.fixture
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory), patch.object(
                rack_rivet,'detect_image',side_effect=f.detector), patch.object(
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
            self.assertFalse(result['detection_only'])
            self.assertFalse(result['plc_partial_groups'])
            self.assertEqual(result['local_only_groups'], [])
            self.assertTrue(result['plc_publish_allowed'])
            self.assertIn('层高 Z 补偿', result['plc_note'])
            self.assertEqual(len(result['robot_result']['offsets']),3)

    def test_legacy_template_with_candidate_xyz_computes_all_three_groups(self):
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
        self.assertTrue(payload['plc_publish_allowed'], payload['plc_block_reason'])
        self.assertEqual(set(payload['robot_groups']), {'A', 'B', 'C'})
        self.assertEqual(payload['local_calculation']['skipped_points'], [])
        np.testing.assert_allclose(payload['robot_result']['offsets'], [[-2, 1, 3], [-5, -4, -6], [8, 7, 9]])
