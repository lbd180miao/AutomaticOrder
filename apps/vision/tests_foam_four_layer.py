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

    def test_missing_history_label_preserves_ng(self):
        from .video_history import _extract_side_summaries
        rows=_extract_side_summaries({'sides':{'right':{'state':FALLEN,'defect_type':'MISSING','reason':'missing'}}})
        self.assertEqual(rows[0]['state'],'缺棉 (NG)')
        self.assertTrue(rows[0]['is_ng'])

    def test_single_frame_verdict_requires_both_sides(self):
        from .algorithms.foam_stream import frame_observation
        self.assertEqual(frame_observation({'sides':{'left':{'observation':NORMAL}}}),UNKNOWN)
        self.assertEqual(frame_observation({'sides':{'left':{'observation':NORMAL},'right':{'observation':FALLEN}}}),FALLEN)
