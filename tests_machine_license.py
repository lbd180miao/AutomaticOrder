import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import machine_license as licensing

ROOT = Path(__file__).resolve().parent


class MachineLicenseTests(unittest.TestCase):
    def setUp(self):
        self.document = json.loads((ROOT / 'licenses/agv-machine-license.json').read_text())
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.path = self.directory / 'machine-license.json'
        self.path.write_text(json.dumps(self.document))

    def test_target_and_normalized_serial(self):
        with patch.object(licensing, 'read_disk_serials', return_value=['a428 b76d c106 0049']):
            self.assertEqual(licensing.check_agv_license(self.directory)['role'], 'agv')

    def test_wrong_disk_rejected(self):
        with patch.object(licensing, 'read_disk_serials', return_value=['WRONGDISK12345']):
            with self.assertRaisesRegex(licensing.LicenseError, '硬盘不匹配'):
                licensing.check_agv_license(self.directory)

    def test_modified_license_rejected(self):
        self.document['payload']['disk_sha256'] = licensing.disk_fingerprint('WRONGDISK12345')
        with self.assertRaisesRegex(licensing.LicenseError, '已被修改'):
            licensing.verify_document(self.document)

    def test_missing_and_malformed_license(self):
        for value in ('', 'null', '{}', '{'):
            self.path.write_text(value)
            with self.assertRaises(licensing.LicenseError):
                licensing.check_agv_license(self.directory)
        self.path.unlink()
        with self.assertRaises(licensing.LicenseError):
            licensing.check_agv_license(self.directory)

    def test_unreadable_hardware_fails_closed(self):
        with patch.object(licensing, 'read_disk_serials', side_effect=licensing.LicenseError('WMI')):
            with self.assertRaises(licensing.LicenseError):
                licensing.check_agv_license(self.directory)

    def test_external_does_not_read_hardware(self):
        with patch.object(sys, '_automatic_order_build_role', 'external', create=True), \
                patch.object(licensing, 'check_agv_license') as check:
            self.assertEqual(licensing.enforce_startup(), 'external')
            check.assert_not_called()

    def test_agv_uses_executable_directory_despite_data_env_and_rename(self):
        with patch.object(sys, '_automatic_order_build_role', 'agv', create=True), \
                patch.object(sys, 'executable', str(self.directory / 'ExternalControl.exe')), \
                patch.dict('os.environ', {'AUTOMATIC_ORDER_DATA_DIR': 'elsewhere'}), \
                patch.object(licensing, 'check_agv_license') as check:
            licensing.enforce_startup()
            check.assert_called_once_with(self.directory.resolve())

    def test_external_cannot_switch_to_agv_by_config(self):
        from deployment import configure
        (self.directory / 'deployment.json').write_text('{"role":"agv"}')
        with patch.object(sys, '_automatic_order_build_role', 'external', create=True):
            with self.assertRaisesRegex(ValueError, 'must be external'):
                configure(self.directory, executable=self.directory / 'AGVControl.exe')

    def test_license_runs_before_workers_or_server(self):
        import run
        for args in ([], ['--hik-capture'], ['--rvc-service'], ['--check-license']):
            with patch.object(licensing, 'enforce_startup', side_effect=licensing.LicenseError('blocked')):
                with self.assertRaisesRegex(licensing.LicenseError, 'blocked'):
                    run.main(args)
