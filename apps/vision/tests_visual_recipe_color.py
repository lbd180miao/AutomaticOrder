import json
import time
import tempfile
from unittest.mock import Mock, patch

import numpy as np
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, SimpleTestCase, override_settings

from .algorithms.foam_stream import FoamStreamInspector, NORMAL, FALLEN, UNKNOWN
from .foam_selection import current_selection
from .test_recipe_factory import automatic_recipe
from .models import RackLocationRecipe, PlcVisionDefaults


class VisualRecipeTests(TestCase):
    url = '/vision/api/vision/3d/recipes/'

    def test_manual_choice_is_separate_and_resume_uses_latest_default(self):
        from .foam_live import LiveFoamRuntime
        from .foam_selection import debug_selection
        gray = RackLocationRecipe.objects.create(recipe_name='auto-gray')
        white = RackLocationRecipe.objects.create(recipe_name='debug-white', foam_color='white')
        PlcVisionDefaults.objects.create(pk=1, rack_recipe=gray)
        live = LiveFoamRuntime()
        with tempfile.TemporaryDirectory() as directory, override_settings(DATA_DIR=directory), \
             patch.object(live, 'start'), patch.object(live, '_audit'):
            with self.assertRaisesRegex(ValueError, '先进入'):
                live.select_debug_recipe(white.pk)
            live.set_manual(True, recipe_id=white.pk)
            self.assertEqual(live.active_selection()['recipe_id'], white.pk)
            self.assertEqual(current_selection()['recipe_id'], gray.pk)
            live.select_debug_recipe(gray.pk)
            self.assertEqual(live.active_selection()['recipe_id'], gray.pk)
            live.select_debug_recipe(white.pk)
            with self.assertRaisesRegex(ValueError, '不存在'):
                live.select_debug_recipe(999999)
            self.assertEqual(live.active_selection()['recipe_id'], white.pk)
            live.set_manual(False)
            self.assertEqual(live.active_selection()['recipe_id'], gray.pk)
            PlcVisionDefaults.objects.filter(pk=1).update(rack_recipe=white)
            self.assertEqual(live.active_selection()['recipe_id'], white.pk)
        white.enabled = False
        white.save()
        with self.assertRaisesRegex(ValueError, '禁用'):
            debug_selection(white.pk)

    def test_video_recipe_is_pinned_and_can_switch_without_editing_default(self):
        from .foam_video_sessions import VideoSession
        gray = RackLocationRecipe.objects.create(recipe_name='video-gray')
        white = RackLocationRecipe.objects.create(recipe_name='video-white', foam_color='white')
        PlcVisionDefaults.objects.create(pk=1, rack_recipe=gray)
        capture = Mock()
        capture.get.side_effect = lambda key: {5: 10, 7: 30, 3: 64, 4: 48}[key]
        capture.isOpened.return_value = True
        capture.read.return_value = (True, np.full((48, 64, 3), 100, np.uint8))
        detector = Mock()
        detector.process.side_effect = lambda *a, **kw: {'state': UNKNOWN}
        with patch('apps.vision.foam_video_sessions.cv2.VideoCapture', return_value=capture), \
             patch('apps.vision.foam_video_sessions.FoamStreamInspector', return_value=detector) as factory, \
             patch('apps.vision.foam_video_sessions.encode_preview', return_value='image'):
            video = VideoSession('test.avi', recipe_id=white.pk)
            try:
                self.assertEqual(video.next()['result']['recipe_id'], white.pk)
                self.assertEqual(current_selection()['recipe_id'], gray.pk)
                self.assertEqual(video.next(recipe_id=gray.pk)['result']['foam_color'], 'gray')
                self.assertEqual(factory.call_args.kwargs['foam_color'], 'gray')
                self.assertEqual(video.next()['result']['recipe_id'], gray.pk)
                with self.assertRaises(ValueError):
                    video.next(recipe_id=999999)
                self.assertEqual(video.recipe_id, gray.pk)
            finally:
                video.close()

    def test_workbench_lists_enabled_recipes_and_passes_debug_selection(self):
        gray = RackLocationRecipe.objects.create(recipe_name='available')
        RackLocationRecipe.objects.create(recipe_name='disabled', enabled=False)
        data = self.client.get('/vision/api/foam/stream/config/').json()
        self.assertEqual([r['id'] for r in data['recipes']], [gray.pk])
        self.assertContains(self.client.get('/vision/foam-inspector/'), 'id="fs-recipe"')
        with patch('apps.vision.foam_live.runtime') as live:
            live.status.return_value = {}
            live.manual_status.return_value = True
            for action in ('enter_manual', 'select_recipe'):
                response = self.client.post('/vision/api/foam/stream/live/control/',
                    data=json.dumps({'action': action, 'recipe_id': gray.pk}), content_type='application/json')
                self.assertEqual(response.status_code, 200)
            live.set_manual.assert_called_once_with(True, recipe_id=gray.pk)
            live.select_debug_recipe.assert_called_once_with(gray.pk)

    def send(self, data, method='post'):
        return getattr(self.client, method)(self.url, data=json.dumps(data), content_type='application/json')

    def test_color_create_copy_update_export_and_old_import(self):
        response = self.send({'recipe_name': 'white', 'rack_type': 'R1', 'foam_color': 'white'})
        self.assertEqual(response.status_code, 200, response.content)
        recipe = RackLocationRecipe.objects.get(recipe_name='white')
        self.assertEqual(recipe.foam_color, 'white')
        response = self.send({'source_recipe_id': recipe.pk, 'recipe_name': 'copy', 'rack_type': 'R2'})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(RackLocationRecipe.objects.get(recipe_name='copy').foam_color, 'white')
        self.assertEqual(self.send({'id': recipe.pk, 'foam_color': 'gray'}, 'patch').status_code, 200)
        recipe.refresh_from_db()
        self.assertEqual(recipe.foam_color, 'gray')
        self.assertEqual(self.send({'id': recipe.pk, 'foam_color': 'blue'}, 'patch').status_code, 400)
        exported = self.client.get(f'/vision/api/recipes/transfer/rack3d/{recipe.pk}/export/').json()
        self.assertEqual(exported['recipe']['foam_color'], 'gray')
        exported['recipe']['foam_color'] = 'white'
        def upload(payload):
            return self.client.post('/vision/api/recipes/transfer/rack3d/import/', {
                'file': SimpleUploadedFile('recipe.json', json.dumps(payload).encode(), 'application/json')})
        imported = upload(exported)
        self.assertEqual(imported.status_code, 200, imported.content)
        self.assertEqual(RackLocationRecipe.objects.get(pk=imported.json()['id']).foam_color, 'white')
        del exported['recipe']['foam_color']
        old = upload(exported)
        self.assertEqual(old.status_code, 200, old.content)
        self.assertEqual(RackLocationRecipe.objects.get(pk=old.json()['id']).foam_color, 'gray')

    def test_default_selection_and_disabled_recipe(self):
        with self.assertRaisesRegex(ValueError, '尚未匹配有效配方'):
            current_selection()
        recipe = automatic_recipe(recipe_name='selected', foam_color='white')
        self.client.post('/vision/api/recipes/plc-defaults/', data=json.dumps({
            'kind': 'rack', 'recipe_id': recipe.pk}), content_type='application/json')
        self.assertEqual(current_selection()['foam_color'], 'white')
        config = self.client.get('/vision/api/foam/stream/config/').json()
        self.assertEqual(config['recipe_id'], recipe.pk)
        self.assertEqual(config['foam_color'], 'white')
        recipe.enabled = False
        recipe.save()
        with self.assertRaisesRegex(ValueError, '禁用'):
            current_selection()

    def test_detail_put_validates_color_and_preserves_3d(self):
        recipe = RackLocationRecipe.objects.create(recipe_name='detail', standard_x=12)
        url = f'{self.url}{recipe.pk}/'
        for color, expected in [('white', 200), ('invalid', 400)]:
            response = self.client.put(url, data=json.dumps({'foam_color': color}), content_type='application/json')
            self.assertEqual(response.status_code, expected, response.content)
        recipe.refresh_from_db()
        self.assertEqual(recipe.foam_color, 'white')
        self.assertEqual(recipe.standard_x, 12)
        self.assertEqual(self.client.get(url).json()['data']['recipe']['foam_color'], 'white')

    def test_duration_default_create_copy_update_put_export_and_old_import(self):
        from .foam_selection import debug_selection
        # Creating without foam_duration_seconds defaults to 5s.
        response = self.send({'recipe_name': 'dur-default', 'rack_type': 'D1'})
        self.assertEqual(response.status_code, 200, response.content)
        default_recipe = RackLocationRecipe.objects.get(recipe_name='dur-default')
        self.assertEqual(default_recipe.foam_duration_seconds, 5)
        self.assertEqual(response.json()['data']['recipe']['foam_duration_seconds'], 5)

        # Create with explicit 7s, copy inherits 7s, copy can override to 1s and 10s.
        response = self.send({'recipe_name': 'dur-7', 'rack_type': 'D2', 'foam_duration_seconds': 7})
        self.assertEqual(response.status_code, 200, response.content)
        recipe = RackLocationRecipe.objects.get(recipe_name='dur-7')
        self.assertEqual(recipe.foam_duration_seconds, 7)

        copy_inherit = self.send({'source_recipe_id': recipe.pk, 'recipe_name': 'dur-copy-7', 'rack_type': 'D3'})
        self.assertEqual(copy_inherit.status_code, 200, copy_inherit.content)
        self.assertEqual(RackLocationRecipe.objects.get(recipe_name='dur-copy-7').foam_duration_seconds, 7)

        copy_override = self.send({
            'source_recipe_id': recipe.pk, 'recipe_name': 'dur-copy-10',
            'rack_type': 'D4', 'foam_duration_seconds': 10,
        })
        self.assertEqual(copy_override.status_code, 200, copy_override.content)
        self.assertEqual(RackLocationRecipe.objects.get(recipe_name='dur-copy-10').foam_duration_seconds, 10)

        # PATCH accepts any integer 1..10 (int or numeric string) and rejects invalid values.
        for valid, expected in [(1, 1), ('2', 2), (3, 3), ('4', 4), (6, 6), ('7', 7), (8, 8), ('9', 9), (10, 10), ('5', 5)]:
            res = self.send({'id': recipe.pk, 'foam_duration_seconds': valid}, 'patch')
            self.assertEqual(res.status_code, 200, res.content)
            recipe.refresh_from_db()
            self.assertEqual(recipe.foam_duration_seconds, expected)
        for bad in (0, 11, 15, 20, -5, True, 5.5, '05', '15', 'bad', None, ''):
            res = self.send({'id': recipe.pk, 'foam_duration_seconds': bad}, 'patch')
            self.assertEqual(res.status_code, 400, f'expected 400 for {bad!r}')
        recipe.refresh_from_db()
        self.assertEqual(recipe.foam_duration_seconds, 5)

        # PUT detail validates duration and preserves 3D fields.
        recipe.standard_x = 18
        recipe.save()
        detail_url = f'{self.url}{recipe.pk}/'
        self.assertEqual(
            self.client.put(detail_url, data=json.dumps({'foam_duration_seconds': 8}),
                            content_type='application/json').status_code, 200)
        for bad in (0, 11, 15):
            self.assertEqual(
                self.client.put(detail_url, data=json.dumps({'foam_duration_seconds': bad}),
                                content_type='application/json').status_code, 400)
        recipe.refresh_from_db()
        self.assertEqual(recipe.foam_duration_seconds, 8)
        self.assertEqual(recipe.standard_x, 18)
        self.assertEqual(self.client.get(detail_url).json()['data']['recipe']['foam_duration_seconds'], 8)

        # Summary list, selection helpers, stream config, and recipe management page expose duration.
        summary = self.client.get(f'{self.url}?summary=1').json()['recipes']
        self.assertEqual(next(r for r in summary if r['id'] == recipe.pk)['foam_duration_seconds'], 8)
        PlcVisionDefaults.objects.update_or_create(pk=1, defaults={'rack_recipe': recipe})
        self.assertEqual(current_selection()['foam_duration_seconds'], 8)
        self.assertEqual(debug_selection(default_recipe.pk)['foam_duration_seconds'], 5)
        stream_cfg = self.client.get('/vision/api/foam/stream/config/').json()
        self.assertEqual(stream_cfg['foam_duration_seconds'], 8)
        self.assertEqual(
            next(r for r in stream_cfg['recipes'] if r['id'] == recipe.pk)['foam_duration_seconds'], 8)
        page = self.client.get('/vision/recipes/')
        self.assertContains(page, 'name="foam_duration_seconds"')
        for second in range(1, 11):
            if second == 5:
                self.assertContains(page, '<option value="5" selected>5 秒</option>')
            else:
                self.assertContains(page, f'<option value="{second}">{second} 秒</option>')
        self.assertNotContains(page, '<option value="15">')

        # JSON export/import round-trip, invalid value rejection, and backward-compatible old JSON import.
        exported = self.client.get(f'/vision/api/recipes/transfer/rack3d/{recipe.pk}/export/').json()
        self.assertEqual(exported['recipe']['foam_duration_seconds'], 8)

        def upload(payload):
            return self.client.post('/vision/api/recipes/transfer/rack3d/import/', {
                'file': SimpleUploadedFile('recipe.json', json.dumps(payload).encode(), 'application/json')})

        exported['recipe']['foam_duration_seconds'] = 3
        imported = upload(exported)
        self.assertEqual(imported.status_code, 200, imported.content)
        self.assertEqual(RackLocationRecipe.objects.get(pk=imported.json()['id']).foam_duration_seconds, 3)

        for bad in (0, 11, 15, '7', True):
            bad_payload = json.loads(json.dumps(exported))
            bad_payload['recipe']['foam_duration_seconds'] = bad
            self.assertEqual(upload(bad_payload).status_code, 400, f'expected 400 on import for {bad!r}')

        del exported['recipe']['foam_duration_seconds']
        old_import = upload(exported)
        self.assertEqual(old_import.status_code, 200, old_import.content)
        self.assertEqual(RackLocationRecipe.objects.get(pk=old_import.json()['id']).foam_duration_seconds, 5)

    def test_legacy_duration_migration_clamps_out_of_range_values(self):
        from importlib import import_module
        from django.apps import apps as django_apps

        migration = import_module('apps.vision.migrations.0039_alter_racklocationrecipe_foam_duration_seconds')
        high = RackLocationRecipe.objects.create(recipe_name='legacy-15', foam_duration_seconds=15)
        low = RackLocationRecipe.objects.create(recipe_name='legacy-0', foam_duration_seconds=0)
        kept = RackLocationRecipe.objects.create(recipe_name='legacy-7', foam_duration_seconds=7)

        migration.clamp_legacy_foam_durations(django_apps, None)

        high.refresh_from_db()
        low.refresh_from_db()
        kept.refresh_from_db()
        self.assertEqual(high.foam_duration_seconds, 10)
        self.assertEqual(low.foam_duration_seconds, 5)
        self.assertEqual(kept.foam_duration_seconds, 7)


