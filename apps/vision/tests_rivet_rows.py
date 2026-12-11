import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import cv2
import numpy as np
from django.test import TestCase, RequestFactory
from django.core import signing
from .models import RackLocationRecipe, PlcVisionDefaults
from .rack_rivet_rows import detect_rows, recipe_config, MODE, annotate
from . import rack_rivet, rack_dual_point_views as views


def frame():
    image = np.full((1080,1440), 25, np.uint8)
    for y in (300,500):
        for x in (300,800,1300):
            cv2.circle(image,(x,y),15,180,-1)
            cv2.circle(image,(x,y),6,35,-1)
    # Distractor bright patches off the rivet lines.
    cv2.rectangle(image,(620,360),(645,375),255,-1)
    return image


def fixture_halcon_matches(image, options=None):
    """Test-only known-target extraction; not a substitute for HALCON replay."""
    mask = (image == 180).astype(np.uint8)
    count, labels, stats, centers = cv2.connectedComponentsWithStats(mask)
    return [dict(u=float(x), v=float(y), radius_px=20.02, score=.95,
                 ranking_score=.95, center_method='halcon_30mm_aniso_v1')
            for index, (x, y) in enumerate(centers[1:], 1) if stats[index, 4] > 100]


class AutomaticRowsTests(TestCase):
    def setUp(self):
        # These tests exercise numbering, views and 3D wiring with HALCON outputs.
        detector = patch('apps.vision.rack_rivet_rows.detect_halcon', side_effect=fixture_halcon_matches)
        detector.start()
        self.addCleanup(detector.stop)
        self.one=RackLocationRecipe.objects.create(recipe_name='arbitrary second-looking name',layer_count=4,capture_pose_slot=2)
        self.two=RackLocationRecipe.objects.create(recipe_name='arbitrary first-looking name',layer_count=4,capture_pose_slot=1)
        PlcVisionDefaults.objects.create(pk=1,rack_recipe=self.one,rack_recipe_2=self.two)
        self.image=frame()
        yy,xx=np.indices(self.image.shape)
        self.cloud=np.dstack((xx,yy,np.full_like(xx,1400))).astype(float)
        self.metadata={'source':'rvc_camera','camera':{'pointcloud_unit':'mm'}}

    def config(self, recipe):
        return recipe_config(recipe,image_size=[1440,1080])

    def test_binding_and_explicit_trigger_override_names_and_pose(self):
        self.assertEqual(self.config(self.one)['selected_row'],'bottom')
        self.assertEqual(self.config(self.two)['selected_row'],'top')
        self.assertEqual(recipe_config(self.one,rack_slot=2)['selected_row'],'top')
        for value in (0,3,True,'bad'):
            with self.assertRaises(ValueError):recipe_config(self.one,rack_slot=value)

    def test_unbound_ignores_legacy_pose_and_shared_recipe_uses_active_slot(self):
        other=RackLocationRecipe.objects.create(recipe_name='unbound',capture_pose_slot=2)
        self.assertEqual(self.config(other)['selected_row'],'bottom')
        PlcVisionDefaults.objects.filter(pk=1).update(rack_recipe_2=self.one)
        self.assertEqual(self.config(self.one)['selected_row'],'bottom')
        self.assertEqual(recipe_config(self.one,rack_slot=1)['selected_row'],'bottom')

    def test_halcon_centers_reach_unchanged_3d_sampler(self):
        for recipe,y in ((self.one,500),(self.two,300)):
            with patch.object(rack_rivet,'measure_with_fallback',return_value={'xyz_mm':[1,2,1400],'status':'DIRECT_LOOKUP'}) as sampler:
                result=rack_rivet.measure(self.cloud,self.image,self.config(recipe),self.metadata)
            self.assertTrue(result['success'],result)
            self.assertEqual([p['name'] for p in result['points']],['P1','P2','P3'])
            self.assertEqual(sampler.call_count,3)
            for point,x in zip(result['pixels'],(300,800,1300)):
                self.assertLess(np.linalg.norm(np.array(point)-[x,y]),3)
            self.assertEqual(len(result['two_d_detection']['rows']['top']),3)
            self.assertEqual(len(result['two_d_detection']['rows']['bottom']),3)
            annotated=annotate(self.image,result['two_d_detection'])
            self.assertEqual(annotated.shape,(1080,1440,3))

    def test_trigger_selects_bottom_left_and_top_right_for_all_layer_counts(self):
        for layers in (2, 3, 4):
            xs = {2: (700,), 3: (300, 1100), 4: (300, 800, 1300)}[layers]
            image = np.full_like(self.image, 25)
            for y in (300, 500):
                for x in xs:
                    cv2.circle(image, (x, y), 15, 180, -1)
                    cv2.circle(image, (x, y), 6, 35, -1)
            for slot in (1, 2):
                with self.subTest(layers=layers, slot=slot):
                    config = recipe_config(self.one, {'rack_layers': layers, 'selected_row': 'top' if slot == 1 else 'bottom'}, rack_slot=slot, image_size=[1440, 1080])
                    self.assertEqual(config['rack_slot'], slot)
                    self.assertEqual(config['selected_row'], 'bottom' if slot == 1 else 'top')
                    with patch.object(rack_rivet, 'measure_with_fallback', return_value={
                            'xyz_mm': [1, 2, 1400], 'status': 'DIRECT_LOOKUP'}):
                        result = rack_rivet.measure(self.cloud, image, config, self.metadata)
                    self.assertTrue(result['success'], result)
                    for point, x in zip(result['pixels'], xs):
                        self.assertLess(np.linalg.norm(np.array(point)-[x, 500 if slot == 1 else 300]), 3)
                    for row in ('top', 'bottom'):
                        self.assertEqual(len(result['two_d_detection']['rows'][row]), layers - 1)

    def test_missing_row_never_invents_center(self):
        missing = self.image.copy(); missing[275:325,775:825]=25
        for image in (np.zeros_like(self.image), missing):
            with patch.object(rack_rivet,'measure_with_fallback') as sampler:
                result=rack_rivet.measure(self.cloud,image,self.config(self.one),self.metadata)
            self.assertFalse(result['success'])
            self.assertEqual(result['pixels'],[None,None,None])
            sampler.assert_not_called()

    def test_geometry_accepts_tilt_but_rejects_noncollinear_rows(self):
        scenarios = [
            [(50,100),(500,180),(1050,260),(130,450),(580,530),(1130,610)],
            [(300,300),(800,350),(1300,300),(300,500),(800,500),(1300,500)],
            [(300,800),(800,800),(1300,800),(300,900),(800,900),(1300,900)],
        ]
        for centers in scenarios:
            with self.subTest(centers=centers):
                image = np.full_like(self.image,25)
                for x,y in centers:
                    cv2.circle(image,(x,y),15,180,-1)
                    cv2.circle(image,(x,y),6,35,-1)
                result = detect_rows(image)
                if centers[1] == (800,350):
                    self.assertFalse(result['success'],result)
                    self.assertEqual(result['rows'], {})
                    continue
                self.assertTrue(result['success'],result)
                actual = result['rows']['top']+result['rows']['bottom']
                self.assertEqual(len({(p['u'],p['v']) for p in actual}),6)
                for point, expected in zip(actual,centers):
                    self.assertLess(np.linalg.norm(np.array([point['u'],point['v']])-expected),3)

    def test_layer_counts_reach_sampler_and_annotation(self):
        for layers in (2, 3, 4):
            xs = {2: (700,), 3: (300, 1100), 4: (300, 800, 1300)}[layers]
            image = np.full_like(self.image, 25)
            for y in (300, 500):
                for x in xs:
                    cv2.circle(image, (x, y), 15, 180, -1)
                    cv2.circle(image, (x, y), 6, 35, -1)
            for row, y in (('top', 300), ('bottom', 500)):
                with self.subTest(layers=layers, row=row):
                    config = dict(self.config(self.one), rack_layers=layers, selected_row=row)
                    with patch.object(rack_rivet, 'measure_with_fallback', return_value={
                            'xyz_mm': [1, 2, 1400], 'status': 'DIRECT_LOOKUP'}) as sampler:
                        result = rack_rivet.measure(self.cloud, image, config, self.metadata)
                    self.assertTrue(result['success'], result)
                    self.assertEqual(sampler.call_count, layers-1)
                    self.assertEqual([p['name'] for p in result['points']],
                                     [f'P{i}' for i in range(1, layers)])
                    for point, x in zip(result['pixels'], xs):
                        self.assertLess(np.linalg.norm(np.array(point)-[x, y]), 3)
                    detection = result['two_d_detection']
                    for name in ('top', 'bottom'):
                        self.assertEqual(len(detection['rows'][name]), layers-1)
                    marked = annotate(image, detection)
                    for yy in (300, 500):
                        for x in xs:
                            patch_pixels = marked[yy-25:yy+25, x-25:x+25]
                            self.assertTrue(np.any(patch_pixels[:,:,0] != patch_pixels[:,:,1]))
            missing = image.copy()
            missing[275:325, xs[0]-25:xs[0]+25] = 25
            rejected = detect_rows(missing, rack_layers=layers)
            self.assertFalse(rejected['success'])
            self.assertIn(f'各 {layers-1} 个', rejected['error'])

    def test_legacy_template_preserved_but_requires_reteaching_and_row_change_rejected(self):
        config=self.config(self.one)
        old={'version':rack_rivet.VERSION,'algorithm':'rivet','config':{'algorithm':'rivet','rack_layers':4,'rois':[{'x':1}]}}
        before=copy.deepcopy(old)
        self.assertTrue(rack_rivet.template_compatible(old,config))
        self.assertEqual(old,before)
        old['config']=copy.deepcopy(config)
        self.assertEqual(rack_rivet.template_compatible(old,config),'')
        self.assertTrue(rack_rivet.template_compatible(old,self.config(self.two)))
        self.assertTrue(rack_rivet.template_compatible(old, dict(config, selected_row='top')))

    def test_missing_calibration_is_ng_and_retired_template_save_is_rejected(self):
        from django.utils import timezone
        with TemporaryDirectory() as directory:
            path=Path(directory)/'cloud.npy';path.write_bytes(b'frame')
            image_path=Path(directory)/'image.png';image_path.write_bytes(b'frame')
            stat=path.stat()
            token=signing.dumps({'path':str(path),'mtime':stat.st_mtime_ns,'size':stat.st_size},salt=views.SALT+'-depth')
            data={'recipe_id':self.one.pk,'image_token':'test-image','cloud_token':token,
                  'config':self.config(self.one),'use_saved_config':True}
            factory=RequestFactory()
            with patch.object(views,'_signed_image',return_value=image_path), patch.object(views,'_original_image',return_value=image_path), patch.object(views,'_cloud_path',return_value=path), patch.object(views,'_frame_package',return_value={'cloud':self.cloud,'metadata':self.metadata}), patch.object(views,'_read_image',return_value=self.image), patch.object(rack_rivet,'measure_with_fallback',return_value={'xyz_mm':[1,2,1400],'status':'DIRECT_LOOKUP'}), patch('apps.vision.rack_robot_points.workspace_context',side_effect=ValueError('no calibration')), patch('apps.vision.rack_robot_points.evaluate_robot_points',return_value=None):
                response=views.cloud_match(factory.post('/',json.dumps(data),content_type='application/json'))
                payload=json.loads(response.content)
                self.assertFalse(payload['is_success'], payload)
                self.assertEqual(payload['error_code'], 'ROBOT_CALIBRATION')
                self.assertFalse(payload['plc_publish_allowed'])
                self.assertEqual(payload['result']['selected_row'],'bottom')
                data.update(action='save_template')
                saved=views.cloud_match(factory.post('/',json.dumps(data),content_type='application/json'))
                self.assertEqual(saved.status_code,400,saved.content)
        self.one.refresh_from_db()
        self.assertNotIn('cloud_center_reference', self.one.roi_config)

    def test_manual_evaluation_forwards_explicit_slot_and_preserves_recipe(self):
        with TemporaryDirectory() as directory:
            path=Path(directory)/'cloud.npy'; path.write_bytes(b'frame')
            image_path=Path(directory)/'image.png'; image_path.write_bytes(b'frame')
            stat=path.stat()
            token=signing.dumps({'path':str(path),'mtime':stat.st_mtime_ns,'size':stat.st_size},salt=views.SALT+'-depth')
            before=copy.deepcopy(self.one.roi_config)
            data={'recipe_id':self.one.pk,'image_token':'test-image','cloud_token':token,
                  'config':self.config(self.one),'use_saved_config':True,'rack_slot':2}
            factory=RequestFactory()
            with patch.object(views,'_signed_image',return_value=image_path), patch.object(views,'_original_image',return_value=image_path), patch.object(views,'_cloud_path',return_value=path), patch.object(views,'_frame_package',return_value={'cloud':self.cloud,'metadata':self.metadata}), patch.object(views,'_read_image',return_value=self.image), patch('apps.vision.rack_cloud_service.evaluate_cloud',return_value={'recipe_config':{'rack_slot':2}}) as evaluate:
                response=views.cloud_match(factory.post('/',json.dumps(data),content_type='application/json'))
                self.assertEqual(response.status_code,200,response.content)
                self.assertEqual(evaluate.call_args.kwargs['rack_slot'],2)
                self.assertEqual(evaluate.call_args.args[0].pk,self.one.pk)
                self.assertEqual(evaluate.call_args.args[0].layer_count,4)
            self.one.refresh_from_db()
            self.assertEqual(self.one.roi_config,before)

    def test_debug_trigger_two_forwards_slot_without_plc_writes(self):
        from apps.devices.plc_position_debug import step
        from apps.devices.adapters.plc import PLCAdapter, MemoryPLCTransport
        from unittest.mock import Mock
        plc=PLCAdapter(MemoryPLCTransport())
        plc.write_point('position_trigger_2', True)
        state={'phase':'WAIT_TRIGGER','recipe_id':self.two.pk,'layer_no':1,'rack_slot':2}
        def captured(*args, on_captured, rack_slot):
            self.assertEqual(rack_slot,2)
            on_captured()
            return {'is_success':True,'trajectory_rack_type':'4LayerRack','compensation_x':1,'compensation_y':2,'compensation_z':3}
        step(state,plc,captured)
        self.assertTrue(state['ok'])
        self.assertEqual(plc.read_point('layer_delta_z2_1'),0)
        self.assertEqual(plc.read_point('layer_delta_z1_1'),0)

    def test_four_layer_image_uses_leftmost_prefix_for_smaller_recipes(self):
        for layers in (2, 3, 4):
            for slot, y in ((1, 500), (2, 300)):
                config = recipe_config(self.one, {'rack_layers': layers}, rack_slot=slot, image_size=[1440,1080])
                with patch.object(rack_rivet, 'measure_with_fallback', return_value={
                        'xyz_mm':[1,2,1400], 'status':'DIRECT_LOOKUP'}) as sampler:
                    result = rack_rivet.measure(self.cloud, self.image, config, self.metadata)
                self.assertTrue(result['success'], result)
                self.assertEqual(sampler.call_count, layers-1)
                self.assertEqual([p['name'] for p in result['points']], [f'P{i}' for i in range(1,layers)])
                for pixel, x in zip(result['pixels'], (300,800,1300)[:layers-1]):
                    np.testing.assert_allclose(pixel, [x,y], atol=1)
                self.assertEqual(len(result['two_d_detection']['matches']), 6)
