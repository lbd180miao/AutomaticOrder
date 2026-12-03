from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import TestCase

from .adapters.plc import MemoryPLCTransport, PLCAdapter
from .plc_db100 import position_values
from .plc_position_debug import capture_position, dual_group_position, step


class CaptureCompletionTests(TestCase):
    def test_camera_exception_is_visible_in_vision_history(self):
        from apps.vision.models import VisionTask
        recipe = SimpleNamespace(roi_config={'cloud_center_reference': True}, layer_count=1)
        with patch('apps.vision.models.RackLocationRecipe.objects.get', return_value=recipe), \
             patch('apps.vision.rack_location.Rack3DLocator.capture', side_effect=RuntimeError('camera offline')):
            with self.assertRaisesRegex(RuntimeError, 'camera offline'):
                capture_position(1, 1)
        task = VisionTask.objects.get()
        self.assertEqual(task.status, 'FAILED')
        self.assertEqual(task.error_message, 'camera offline')
        self.assertIsNotNone(task.finished_at)

    def test_result_only_write_does_not_touch_trigger_or_handshake(self):
        plc = PLCAdapter(MemoryPLCTransport())
        plc.write_point('position_trigger', True)
        state = {'phase': 'WAIT_TRIGGER', 'recipe_id': 1, 'layer_no': 1}
        original_write = plc.write_point
        plc.write_point = Mock(wraps=original_write)

        def capture(*_, on_captured, rack_slot):
            self.assertEqual(rack_slot, 1)
            self.assertTrue(plc.read_point('position_trigger'))
            on_captured()
            plc.write_point.assert_not_called()  # Capture completion has no PLC handshake.
            return {'is_success': True, 'compensation_x': 1,
                    'compensation_y': 2, 'compensation_z': 3}

        step(state, plc, capture)
        self.assertEqual([c.args[0] for c in plc.write_point.call_args_list],
                         [f'layer_delta_z1_{i}' for i in range(5)])
        self.assertTrue(plc.read_point('position_trigger'))
        self.assertEqual([plc.read_point(f'layer_delta_z1_{i}') for i in range(5)], [0.0, 3.0, 0.0, 0.0, 0.0])
        step(state, plc, Mock(side_effect=AssertionError('duplicate capture')))
        self.assertEqual(state['phase'], 'WAIT_ACK')
        plc.write_point('position_trigger', False)
        step(state, plc, Mock(side_effect=AssertionError('duplicate capture')))
        plc.write_point('position_trigger', True)
        plc.write_point.reset_mock()
        step(state, plc, capture)
        self.assertEqual(state['count'], 2)

    def test_capture_failure_does_not_signal_photo_complete(self):
        plc = PLCAdapter(MemoryPLCTransport())
        plc.write_point('position_trigger', True)
        with patch.object(plc, 'write_point', wraps=plc.write_point) as write:
            step({'phase': 'WAIT_TRIGGER', 'recipe_id': 1, 'layer_no': 1}, plc,
                 Mock(side_effect=RuntimeError('camera disconnected')))
        self.assertEqual([c.args for c in write.call_args_list],
                         [(f'layer_delta_z1_{i}', 0.0) for i in range(5)])
        self.assertTrue(plc.read_point('position_trigger'))

    def test_real_capture_boundary_precedes_calculation(self):
        recipe = SimpleNamespace(roi_config={'cloud_center_reference': True}, layer_count=1,
                                 max_offset_x=100, max_offset_y=100,
                                 max_offset_z=100, max_offset_rz=10)
        order = []
        result = {'locate_ok': True, 'robot_groups': {'A': {
            'coordinate_system': 'robot_base', 'translation_mm': {'x': 1, 'y': 2, 'z': 3},
            'rotation_deg': {'rz': 0}}}}

        def acquired(**kwargs):
            order.append('capture')
            return {'pointcloud_token': 'frame.npy'}

        def calculate(**kwargs):
            order.append('calculate')
            return result

        with patch('apps.vision.models.RackLocationRecipe.objects.get', return_value=recipe), \
             patch('apps.vision.rack_location.Rack3DLocator.capture', side_effect=acquired), \
             patch('apps.vision.rack_location.RackLocationService.calculate_workbench', side_effect=calculate):
            output = capture_position(1, 1, on_captured=lambda: order.append('notify'))
        self.assertEqual(order, ['capture', 'notify', 'calculate'])
        self.assertTrue(output['is_success'])
        self.assertEqual(output['compensation_x2'], 0)
        result['robot_groups']['B'] = {'coordinate_system': 'camera'}
        self.assertFalse(dual_group_position(result, recipe)['is_success'])

    def test_non_finite_z_compensation_is_rejected_and_missing_defaults_zero(self):
        self.assertEqual(
            position_values({'offset_z': 3.5}, rack_slot=1),
            {'layer_delta_z1_0': 0.0, 'layer_delta_z1_1': 3.5, 'layer_delta_z1_2': 0.0,
             'layer_delta_z1_3': 0.0, 'layer_delta_z1_4': 0.0},
        )
        self.assertEqual(
            position_values({'z_compensations': [99.0, 1.5, None, -2.5, 4.0]}, rack_slot=2),
            {'layer_delta_z2_0': 0.0, 'layer_delta_z2_1': 1.5, 'layer_delta_z2_2': 0.0,
             'layer_delta_z2_3': -2.5, 'layer_delta_z2_4': 4.0},
        )
        with self.assertRaises(ValueError):
            position_values({'offset_z': float('nan')}, rack_slot=1)


