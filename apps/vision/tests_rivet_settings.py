import cv2
import numpy as np
from unittest.mock import patch
from django.test import TestCase
from django.urls import reverse
from .rivet_settings import DEFAULTS, RivetSettingsForm, load_settings
from .rack_rivet_rows import detect_rows
from .models import PlcVisionDefaults
from . import rack_rivet

class RivetSettingsTests(TestCase):
    def image(self, radius=15, both=True):
        image = np.full((1080,1440),25,np.uint8)
        for y in ((300,500) if both else (300,)):
            cv2.circle(image,(700,y),radius,180,-1)
            cv2.circle(image,(700,y),max(2,radius//3),35,-1)
        return image

    def test_save_reload_and_invalid_save_preserves_previous(self):
        url = reverse('devices:settings')
        self.assertContains(self.client.get(url), '料架二维识别')
        data = dict(DEFAULTS, section='rivet_2d', halcon_min_score=.92)
        response = self.client.post(url, data)
        self.assertContains(response, '已保存，下一次识别使用新参数')
        self.assertEqual(load_settings()['halcon_min_score'], .92)
        for key in ('geometry_enabled', 'candidate_limit', 'combination_limit', 'min_score', 'require_both_rows'):
            self.assertNotIn(key, RivetSettingsForm().fields)
            self.assertNotIn(key, load_settings())
        for label in ('上下排排列设置', '最多参与组合的圆', '最低平均排列评分', '关闭候选截断'):
            self.assertNotContains(response, label)
        data['halcon_min_score'] = 2
        self.client.post(url, data)
        self.assertEqual(load_settings()['halcon_min_score'], .92)
        PlcVisionDefaults.objects.filter(pk=1).update(rivet_2d_settings={
            'min_radius': 999, 'min_score_enabled': True, 'min_score': 99,
            'require_both_rows': False, 'halcon_min_score': .91})
        self.assertEqual(load_settings()['halcon_min_score'], .91)
        self.assertNotIn('require_both_rows', load_settings())
        self.assertNotIn('min_score', load_settings())

    def test_row_settings_still_apply(self):
        image = self.image(both=False)
        with patch('apps.vision.rack_rivet_rows.detect_halcon', return_value=[
                dict(u=700., v=300., radius_px=20.02, score=.95, ranking_score=.95)]):
            self.assertFalse(detect_rows(image, 2)['success'])
            result = detect_rows(image, 2, dict(require_both_rows=False), selected_row='top')
            self.assertTrue(result['success'])
            self.assertEqual(result['rows']['top'][0]['score'], .95)
            self.assertFalse(detect_rows(image, 2, dict(require_both_rows=False,
                min_score_enabled=True, min_score=.99))['success'])
        for name in ('min_radius', 'custom_hough', 'brightness_enabled', 'circle_threshold'):
            self.assertNotIn(name, RivetSettingsForm().fields)

    def test_measure_reads_saved_settings(self):
        saved = dict(DEFAULTS,require_both_rows=False)
        PlcVisionDefaults.objects.create(pk=1,rivet_2d_settings=saved)
        image = self.image(both=True)
        cloud = np.zeros((*image.shape,3))
        config = dict(algorithm='rivet',rack_layers=2,imageSize=[1440,1080],selected_row='top')
        with patch('apps.vision.rack_rivet_rows.detect_halcon', return_value=[dict(u=700., v=y, radius_px=20.02, score=.95, ranking_score=.95) for y in (300., 500.)]), patch.object(rack_rivet,'measure_with_fallback',return_value={'xyz_mm':[1,2,1000],'status':'DIRECT_LOOKUP'}):
            result = rack_rivet.measure(cloud,image,config,{'source':'rvc_camera','camera':{'pointcloud_unit':'mm'}})
        self.assertTrue(result['success'])
        self.assertEqual(len(result['points']),1)

    def test_halcon_settings_saved_and_forwarded(self):
        data = dict(DEFAULTS, section='rivet_2d', halcon_min_score=.93, halcon_num_matches=8,
                    halcon_angle_start=10, halcon_angle_extent=180)
        self.client.post(reverse('devices:settings'), data)
        self.assertEqual(load_settings()['halcon_min_score'], .93)
        with patch('apps.vision.rack_rivet_rows.detect_halcon', return_value=[]) as detect:
            detect_rows(self.image(), options=load_settings())
        self.assertEqual(detect.call_args.kwargs['options']['halcon_num_matches'], 0)
        self.assertNotIn('halcon_num_matches', RivetSettingsForm().fields)
        for invalid in ({'halcon_min_score': 1.1}, {'halcon_scale_row_min': 1.2},
                        {'halcon_scale_column_min': 1.05, 'halcon_scale_column_max': .95},
                        {'halcon_angle_start': 300, 'halcon_angle_extent': 180},
                        {'halcon_pyramid_start': 1, 'halcon_pyramid_end': 4}):
            form = RivetSettingsForm(dict(DEFAULTS, **invalid))
            self.assertFalse(form.is_valid(), invalid)
        self.client.post(reverse('devices:settings'), dict(data, halcon_min_score=2))
        self.assertEqual(load_settings()['halcon_min_score'], .93)
