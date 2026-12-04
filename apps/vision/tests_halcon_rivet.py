"""Contract tests; real HALCON image replay requires the licensed runtime."""
import hashlib
import math
from unittest import TestCase
from unittest.mock import Mock, patch
import numpy as np

from .algorithms import halcon_rivet as matcher
from .rack_rivet_rows import detect_rows


class HalconMatcherTests(TestCase):
    def test_original_model_and_exact_operator_arguments(self):
        self.assertEqual(hashlib.sha256(matcher.MODEL_PATH.read_bytes()).hexdigest(),
                         'f4122a185d6081c80d63202198bab43151115d72aa87c7fa7b62969474ae4344')
        api = Mock()
        api.find_aniso_shape_model.return_value = (
            [300.125], [843.875], [.12], [.95], [1.05], [.9123])
        gray = np.arange(600, dtype=np.uint8).reshape(20, 30)[:, ::2]
        with patch.object(matcher, '_halcon', api), patch.object(matcher, '_model', None):
            hits = matcher.detect_image(gray)
            matcher.detect_image(gray)
            api.read_shape_model.assert_called_once_with(str(matcher.MODEL_PATH))
            api.set_system.assert_called_once_with('border_shape_models', 'false')
            np.testing.assert_array_equal(api.himage_from_numpy_array.call_args.args[0], gray)
            api.find_aniso_shape_model.assert_called_with(
                api.himage_from_numpy_array.return_value, api.read_shape_model.return_value,
                0., 2*math.pi, .9, 1.1, .9, 1.1, .8, 0, .5, 'least_squares', [4, 1], .75)
            self.assertEqual((hits[0]['u'], hits[0]['v'], hits[0]['score']), (843.875, 300.125, .9123))
            self.assertEqual(hits[0]['angle'], .12)
            matcher.close()
            api.clear_shape_model.assert_called_once()

    def test_no_match_and_runtime_failure_never_fall_back(self):
        api = Mock()
        api.find_aniso_shape_model.return_value = ([], [], [], [], [], [])
        with patch.object(matcher, '_halcon', api), patch.object(matcher, '_model', 'model'):
            self.assertEqual(matcher.detect_image(np.zeros((30, 40), np.uint8)), [])
            api.find_aniso_shape_model.side_effect = RuntimeError('license missing')
            with self.assertRaisesRegex(ValueError, 'license missing'):
                matcher.detect_image(np.zeros((30, 40), np.uint8))
        with patch.object(matcher, '_halcon', None), patch.object(matcher, 'Halcon1911', side_effect=ImportError('clr')):
            with self.assertRaisesRegex(ValueError, 'HALCON 运行环境不可用'):
                matcher.detect_image(np.zeros((30, 40), np.uint8))

    def test_row_numbering_preserves_halcon_centers_for_all_layers(self):
        for layers in (2, 3, 4):
            hits = [dict(u=x+.125, v=y+.375, radius_px=20.02, score=.95, ranking_score=.95)
                    for y in (300, 500) for x in (300, 800, 1300)[:layers-1]]
            with patch('apps.vision.rack_rivet_rows.detect_halcon', return_value=hits):
                result = detect_rows(np.zeros((1080, 1440), np.uint8), layers)
            self.assertTrue(result['success'], result)
            self.assertEqual(result['rows']['top'], hits[:layers-1])
            self.assertEqual(result['rows']['bottom'], hits[layers-1:])

    def test_custom_settings_reach_actual_operator(self):
        api = Mock()
        api.find_aniso_shape_model.return_value = ([], [], [], [], [], [])
        with patch.object(matcher, '_halcon', api), patch.object(matcher, '_model', 'model'):
            matcher.detect_image(np.zeros((40, 40), np.uint8), dict(
                halcon_min_score=.95, halcon_num_matches=9, halcon_angle_start=30,
                halcon_angle_extent=180, halcon_greediness=.6, halcon_max_overlap=.3,
                halcon_subpixel='interpolation', halcon_pyramid_start=3, halcon_pyramid_end=2))
        args = api.find_aniso_shape_model.call_args.args
        self.assertEqual(args[2:4], (math.radians(30), math.pi))
        self.assertEqual(args[8:], (.95, 9, .3, 'interpolation', [3, 2], .6))

    def test_all_matches_survive_layer_selection_and_missing_rows(self):
        hits = [dict(u=100.+i*100, v=200., radius_px=20., score=.9, ranking_score=.9) for i in range(9)]
        with patch('apps.vision.rack_rivet_rows.detect_halcon', return_value=hits) as detect:
            result = detect_rows(np.zeros((1080,1440), np.uint8), rack_layers=4)
        self.assertFalse(result['success'])  # No complete top/bottom pairing for PLC.
        self.assertTrue(result['detection_success'])
        self.assertEqual(len(result['matches']), 9)
        self.assertEqual([p['name'] for p in result['matches']], [f'R{i}' for i in range(1,10)])
        self.assertEqual(detect.call_args.kwargs['options']['halcon_num_matches'], 0)

    def test_line_guard_excludes_off_row_match_and_accepts_sloped_rows(self):
        coords = [(179.1,532.2),(728.1,518.7),(1304.1,501.1),
                  (206.7,714.2),(741.8,706.),(1280.,697.4),(585.1,390.1)]
        hits = [dict(u=x,v=y,radius_px=20.,score=.99,ranking_score=.99) for x,y in coords]
        for layers in (2,3,4):
            with patch('apps.vision.rack_rivet_rows.detect_halcon', return_value=hits):
                result=detect_rows(np.zeros((1080,1440),np.uint8),layers)
            self.assertTrue(result['success'],result)
            self.assertEqual(len(result['matches']),7)
            self.assertNotIn(hits[-1],result['detected_rows']['top'])
            self.assertNotIn(hits[-1],result['detected_rows']['bottom'])
            self.assertEqual(result['rows']['bottom'], hits[3:3+layers-1])

    def test_bent_rows_cannot_bypass_guard_with_smaller_recipe(self):
        coords=[(100,200),(600,260),(1100,200),(100,600),(600,660),(1100,600)]
        hits=[dict(u=x,v=y,radius_px=20.,score=.99,ranking_score=.99) for x,y in coords]
        for layers in (2,3,4):
            with patch('apps.vision.rack_rivet_rows.detect_halcon',return_value=hits):
                result=detect_rows(np.zeros((1080,1440),np.uint8),layers)
            self.assertFalse(result['success'],result)
            self.assertEqual(result['rows'],{})
            self.assertIn('直线容差',result['error'])
        with patch('apps.vision.rack_rivet_rows.detect_halcon',return_value=hits):
            result=detect_rows(np.zeros((1080,1440),np.uint8),4,dict(row_line_tolerance_px=70))
        self.assertTrue(result['success'])