class AutomaticCaptureHistoryTests(TestCase):
    def test_acquired_frame_survives_calculation_failure(self):
        import tempfile
        from pathlib import Path
        from django.test import override_settings
        from apps.vision.models import VisionTask
        recipe = SimpleNamespace(roi_config={'cloud_center_reference': True}, layer_count=1)
        with tempfile.TemporaryDirectory() as folder, override_settings(MEDIA_ROOT=folder, MEDIA_URL='/media/'):
            Path(folder, 'frame.png').write_bytes(b'captured-frame')
            with patch('apps.vision.models.RackLocationRecipe.objects.get', return_value=recipe), \
                 patch('apps.vision.rack_location.Rack3DLocator.capture', return_value={
                     'pointcloud_token': 'frame.npy', 'pointcloud_preview_url': '/media/frame.png',
                     'image_width': 2, 'image_height': 2}), \
                 patch('apps.vision.rack_location.RackLocationService.calculate_workbench', side_effect=ValueError('ROI 已变化')):
                with self.assertRaisesRegex(ValueError, 'ROI 已变化'):
                    capture_position(1, 1)
            task = VisionTask.objects.get()
            self.assertEqual(task.status, 'FAILED')
            self.assertEqual(task.images.get(image_type='DEPTH').file.name, 'frame.png')
            from django.template.loader import render_to_string
            html = render_to_string('vision/task_detail.html', {'task': task})
            self.assertIn('ROI 已变化', html)

    def test_missing_or_invalid_recipe_still_captures_and_returns_ng(self):
        import tempfile
        from pathlib import Path
        import numpy as np
        from PIL import Image
        from django.test import override_settings
        from apps.vision.models import RackLocationRecipe, VisionTask

        disabled = RackLocationRecipe.objects.create(recipe_name='disabled-debug', enabled=False, layer_count=2)
        enabled = RackLocationRecipe.objects.create(recipe_name='bad-layer-debug', enabled=True, layer_count=2)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with override_settings(
                DATA_DIR=root, MEDIA_ROOT=root, MEDIA_URL='/media/',
                VISION_HISTORY_PACKAGE_DIR=root / '3d_SDK' / 'pic1',
            ):
                np.save(root / 'frame.npy', np.ones((8, 8, 3), dtype=np.float32) * 1000.0)
                Image.new('RGB', (8, 8), (10, 20, 30)).save(root / 'frame.png')
                Image.new('RGB', (8, 8), (40, 50, 60)).save(root / 'frame_image2d.png')
                payload = {
                    'pointcloud_token': 'frame.npy',
                    'pointcloud_preview_url': '/media/frame.png',
                    'raw_rgb_image_url': '/media/frame_image2d.png',
                    'image_width': 8,
                    'image_height': 8,
                }
                cases = [
                    ('none-recipe', None, 1, '未选择有效的 3D 定位配方'),
                    ('disabled-recipe', disabled.pk, 1, '不存在或已禁用'),
                    ('missing-id', 999999, 1, '不存在或已禁用'),
                    ('bad-layer', enabled.pk, 9, '当前层号超出配方范围'),
                ]
                for name, recipe_id, layer_no, expected in cases:
                    with self.subTest(case=name):
                        VisionTask.objects.all().delete()
                        notified = []
                        with patch('apps.vision.rack_location.Rack3DLocator.capture', return_value=payload) as capture:
                            result = capture_position(recipe_id, layer_no, on_captured=lambda: notified.append(True))
                        capture.assert_called_once()
                        self.assertEqual(notified, [True])
                        self.assertFalse(result['is_success'])
                        self.assertIn('3D 相机已完成拍照，判定 NG', result['error_message'])
                        self.assertIn(expected, result['error_message'])
                        task = VisionTask.objects.get()
                        self.assertEqual(task.status, 'FAILED')
                        self.assertIn(expected, task.error_message)
                        self.assertEqual(
                            set(task.images.values_list('image_type', flat=True)),
                            {'DEPTH', 'ORIGINAL', 'RESULT'},
                        )