class WhiteStreamTests(SimpleTestCase):
    def test_white_upright_folded_blackout_and_overexposure(self):
        detector = object.__new__(FoamStreamInspector)
        valid = np.ones((100, 100), bool)
        upright = np.full((100, 100, 3), 60, np.uint8)
        upright[:, 10:90] = 210
        folded = upright.copy()
        folded[:40] = 60
        for frame, expected in [(upright, NORMAL), (folded, FALLEN),
                                (np.zeros_like(upright), UNKNOWN),
                                (np.full_like(upright, 255), UNKNOWN)]:
            self.assertEqual(detector._measure_white(frame, valid)['observation'], expected)
        valid[:40] = False
        self.assertEqual(detector._measure_white(folded, valid)['observation'], UNKNOWN)

    def test_wrong_color_does_not_share_gray_backing_rule(self):
        detector = object.__new__(FoamStreamInspector)
        detector.config = {}
        reference = np.full((100, 100), 100, np.float32)
        backing = reference.copy()
        backing[:40] = 210
        valid = np.ones((100, 100), bool)
        self.assertEqual(detector._measure(backing, reference, valid)['observation'], FALLEN)
        color_frame = np.repeat(backing.astype(np.uint8)[:, :, None], 3, axis=2)
        self.assertEqual(detector._measure_white(color_frame, valid)['observation'], UNKNOWN)

    def test_plc_old_ok_is_invalidated_before_new_inference(self):
        from .foam_live import LiveFoamRuntime
        live = LiveFoamRuntime()
        live.selection = {'recipe_id': 1, 'recipe_name': 'gray', 'foam_color': 'gray'}
        live.result = {'state': NORMAL}
        live.result_at = time.monotonic()
        adapter = Mock()
        from contextlib import contextmanager
        @contextmanager
        def ownership():
            yield {}, Mock()
        with patch('apps.devices.plc_position_debug.ownership', ownership), \
             patch('apps.devices.plc_position_debug.active', return_value=False), \
             patch.object(live, '_audit'), \
             patch('apps.vision.foam_live.current_selection', return_value={
                 'recipe_id': 2, 'recipe_name': 'white', 'foam_color': 'white'}):
            live._sync_plc(adapter)
        self.assertEqual([c.args for c in adapter.write_point.call_args_list],
                         [('foam_ok', False)])


