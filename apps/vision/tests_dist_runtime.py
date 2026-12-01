"""Regression checks for source/frozen runtime and missing depth data."""
import importlib.util
import os
from pathlib import Path
import runpy
import sys
import tempfile
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from django.test import SimpleTestCase, override_settings

from .rack_location import RackLocationService
from .models import RackLocationRecipe

ROOT = Path(__file__).resolve().parents[2]


class DistRuntimeTests(SimpleTestCase):
    def test_numpy_algorithm_does_not_import_open3d(self):
        result = subprocess.run([sys.executable, '-c',
            'import sys; import apps.vision.rack_cloud_match; assert "open3d" not in sys.modules'],
            cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)


    def test_frozen_data_is_outside_bundle_and_cwd(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(sys, 'frozen', True, create=True), \
                patch.object(sys, 'executable', str(ROOT / 'deployment' / 'app.exe')):
            config = runpy.run_path(str(ROOT / 'AutomaticOrder' / 'settings.py'))
        self.assertEqual(config['MEDIA_ROOT'], ROOT / 'deployment' / 'media')
        self.assertEqual(config['DATABASES']['default']['NAME'], ROOT / 'deployment' / 'db.sqlite3')
        self.assertTrue(config['PLC_LISTENER_AUTO_START'])

    def test_explicit_data_directory(self):
        with patch.dict(os.environ, {'AUTOMATIC_ORDER_DATA_DIR': str(ROOT / 'persistent')}, clear=True):
            config = runpy.run_path(str(ROOT / 'AutomaticOrder' / 'settings.py'))
        self.assertEqual(config['MEDIA_ROOT'], ROOT / 'persistent' / 'media')
        self.assertTrue(config['PLC_LISTENER_AUTO_START'])

    def test_camera_dispatch_does_not_initialize_django(self):
        spec = importlib.util.spec_from_file_location('runtime_entry', ROOT / 'run.py')
        entry = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(entry)
        camera = SimpleNamespace(main=lambda argv: argv)
        with patch.dict(sys.modules, {'rvc_service.__main__': camera}), patch('django.setup') as setup:
            self.assertEqual(entry.main(['--rvc-service', '--port', '8123']), ['--port', '8123'])
            setup.assert_not_called()
        self.assertEqual(entry.positive_threads('8'), 8)
        with self.assertRaises(Exception):
            entry.positive_threads('0')

    @override_settings(MES_GATEWAY_ENABLED=False)
    def test_server_binds_before_starting_plc(self):
        import run
        events = []
        server = Mock(effective_host='127.0.0.1', effective_port=8120)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ), patch('django.setup'), \
                patch('django.core.wsgi.get_wsgi_application', return_value='wsgi'), \
                patch('apps.vision.history_retention.run_startup_cleanup'), \
                patch('apps.vision.history_cycle.start_history_timer'), \
                patch('apps.vision.history_cycle.stop_history_timer'), \
                patch('apps.vision.archive_queue.start_worker'), \
                patch('apps.vision.archive_queue.stop_worker'), \
                patch('apps.vision.foam_live.start_automatic'), \
                patch('apps.devices.health.start_monitor'), \
                patch('waitress.create_server', side_effect=lambda **_: server) as bind, \
                patch('startup_migrations.apply_pending_migrations', side_effect=lambda: events.append('migrate')), \
                patch('apps.workflow.listener.start_listener', side_effect=lambda: events.append('start')) as start, \
                patch('apps.workflow.listener.stop_listener') as stop:
            def bind_server(*args, **kwargs):
                events.append('bind')
                return server

            bind.side_effect = bind_server
            entry_args = ['--threads', '12', '--port', '8120', '--data-dir', directory, '--no-browser']
            run.main(entry_args)
            bind.assert_called_once_with('wsgi', host='127.0.0.1', port=8120, threads=12)
            self.assertEqual(events, ['migrate', 'bind', 'start'])
            server.run.assert_called_once()
            server.close.assert_called_once()
            stop.assert_called_once()
            start.reset_mock()
            bind.side_effect = OSError('port already in use')
            with self.assertRaisesRegex(OSError, 'port already in use'):
                run.main(entry_args)
            start.assert_not_called()


    def test_pointcloud_loader_rejects_escape(self):
        with override_settings(MEDIA_ROOT=ROOT / 'media'):
            with self.assertRaisesRegex(ValueError, '路径不在'):
                RackLocationService._load_workbench_pointcloud(None, '../outside.npy')
