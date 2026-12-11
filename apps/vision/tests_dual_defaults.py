import json
from unittest.mock import Mock, patch
from django.test import TestCase
from .models import PlcVisionDefaults, RackLocationRecipe
from .plc_defaults import get_default_recipe
from .foam_selection import current_selection
from .test_recipe_factory import automatic_recipe
from apps.workflow.plc_inputs import collect_events, TRIGGERS
from apps.workflow.station_service import StationWorkflowService, ExistingVisionGateway
from apps.devices.adapters.plc import PLCAdapter, MemoryPLCTransport


class DualDefaultsTests(TestCase):
    def setUp(self):
        self.first = automatic_recipe(recipe_name='first', foam_color='gray')
        self.second = automatic_recipe(recipe_name='second', foam_color='white')
        PlcVisionDefaults.objects.create(pk=1, rack_recipe=self.first, rack_recipe_2=self.second)

    def post(self, slot, recipe):
        return self.client.post('/vision/api/recipes/plc-defaults/', json.dumps(
            {'kind':'rack', 'rack_slot':slot, 'recipe_id':recipe}), content_type='application/json')

    def test_choices_save_and_clear_independently(self):
        self.assertEqual(self.post(2, self.first.pk).status_code, 200)
        self.assertEqual(self.post(1, None).status_code, 200)
        data = self.client.get('/vision/api/recipes/plc-defaults/').json()
        self.assertIsNone(data['rack_recipe_id'])
        self.assertEqual(data['rack_recipe_2_id'], self.first.pk)
        self.assertEqual(get_default_recipe('rack', 2), self.first)
        with self.assertRaises(ValueError): get_default_recipe('rack', 1)

    def test_invalid_slot_and_disabled_recipe_preserve_choices(self):
        for slot in (0,3,True,None,'bad'):
            self.assertEqual(self.post(slot, None).status_code, 400)
        self.second.enabled=False;self.second.save()
        self.assertEqual(self.post(1, self.second.pk).status_code, 404)
        self.assertEqual(get_default_recipe('rack', 1), self.first)

    def test_four_layer_choice_persists_without_plc_output_validation(self):
        recipe = RackLocationRecipe.objects.create(recipe_name='four-layer', layer_count=4)
        with patch('apps.vision.recipe_readiness.validate_automatic_recipe') as validate:
            for slot in (1, 2):
                response = self.post(slot, recipe.pk)
                self.assertEqual(response.status_code, 200, response.content)
                self.assertTrue(response.json()['success'])
                self.assertEqual(get_default_recipe('rack', slot), recipe)
            validate.assert_not_called()
        saved = self.client.get('/vision/api/recipes/plc-defaults/').json()
        self.assertEqual([saved['rack_recipe_id'], saved['rack_recipe_2_id']], [recipe.pk, recipe.pk])

    def test_live_plc_levels_switch_both_vision_selections_without_barcodes(self):
        plc=PLCAdapter(MemoryPLCTransport())
        service=StationWorkflowService(plc=plc, mes_service=Mock(), vision_gateway=Mock(),
                                      device_service=Mock(), alarm_service=Mock())
        def poll(first,second):
            plc.write_point('rack_working', first);plc.write_point('rack_working_2',second)
            service._poll_once_owned()
        poll(False,True)
        self.assertEqual(get_default_recipe('rack'),self.second)
        self.assertEqual(current_selection()['foam_color'],'white')
        poll(True,False)
        self.assertEqual(get_default_recipe('rack'),self.first)
        self.assertEqual(current_selection()['foam_color'],'gray')
        poll(False,False)
        self.assertEqual(get_default_recipe('rack'),self.first)
        poll(True,True)
        with self.assertRaisesRegex(ValueError,'工作料框不唯一'): current_selection()
        poll(False,True)
        self.assertEqual(get_default_recipe('rack'),self.second)

    def test_position_jobs_keep_slot_from_each_snapshot(self):
        def sample(**values):return {**dict.fromkeys(TRIGGERS,False),**values}
        observed={}
        collect_events(observed,[sample()],initialize=True)
        events,_=collect_events(observed,[sample(position_trigger=True),
            sample(),sample(position_trigger_2=True)])
        jobs=[e for e in events if e['trigger']=='position_trigger']
        self.assertEqual([e['data']['rack_slot'] for e in jobs],[1,2])
        # Independent of rack_working conflicts: trigger 1 always maps to slot 1, trigger 2 to slot 2.
        events,_=collect_events(observed,[sample(),sample(rack_working=True,rack_working_2=True,position_trigger=True,position_trigger_2=True)])
        jobs=[e for e in events if e['trigger']=='position_trigger']
        self.assertEqual([e['data']['rack_slot'] for e in jobs],[1,2])
        with self.assertRaises(ValueError):get_default_recipe('rack',0)

    def test_async_capture_uses_frozen_slot_after_active_slot_changes(self):
        # Stop before camera I/O; verify the recipe that would acquire the frame.
        gateway=ExistingVisionGateway()
        from .task_lifecycle import new_task
        from .plc_defaults import set_active_rack_slot
        recipe = get_default_recipe('rack', 2)
        task = new_task('frozen-slot')
        set_active_rack_slot(1)
        PlcVisionDefaults.objects.filter(pk=1).update(rack_recipe_2=self.first)
        with patch('apps.vision.rack_location.Rack3DLocator.acquire_workbench',side_effect=RuntimeError('stop')) as acquire:
            with self.assertRaisesRegex(RuntimeError,'stop'):
                gateway._capture_position_job({'rack_slot':2}, task, recipe)
        acquire.assert_called_once_with(recipe_id=self.second.pk)

    def test_page_explains_automatic_selection_without_manual_defaults(self):
        response=self.client.get('/vision/recipes/')
        self.assertContains(response,'自动选用对应的 2／3／4／5 层启用配方')
        self.assertContains(response,'id="rp-auto-selection"')
        self.assertNotContains(response,'id="rp-default-1"')
        self.assertNotContains(response,'id="rp-default-2"')
        self.assertNotContains(response,'name="capture_pose_slot"')



    def test_same_recipe_on_both_slots_invalidates_old_foam_ok(self):
        import time
        import tempfile
        from django.test import override_settings
        from .foam_live import LiveFoamRuntime
        from .plc_defaults import set_active_rack_slot
        PlcVisionDefaults.objects.filter(pk=1).update(rack_recipe_2=self.first)
        live=LiveFoamRuntime()
        live.selection=current_selection()
        live.trigger_phase='complete'
        live.result={'state':'NORMAL'}
        live.result_at=time.monotonic()
        plc=PLCAdapter(MemoryPLCTransport())
        with tempfile.TemporaryDirectory() as directory, override_settings(DATA_DIR=directory), patch.object(live,'_audit'):
            live._sync_plc(plc)
            self.assertTrue(plc.read_point('foam_ok'))
            set_active_rack_slot(2)
            self.assertEqual(current_selection()['recipe_id'],self.first.pk)
            live._sync_plc(plc)
            self.assertFalse(plc.read_point('foam_ok'))