class SystemBugRegressionTests(TestCase):
    def test_deleted_cleared_and_disabled_defaults_fail_closed(self):
        from .plc_defaults import get_default_recipe
        from .foam_live import LiveFoamRuntime
        from apps.devices.adapters.plc import PLCAdapter, MemoryPLCTransport
        recipe = RackLocationRecipe.objects.create(recipe_name='default-white', foam_color='white')
        PlcVisionDefaults.objects.create(pk=1, rack_recipe=recipe)
        live = LiveFoamRuntime()
        live.selection = current_selection()
        live.result = {'state': NORMAL}
        live.result_at = time.monotonic()
        recipe.delete()
        with self.assertRaises(ValueError): current_selection()
        with self.assertRaises(ValueError): get_default_recipe('rack')
        plc = PLCAdapter(MemoryPLCTransport())
        plc.write_point('foam_ok', True)
        with tempfile.TemporaryDirectory() as directory, override_settings(DATA_DIR=directory), patch.object(live, '_audit'):
            live._sync_plc(plc)
        self.assertFalse(plc.read_point('foam_ok'))
        recipe = automatic_recipe(recipe_name='next')
        url='/vision/api/recipes/plc-defaults/'
        def send(value):
            return self.client.post(url, data=json.dumps({'kind':'rack','recipe_id':value}), content_type='application/json')
        self.assertEqual(send(recipe.pk).status_code,200)
        response=send(None)
        self.assertEqual(response.status_code,200)
        self.assertIsNone(response.json()['rack_recipe_id'])
        with self.assertRaises(ValueError): current_selection()
        for value, status in [(0,400), (True,400), (1.5,400), ('oops',400), (999999,404)]:
            response=send(value)
            self.assertEqual(response.status_code,status)
            self.assertFalse(response.json()['success'])
        recipe.enabled=False;recipe.save()
        self.assertEqual(send(recipe.pk).status_code,404)

    def test_put_limits_save_and_reject_invalid_values_atomically(self):
        recipe=RackLocationRecipe.objects.create(recipe_name='put',max_offset_x=10,roi_config={'keep':1})
        url=f'/vision/api/vision/3d/recipes/{recipe.pk}/'
        response=self.client.put(url,data=json.dumps({'max_offset_x':25,'max_offset_y':0,'max_offset_z':12.5,'max_offset_rz':3}),content_type='application/json')
        self.assertEqual(response.status_code,200)
        recipe.refresh_from_db()
        self.assertEqual(float(recipe.max_offset_x),25)
        self.assertEqual(float(recipe.max_offset_y),0)
        self.assertEqual(float(recipe.max_offset_z),12.5)
        self.assertEqual(float(recipe.max_offset_rz),3)
        self.assertEqual(recipe.roi_config['keep'], 1)
        self.assertEqual(recipe.roi_config['cloud_center_config']['rack_layers'], recipe.layer_count)
        for value in [-1,'NaN','Infinity',None,'',10000000]:
            response=self.client.put(url,data=json.dumps({'recipe_name':'should-not-save','max_offset_x':value}),content_type='application/json')
            self.assertEqual(response.status_code,400)
            recipe.refresh_from_db()
            self.assertEqual(recipe.recipe_name,'put')
            self.assertEqual(float(recipe.max_offset_x),25)

    def test_list_rejects_invalid_filters_as_json(self):
        for key,values in [('layer_no',['bad','-1','6','1.5']),('id',['bad','-1','0','999999999999999999999999'])]:
            for value in values:
                response=self.client.get('/vision/api/vision/3d/recipes/',{key:value})
                self.assertEqual(response.status_code,400)
                self.assertFalse(response.json()['success'])
        self.assertEqual(self.client.get('/vision/api/vision/3d/recipes/',{'layer_no':'1'}).status_code,200)


