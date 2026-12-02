"""Four-layer mode compatibility and conservative decision regressions."""
import json
from pathlib import Path
import numpy as np
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, SimpleTestCase
from .algorithms.foam_stream import FoamStreamInspector, NORMAL, FALLEN, UNKNOWN
from .foam_selection import debug_selection
from .foam_video_sessions import profile_path
from .models import RackLocationRecipe


class FourLayerRecipeTests(TestCase):
    url = '/vision/api/vision/3d/recipes/'

    def send(self, data, method='post', url=None):
        return getattr(self.client, method)(url or self.url, data=json.dumps(data), content_type='application/json')

    def test_create_copy_edit_transfer_and_legacy_default(self):
        response = self.send({'recipe_name':'four', 'rack_type':'R4', 'foam_algorithm':'rack_4'})
        self.assertEqual(response.status_code, 200, response.content)
        recipe = RackLocationRecipe.objects.get(recipe_name='four')
        self.assertEqual(debug_selection(recipe.pk)['foam_algorithm'], 'rack_4')
        self.assertEqual(self.send({'source_recipe_id':recipe.pk,'recipe_name':'copy','rack_type':'copy'}).status_code,200)
        self.assertEqual(RackLocationRecipe.objects.get(recipe_name='copy').foam_algorithm,'rack_4')
        payload = self.client.get(f'/vision/api/recipes/transfer/rack3d/{recipe.pk}/export/').json()
        self.assertEqual(payload['recipe']['foam_algorithm'],'rack_4')
        for legacy in (False, True):
            if legacy: payload['recipe'].pop('foam_algorithm')
            response = self.client.post('/vision/api/recipes/transfer/rack3d/import/',{
                'file':SimpleUploadedFile('recipe.json',json.dumps(payload).encode(),'application/json')})
            self.assertEqual(response.status_code,200,response.content)
            self.assertEqual(RackLocationRecipe.objects.get(pk=response.json()['id']).foam_algorithm,
                             'rack_2_3' if legacy else 'rack_4')
        self.assertEqual(self.send({'id':recipe.pk,'foam_algorithm':'rack_2_3'},'patch').status_code,200)
        self.assertEqual(self.send({'foam_algorithm':'rack_4'},'put',self.url+f'{recipe.pk}/').status_code,200)
        recipe.refresh_from_db(); self.assertEqual(recipe.foam_algorithm,'rack_4')
        self.assertContains(self.client.get('/vision/recipes/'), 'name="foam_algorithm"')

    def test_reject_invalid_mode_without_mutation(self):
        recipe=RackLocationRecipe.objects.create(recipe_name='legacy')
        self.assertEqual(recipe.foam_algorithm,'rack_2_3')
        for value in ('4', '', None, True):
            response=self.send({'id':recipe.pk,'foam_algorithm':value},'patch')
            self.assertEqual(response.status_code,400)
        recipe.refresh_from_db(); self.assertEqual(recipe.foam_algorithm,'rack_2_3')

    def test_four_layer_create_and_copy_default_to_rack_4_algorithm(self):
        response = self.send({'recipe_name': 'auto-four', 'rack_type': 'R4', 'layer_count': 4})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(RackLocationRecipe.objects.get(recipe_name='auto-four').foam_algorithm, 'rack_4')
        three = RackLocationRecipe.objects.create(recipe_name='three-src', layer_count=3, foam_algorithm='rack_2_3')
        copied = self.send({'source_recipe_id': three.pk, 'recipe_name': 'copied-four', 'rack_type': 'R4', 'layer_count': 4})
        self.assertEqual(copied.status_code, 200, copied.content)
        self.assertEqual(RackLocationRecipe.objects.get(recipe_name='copied-four').foam_algorithm, 'rack_4')
        explicit = self.send({'recipe_name': 'explicit-four', 'rack_type': 'R4', 'layer_count': 4, 'foam_algorithm': 'rack_2_3'})
        self.assertEqual(explicit.status_code, 200, explicit.content)
        self.assertEqual(RackLocationRecipe.objects.get(recipe_name='explicit-four').foam_algorithm, 'rack_2_3')


