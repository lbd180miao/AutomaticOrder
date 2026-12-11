"""Run release regressions without reading or modifying workstation data."""
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TESTS = [
    'apps.devices.tests_camera_network', 'apps.devices.tests_plc_points_settings',
    'apps.vision.tests_foam_trigger_video', 'apps.vision.tests_foam_stream',
    'apps.vision.tests_foam_presence',
    'apps.vision.tests_foam_plc', 'apps.vision.tests_dual_defaults',
    'apps.vision.tests_visual_recipe_color', 'apps.vision.tests_rack_rivet',
    'apps.vision.tests_rivet_divider', 'apps.vision.tests_rivet_rows', 'apps.vision.tests_rivet_annular',
    'apps.workflow.tests_dual_rack', 'apps.workflow.tests_async_position',
    'apps.devices.tests_four_layer_local',
    'apps.devices.tests_trajectory_recipe', 'apps.mes.tests_binding_integrity',
    'apps.devices.tests_process_snapshot',
    'apps.devices.tests_plc_readonly',
    'apps.devices.tests_heartbeat_status',
]


def main(release=None):
    with TemporaryDirectory(prefix='packaging-tests-') as directory:
        os.environ.update(
            DJANGO_SETTINGS_MODULE='AutomaticOrder.settings',
            AUTOMATIC_ORDER_DATA_DIR=directory,
            DJANGO_DATABASE_PATH=str(Path(directory) / 'db.sqlite3'),
            DJANGO_MEDIA_ROOT=str(Path(directory) / 'media'),
            PLC_LISTENER_AUTO_START='false', FOAM_STREAM_AUTO_START='false',
            RVC_CAMERA_AUTO_START='false', DM_CAMERA_AUTO_CONNECT='false',
        )
        import django
        django.setup()
        if release is not None:
            import importlib
            from PyInstaller.archive.readers import CArchiveReader
            archive = CArchiveReader(str(Path(release) / 'AGVControl/AGVControl.exe')).open_embedded_archive('PYZ.pyz')
            for name in (
                'apps.vision.rack_cloud_roi', 'apps.vision.rack_rivet_rows',
                'apps.vision.rack_rivet', 'apps.vision.rack_robot_points',
                'apps.vision.rack_cloud_service', 'apps.devices.plc_position_debug',
                'apps.vision.plc_defaults', 'apps.vision.foam_selection',
                'apps.workflow.plc_inputs', 'apps.workflow.station_service',
                'apps.vision.rack_dual_point_views', 'apps.vision.recipe_readiness',
                'apps.vision.rack_absolute', 'apps.devices.trajectory_recipe',
                'apps.mes.binding_service', 'apps.devices.process_snapshot',
            ):
                exec(archive.extract(name), importlib.import_module(name).__dict__)
        from django.test.runner import DiscoverRunner
        from django.test import override_settings
        from django.db import connections
        try:
            with override_settings(
                VISION_HISTORY_PACKAGE_DIR=Path(directory) / 'history_3d',
                VISION_VIDEO_2D_DIR=Path(directory) / 'video_2d',
                OFFLINE_DATA_PACKAGE_DIR=Path(directory) / 'offline',
            ):
                return bool(DiscoverRunner(interactive=False, verbosity=1).run_tests(TESTS))
        finally:
            connections.close_all()


if __name__ == '__main__':
    raise SystemExit(main())