class WhiteBackgroundRegressionTests(SimpleTestCase):
    def test_uniform_and_low_contrast_fields_are_never_ok(self):
        detector=object.__new__(FoamStreamInspector)
        valid=np.ones((100,100),bool)
        for brightness in (0,159,160,180,210,249,255):
            frame=np.full((100,100,3),brightness,np.uint8)
            self.assertEqual(detector._measure_white(frame,valid)['observation'],UNKNOWN)
        frame=np.full((100,100,3),159,np.uint8);frame[:,10:90]=170
        self.assertEqual(detector._measure_white(frame,valid)['observation'],UNKNOWN)

    def test_full_stream_bright_background_cannot_confirm_ok(self):
        import cv2
        from pathlib import Path
        from django.conf import settings
        profile=Path(settings.BASE_DIR)/'media/vision/foam_stream_templates/pic2/profile.json'
        config=json.loads(profile.read_text(encoding='utf-8'))
        for view in config['views']:
            frame=cv2.imdecode(np.fromfile(profile.parent/view['image'],np.uint8),cv2.IMREAD_COLOR)
            h,w=frame.shape[:2]
            for box in view['regions'].values():
                x1,y1,x2,y2=[round(v*d) for v,d in zip(box,(w,h,w,h))]
                frame[y1:y2,x1:x2]=210
            detector=FoamStreamInspector(profile,foam_color='white')
            for i,t in enumerate([0,.2,.4,.6]):
                result=detector.process(frame,timestamp=t,frame_id=i)
                self.assertEqual(result['state'],UNKNOWN)
            self.assertEqual(result['registration']['status'],'NOT_REQUIRED')


