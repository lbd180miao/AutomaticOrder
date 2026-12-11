import json
from unittest.mock import patch
import numpy as np
from django.test import TestCase
from .models import RackLocationRecipe
from .rack_rivet_rows import detect_rows, recipe_config
from .rivet_divider import validate


class DividerTests(TestCase):
    def test_required_count_for_each_layer_and_slot(self):
        image = np.zeros((1080, 1440), np.uint8)
        for layers in (2, 3, 4):
            for slot, row, y, other_y in ((1, 'bottom', 700, 200), (2, 'top', 200, 700)):
                config = dict(rack_slot=slot, divider_enabled=True,
                              divider_lines={'1': [0, .5, 1, .5], '2': [0, .5, 1, .5]})
                for count in range(layers):
                    # A complete opposite row must not hide missing target rivets.
                    hits = [dict(u=100+i*400, v=v, radius_px=20., score=.95, ranking_score=.95)
                            for v, n in ((y, count), (other_y, 3)) for i in range(n)]
                    with self.subTest(layers=layers, slot=slot, count=count), patch(
                            'apps.vision.rack_rivet_rows.detect_halcon', return_value=hits):
                        result = detect_rows(image, layers, selected_row=row, divider_config=config)
                        self.assertEqual(result['success'], count == layers-1)
                        if result['success']:
                            self.assertEqual(len(result['rows'][row]), layers-1)

    def test_defaults_for_other_recipes_preserve_custom_and_disabled_state(self):
        from .rivet_divider import pixel_fields, DEFAULT_PIXELS, with_defaults
        recipe = RackLocationRecipe.objects.create(recipe_name='default-lines', layer_count=2)
        fields = pixel_fields(recipe)
        for slot in ('1', '2'):
            np.testing.assert_allclose(fields['divider_pixels'][slot], DEFAULT_PIXELS[slot])
        config = recipe_config(recipe, rack_slot=2)
        self.assertFalse(config.get('divider_enabled', False))
        custom = {'divider_enabled': True, 'divider_lines': {'1':[0,.2,1,.3]}}
        self.assertEqual(with_defaults(custom)['divider_lines'], custom['divider_lines'])
        self.assertEqual(with_defaults({'divider_lines':{}})['divider_lines'], {})

    def test_pixel_coordinates_round_trip_and_invalid_update(self):
        from .rivet_divider import pixel_fields
        recipe = RackLocationRecipe.objects.create(recipe_name='pixel-lines', layer_count=3)
        url = '/vision/api/vision/3d/recipes/'
        data = dict(id=recipe.pk, divider_enabled=True, divider_image_size=[1440,1080],
                    divider_pixels={'1':[0,540,1440,600], '2':[20,400,1400,450]})
        response = self.client.patch(url,json.dumps(data),content_type='application/json')
        self.assertEqual(response.status_code,200,response.content)
        recipe.refresh_from_db()
        fields = pixel_fields(recipe)
        np.testing.assert_allclose(fields['divider_pixels']['1'],data['divider_pixels']['1'])
        np.testing.assert_allclose(fields['divider_pixels']['2'],data['divider_pixels']['2'])
        self.assertEqual(fields['divider_image_size'],[1440,1080])
        data['divider_pixels']['1']=[0,540,1500,600]
        response=self.client.patch(url,json.dumps(data),content_type='application/json')
        self.assertNotEqual(response.status_code,200)
        recipe.refresh_from_db()
        self.assertEqual(pixel_fields(recipe),fields)

    def test_independent_lines_and_disabled_fallback(self):
        hits = [dict(u=x, v=y, radius_px=20., score=.95, ranking_score=.95)
                for y in (200, 500) for x in (100, 600, 1100)]
        image = np.zeros((1080,1440),np.uint8)
        for slot, row, y in ((1,'bottom',500),(2,'top',200)):
            config = dict(rack_slot=slot, divider_enabled=True,
                          divider_lines={'1':[0,.3,1,.35], '2':[0,.4,1,.45]})
            with patch('apps.vision.rack_rivet_rows.detect_halcon',return_value=hits):
                result=detect_rows(image,3,selected_row=row,divider_config=config)
            self.assertTrue(result['success'],result)
            self.assertEqual([p['v'] for p in result['rows'][row]],[y,y])
            config['divider_lines']={}
            with patch('apps.vision.rack_rivet_rows.detect_halcon',return_value=hits):
                self.assertFalse(detect_rows(image,3,selected_row=row,divider_config=config)['success'])
                config['divider_enabled']=False
                self.assertTrue(detect_rows(image,3,selected_row=row,divider_config=config)['success'])

    def test_validation(self):
        for line in ([.5,0,.5,1], [0,0,1,float('nan')], [0,0,2,1]):
            with self.assertRaises(ValueError):
                validate(dict(divider_lines={'1':line}))

    def test_recipe_toggle_preserves_both_lines(self):
        lines={'1':[0,.3,1,.4],'2':[0,.6,1,.7]}
        recipe=RackLocationRecipe.objects.create(recipe_name='divider',layer_count=3,
            roi_config={'cloud_center_config':{'divider_lines':lines}})
        url='/vision/api/vision/3d/recipes/'
        response=self.client.patch(url,json.dumps({'id':recipe.pk,'divider_enabled':True}),content_type='application/json')
        self.assertEqual(response.status_code,200,response.content)
        recipe.refresh_from_db()
        for slot in (1,2):
            config=recipe_config(recipe,rack_slot=slot,image_size=[1440,1080])
            self.assertTrue(config['divider_enabled'])
            self.assertEqual(config['divider_lines'],lines)
        response=self.client.patch(url,json.dumps({'id':recipe.pk,'divider_enabled':False}),content_type='application/json')
        self.assertEqual(response.status_code,200,response.content)
        recipe.refresh_from_db()
        self.assertFalse(recipe_config(recipe,rack_slot=1)['divider_enabled'])
        self.assertEqual(recipe_config(recipe,rack_slot=1)['divider_lines'],lines)