class FourLayerAlgorithmTests(SimpleTestCase):
    def test_normal_templates_and_out_of_view(self):
        detector=FoamStreamInspector(profile_path('rack_4'),foam_algorithm='rack_4')
        for ref in detector.references:
            detector.reset()
            for i in range(3): result=detector.process(ref['gray'],timestamp=i*.2,frame_id=i)
            expected=FALLEN if 'MISSING' in ref['side_labels'].values() else NORMAL
            self.assertEqual(result['state'],expected,ref['name'])
            self.assertEqual(result['version'],'foam-four-layer-v3')
        detector.reset()
        for i in range(3):result=detector.process(np.zeros((800,1200),np.uint8),timestamp=i*.2,frame_id=i)
        self.assertEqual(result['state'],UNKNOWN)
        self.assertFalse(result['first_ng'])

    def test_collapse_is_relative_to_half_folded_body(self):
        detector=object.__new__(FoamStreamInspector)
        standard=np.tile(np.linspace(90,110,200,dtype=np.float32),(200,1)); valid=np.ones((200,200),bool)
        self.assertEqual(detector._measure_four_layer(standard,standard,valid)['observation'],NORMAL)
        collapsed=standard.copy();collapsed[:110]=210
        self.assertEqual(detector._measure_four_layer(collapsed,standard,valid)['observation'],FALLEN)
        for value in (0,255):
            self.assertEqual(detector._measure_four_layer(np.full_like(standard,value),standard,valid)['observation'],UNKNOWN)
        valid[:100]=False
        self.assertEqual(detector._measure_four_layer(standard,standard,valid)['observation'],UNKNOWN)

    def test_registered_synthetic_collapse_confirms_and_latches(self):
        detector=FoamStreamInspector(profile_path('rack_4'),foam_algorithm='rack_4')
        reference=next(r for r in detector.references if all(v=='PRESENT' for v in r['side_labels'].values()))
        image=reference['gray'].copy()
        for x1,y1,x2,y2 in reference['rois'].values():
            image[y1:y1+round((y2-y1)*.55),x1:x2]=220
        for i in range(3):result=detector.process(image,timestamp=i*.2,frame_id=i)
        self.assertEqual(result['state'],FALLEN)
        self.assertEqual(set(result['first_ng']),{'left','right'})
        for i in range(3,6):result=detector.process(reference['gray'],timestamp=i*.2,frame_id=i)
        self.assertEqual(result['state'],NORMAL)
        self.assertEqual(set(result['first_ng']),{'left','right'})

    def test_wrong_profile_or_algorithm_rejected(self):
        with self.assertRaises(ValueError):FoamStreamInspector(profile_path(),foam_algorithm='rack_4')
        with self.assertRaises(ValueError):FoamStreamInspector(profile_path(),foam_algorithm='unknown')

    def test_packaging_allowlist_contains_only_taught_assets(self):
        from tools.packaging_resources import FOAM_TEMPLATE_PATHS
        path=profile_path('rack_4'); profile=json.loads(path.read_text('utf-8'))
        expected={'vision/foam_stream_templates/rack4/profile.json'} | {
            'vision/foam_stream_templates/rack4/'+v['image'] for v in profile['views']}
        self.assertEqual({p for p in FOAM_TEMPLATE_PATHS if '/rack4/' in p},expected)
        self.assertTrue(all((Path(settings.BASE_DIR)/'media'/p).is_file() for p in expected))

    def test_window_retains_normal_evidence_but_never_hides_fall(self):
        from .algorithms.foam_stream import FourLayerWindowDecision
        window=FourLayerWindowDecision()
        window.update({'state':NORMAL,'frame_id':2,'sides':{}},'normal-preview')
        window.update({'state':UNKNOWN,'frame_id':3,'sides':{}},'out-of-view')
        result,preview=window.finish()
        self.assertEqual(result['state'],NORMAL)
        self.assertEqual(result['window']['last_frame_state'],UNKNOWN)
        self.assertEqual(preview,'normal-preview')
        window.update({'state':UNKNOWN,'frame_id':4,'sides':{'left':{'observation':FALLEN}}})
        self.assertEqual(window.finish()[0]['state'],UNKNOWN)
        window.update({'state':FALLEN,'frame_id':5,'sides':{}},'ng-preview')
        window.update({'state':NORMAL,'frame_id':6,'sides':{}},'recovered')
        self.assertEqual(window.finish()[0]['state'],FALLEN)
        self.assertEqual(window.finish()[1],'ng-preview')

    def test_window_without_confirmed_evidence_never_passes(self):
        from .algorithms.foam_stream import FourLayerWindowDecision
        window=FourLayerWindowDecision()
        with self.assertRaises(ValueError):window.finish()
        for i in range(5):window.update({'state':UNKNOWN,'frame_id':i,'sides':{}})
        self.assertEqual(window.finish()[0]['state'],UNKNOWN)

    def test_missing_material_is_independent_of_template_similarity(self):
        detector=object.__new__(FoamStreamInspector)
        body=np.tile(np.linspace(45,60,200,dtype=np.float32),(200,1))
        valid=np.ones(body.shape,bool)
        missing=body.copy();missing[95:145]=22
        for gain in (.85,1,1.5):
            result=detector._measure_four_layer(missing*gain,missing*gain,valid)
            self.assertEqual(result['observation'],FALLEN)
            self.assertEqual(result['defect_type'],'MISSING')
        fold=body.copy();fold[95:110]=22
        self.assertEqual(detector._measure_four_layer(fold,fold,valid)['observation'],NORMAL)
        self.assertEqual(detector._measure_four_layer(body,body,valid,reference_present=False)['observation'],UNKNOWN)
        self.assertEqual(detector._measure_four_layer(np.full_like(body,100),body,valid)['observation'],UNKNOWN)

    def test_unlabelled_old_four_layer_profile_rejected(self):
        import tempfile
        data=json.loads(profile_path('rack_4').read_text('utf-8'))
        data.pop('presence_version')
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'profile.json';path.write_text(json.dumps(data),'utf-8')
            with self.assertRaisesRegex(ValueError,'旧正常模板'):
                FoamStreamInspector(path,foam_algorithm='rack_4')

    def test_field_clip06_missing_right_never_passes(self):
        import cv2
        source=Path(settings.BASE_DIR)/'2d_SDK/pic2/四层料架/foam_trigger_20261201_163443_29337674c38348e9a4e152b5b8194c15.avi'
        if not source.exists():self.skipTest('现场视频不随部署包分发')
        detector=FoamStreamInspector(profile_path('rack_4'),foam_algorithm='rack_4')
        timestamps=json.loads(source.with_suffix('.json').read_text('utf-8'))['timestamps']
        capture=cv2.VideoCapture(str(source));results=[]
        try:
            for i in range(4):
                ok,frame=capture.read();self.assertTrue(ok)
                results.append(detector.process(frame,timestamp=timestamps[i],frame_id=i))
        finally:capture.release()
        self.assertTrue(all(r['state']!=NORMAL for r in results))
        self.assertEqual(results[0]['frame_state'],FALLEN)
        self.assertTrue(results[0]['confirmation_pending'])
        self.assertEqual(results[-1]['sides']['left']['state'],NORMAL)
        self.assertEqual(results[-1]['sides']['right']['state'],FALLEN)
        self.assertEqual(results[-1]['sides']['right']['defect_type'],'MISSING')

    def test_missing_history_label_preserves_ng(self):
        from .video_history import _extract_side_summaries
        rows=_extract_side_summaries({'sides':{'right':{'state':FALLEN,'defect_type':'MISSING','reason':'missing'}}})
        self.assertEqual(rows[0]['state'],'缺棉 (NG)')
        self.assertTrue(rows[0]['is_ng'])

    def test_user_normal_clip08_first_frame_ok_without_early_release(self):
        import cv2
        source=Path(settings.BASE_DIR)/'2d_SDK/pic2/四层料架/foam_trigger_20261201_163656_525e49db15ef48949eb8ec6dbc716c3f.avi'
        if not source.exists():self.skipTest('现场视频不随部署包分发')
        detector=FoamStreamInspector(profile_path('rack_4'),foam_algorithm='rack_4')
        capture=cv2.VideoCapture(str(source))
        timestamps=json.loads(source.with_suffix('.json').read_text('utf-8'))['timestamps']
        results=[]
        try:
            for i in range(3):
                ok,frame=capture.read();self.assertTrue(ok)
                results.append(detector.process(frame,timestamp=timestamps[i],frame_id=i))
        finally:capture.release()
        self.assertEqual(results[0]['frame_state'],NORMAL)
        self.assertEqual(results[0]['state'],UNKNOWN)
        self.assertTrue(results[0]['confirmation_pending'])
        self.assertEqual(results[-1]['state'],NORMAL)
        self.assertFalse(results[-1]['confirmation_pending'])
        detector.reset()
        result=detector.process(np.zeros((800,1200),np.uint8),timestamp=0,frame_id=0)
        self.assertEqual(result['frame_state'],UNKNOWN)
        self.assertEqual(result['state'],UNKNOWN)
        self.assertFalse(result['confirmation_pending'])

    def test_single_frame_verdict_requires_both_sides(self):
        from .algorithms.foam_stream import frame_observation
        self.assertEqual(frame_observation({'sides':{'left':{'observation':NORMAL}}}),UNKNOWN)
        self.assertEqual(frame_observation({'sides':{'left':{'observation':NORMAL},'right':{'observation':FALLEN}}}),FALLEN)

    def test_user_corrected_normal_and_empty_background(self):
        import cv2
        directory=Path(settings.BASE_DIR)/'2d_SDK/pic2/四层料架'
        cases=[('foam_trigger_20261201_164117_2457b1f9116c4371a1392a694003ea30.avi',0,NORMAL),
               ('foam_trigger_20261201_164117_2457b1f9116c4371a1392a694003ea30.avi',12,NORMAL),
               ('foam_trigger_20261201_162900_fcae27f887084705a0e4f9ce42630a01.avi',0,NORMAL),
               ('foam_trigger_20261201_163227_e8ffdd65c21240209ba7b7b88c416334.avi',0,NORMAL),
               ('foam_trigger_20261201_163227_e8ffdd65c21240209ba7b7b88c416334.avi',13,UNKNOWN)]
        for filename,index,expected in cases:
            source=directory/filename
            if not source.exists():self.skipTest('现场视频不随部署包分发')
            capture=cv2.VideoCapture(str(source))
            try:
                capture.set(cv2.CAP_PROP_POS_FRAMES,index)
                ok,image=capture.read();self.assertTrue(ok)
            finally:capture.release()
            detector=FoamStreamInspector(profile_path('rack_4'),foam_algorithm='rack_4')
            result=detector.process(image,timestamp=0,frame_id=0)
            self.assertEqual(result['frame_state'],expected)
            if expected==UNKNOWN:
                self.assertEqual(result['registration']['status'],'INVALID')
                self.assertFalse(result['first_ng'])

    def test_top_shelf_intrusion_is_occlusion_not_missing_or_collapse(self):
        detector=object.__new__(FoamStreamInspector)
        standard=np.tile(np.linspace(55,65,200,dtype=np.float32),(200,1)); valid=np.ones((200,200),bool)
        # Bright upper shelf intruding into top 40% over uniform gray foam (slightly brighter at very bottom)
        shelf_step=standard.copy(); shelf_step[:80]=120; shelf_step[170:]=68
        presence=detector._four_layer_presence(shelf_step,valid)
        self.assertEqual(presence['status'],'PRESENT')
        # Upper-half change synchronized with upper-border occlusion remains UNKNOWN, never FALLEN or NORMAL
        occluded=standard.copy(); occluded[:110]=190
        result=detector._measure_four_layer(occluded,standard,valid,upper_border_changed=0.55)
        self.assertEqual(result['observation'],UNKNOWN)
        self.assertIsNone(result['defect_type'])
        # Without upper-border change, true upper-body loss still triggers COLLAPSED
        collapsed=detector._measure_four_layer(occluded,standard,valid,upper_border_changed=0.05)
        self.assertEqual(collapsed['observation'],FALLEN)
        self.assertEqual(collapsed['defect_type'],'COLLAPSED')

    def test_user_confirmed_clips_09_10_normal_without_exit_false_ng(self):
        import cv2
        from .algorithms.foam_stream import FourLayerWindowDecision
        directory=Path(settings.BASE_DIR)/'2d_SDK/pic2/四层料架'
        for filename in (
            'foam_trigger_20261201_163901_6bc8c740901c4976abd153484c0da0b1.avi',
            'foam_trigger_20261201_164009_21b35a2b35ac4f9086fb788780a38c47.avi',
        ):
            source=directory/filename
            if not source.exists():self.skipTest('现场视频不随部署包分发')
            detector=FoamStreamInspector(profile_path('rack_4'),foam_color='gray',foam_algorithm='rack_4')
            window=FourLayerWindowDecision()
            timestamps=json.loads(source.with_suffix('.json').read_text('utf-8'))['timestamps']
            capture=cv2.VideoCapture(str(source))
            try:
                for idx,ts in enumerate(timestamps):
                    ok,frame=capture.read();self.assertTrue(ok)
                    res=detector.process(frame,timestamp=ts,frame_id=idx)
                    self.assertNotEqual(res['frame_state'],FALLEN,f'{filename} frame {idx}')
                    window.update(res)
            finally:capture.release()
            verdict,_=window.finish()
            self.assertEqual(verdict['state'],NORMAL,filename)