class RecoveryRegressionTests(TestCase):
    def post_default(self, body):
        return self.client.post('/vision/api/recipes/plc-defaults/', data=json.dumps(body), content_type='application/json')

    def test_omitted_id_preserves_default_and_explicit_null_clears(self):
        recipe=RackLocationRecipe.objects.create(recipe_name='keep-default')
        PlcVisionDefaults.objects.create(pk=1,rack_recipe=recipe)
        response=self.post_default({'kind':'rack'})
        self.assertEqual(response.status_code,400)
        self.assertEqual(self.post_default({'kind':'rack','recipe_id':''}).status_code,400)
        self.assertEqual(PlcVisionDefaults.objects.get(pk=1).rack_recipe_id,recipe.pk)
        self.assertEqual(self.post_default({'kind':'rack','recipe_id':None}).status_code,200)
        self.assertIsNone(PlcVisionDefaults.objects.get(pk=1).rack_recipe_id)

    def test_exit_debug_releases_pause_even_when_restart_fails(self):
        from .foam_live import LiveFoamRuntime
        from apps.devices.plc_position_debug import ownership,active
        live=LiveFoamRuntime()
        with tempfile.TemporaryDirectory() as folder,override_settings(DATA_DIR=folder,FOAM_STREAM_AUTO_START=True),patch.object(live,'_audit'):
            with ownership() as (state,save):
                state['foam_manual']=True;state['foam_debug_recipe_id']=99;save()
            live.result={'state':NORMAL};live.result_at=time.monotonic()
            with patch.object(live,'start',side_effect=RuntimeError('camera unavailable')):
                live.set_manual(False)
            with ownership() as (state,save):
                self.assertFalse(active(state))
                self.assertIsNone(state['foam_debug_recipe_id'])
            self.assertIsNone(live.result)
            self.assertEqual(live.result_at,0)
            self.assertIn('camera unavailable',live.status()['error'])
            self.assertTrue(live.status()['stale'])

    def test_resume_external_does_not_start_hardware(self):
        from .foam_live import LiveFoamRuntime
        live=LiveFoamRuntime()
        with tempfile.TemporaryDirectory() as folder,override_settings(DATA_DIR=folder,FOAM_STREAM_AUTO_START=False),patch.object(live,'start') as start,patch.object(live,'_audit'):
            live.set_manual(False)
            start.assert_not_called()
            self.assertFalse(live.manual_status())

    def test_startup_missing_default_recovers_on_committed_selection(self):
        from .foam_live import LiveFoamRuntime,start_automatic
        live=LiveFoamRuntime()
        recipe=automatic_recipe(recipe_name='recovery')
        with tempfile.TemporaryDirectory() as folder,override_settings(DATA_DIR=folder,FOAM_STREAM_AUTO_START=True),patch('apps.vision.foam_live.runtime',live),patch.object(live,'_audit'):
            # Missing recipe permits preview startup, but never a detection verdict.
            with patch('apps.vision.foam_live.threading.Thread'):
                start_automatic()
            from apps.devices.adapters.camera import CameraAdapter
            CameraAdapter._stream_active = False
            self.assertTrue(live.automatic_requested)
            self.assertIn('尚未匹配有效配方',live.processing_error)
            def restarted():
                self.assertEqual(current_selection()['recipe_id'],recipe.pk)
                live.error=''
            with patch.object(live,'start',side_effect=restarted) as start:
                with self.captureOnCommitCallbacks(execute=True):
                    self.assertEqual(self.post_default({'kind':'rack','recipe_id':recipe.pk}).status_code,200)
                    start.assert_not_called()
                start.assert_called_once()
            self.assertEqual(live.error,'')

    def test_default_save_never_overrides_manual_or_external_or_unarmed_process(self):
        from .foam_live import LiveFoamRuntime
        from apps.devices.plc_position_debug import ownership
        recipe=automatic_recipe(recipe_name='guarded')
        for auto,armed,manual in [(False,True,False),(True,False,False),(True,True,True)]:
            live=LiveFoamRuntime();live.automatic_requested=armed
            with tempfile.TemporaryDirectory() as folder,override_settings(DATA_DIR=folder,FOAM_STREAM_AUTO_START=auto),patch('apps.vision.foam_live.runtime',live),patch.object(live,'start') as start:
                with ownership() as (state,save):state['foam_manual']=manual;save()
                with self.captureOnCommitCallbacks(execute=True):
                    self.assertEqual(self.post_default({'kind':'rack','recipe_id':recipe.pk}).status_code,200)
                start.assert_not_called()
                self.assertEqual(live.manual_status(),manual)

    def test_failed_retry_keeps_saved_default_and_reports_failure(self):
        from .foam_live import LiveFoamRuntime
        live=LiveFoamRuntime();live.automatic_requested=True
        recipe=automatic_recipe(recipe_name='retry-failure')
        with tempfile.TemporaryDirectory() as folder,override_settings(DATA_DIR=folder,FOAM_STREAM_AUTO_START=True),patch('apps.vision.foam_live.runtime',live),patch.object(live,'start',side_effect=RuntimeError('camera unavailable')):
            with self.captureOnCommitCallbacks(execute=True):
                response=self.post_default({'kind':'rack','recipe_id':recipe.pk})
            self.assertEqual(response.status_code,200)
            self.assertEqual(current_selection()['recipe_id'],recipe.pk)
            self.assertIn('camera unavailable',live.error)

    def test_station_poll_once_slot_switch_never_triggers_reentrant_lock_error(self):
        from .foam_live import LiveFoamRuntime
        from apps.devices.adapters.plc import PLCAdapter, MemoryPLCTransport
        from apps.workflow.station_service import StationWorkflowService
        r1 = RackLocationRecipe.objects.create(recipe_name='slot-1', foam_color='gray', foam_duration_seconds=5)
        r2 = RackLocationRecipe.objects.create(recipe_name='slot-2', foam_color='white', foam_duration_seconds=10)
        PlcVisionDefaults.objects.create(pk=1, rack_recipe=r1, rack_recipe_2=r2, active_rack_slot=1)
        live = LiveFoamRuntime()
        live.automatic_requested = True
        live.threads = [Mock(is_alive=Mock(return_value=True))]
        live.processing_error = '检测初始化失败，正在重试：old'
        plc = PLCAdapter(MemoryPLCTransport())
        plc.write_point('rack_working', False)
        plc.write_point('rack_working_2', True)
        service = StationWorkflowService(plc=plc, mes_service=Mock(), vision_gateway=Mock(),
                                         device_service=Mock(), alarm_service=Mock())
        with tempfile.TemporaryDirectory() as folder, \
             override_settings(DATA_DIR=folder, FOAM_STREAM_AUTO_START=True), \
             patch('apps.vision.foam_live.runtime', live), \
             patch('apps.vision.foam_live.FoamStreamInspector', return_value=Mock()), \
             patch.object(live, '_audit'):
            with self.captureOnCommitCallbacks(execute=True):
                service.poll_once()
        self.assertEqual(live.error, '')
        self.assertEqual(live.processing_error, '')
        self.assertEqual(live.configured_duration, 10)
        self.assertEqual(PlcVisionDefaults.objects.get(pk=1).active_rack_slot, 2)

    def test_running_runtime_refreshes_and_never_clobbers_error_on_debug_busy(self):
        from .foam_live import LiveFoamRuntime, retry_automatic_after_recipe_change
        from apps.devices.plc_position_debug import DebugBusy
        recipe = automatic_recipe(recipe_name='refresh-ok', foam_color='white', foam_duration_seconds=8)
        live = LiveFoamRuntime()
        live.automatic_requested = True
        live.threads = [Mock(is_alive=Mock(return_value=True))]
        live.processing_error = '检测初始化失败，正在重试：missing default'
        live.error = '默认配方已保存；自动检测启动失败：stale'
        with tempfile.TemporaryDirectory() as folder, \
             override_settings(DATA_DIR=folder, FOAM_STREAM_AUTO_START=True), \
             patch('apps.vision.foam_live.runtime', live), \
             patch('apps.vision.foam_live.FoamStreamInspector', return_value=Mock()):
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.post_default({'kind': 'rack', 'recipe_id': recipe.pk}).status_code, 200)
            self.assertEqual(live.error, '')
            self.assertEqual(live.processing_error, '')
            self.assertEqual(live.configured_duration, 8)
            with patch('apps.devices.plc_position_debug.ownership', side_effect=DebugBusy('PLC 操作正在执行，请稍后重试')):
                retry_automatic_after_recipe_change()
            self.assertEqual(live.error, '')
