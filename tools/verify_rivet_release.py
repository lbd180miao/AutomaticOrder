"""Exercise packaged rivet/default-routing bytecode without camera, PLC or MES I/O."""
import os,sys,importlib
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
os.environ.setdefault('DJANGO_SETTINGS_MODULE','AutomaticOrder.settings')
os.environ.update(PLC_LISTENER_AUTO_START='false',FOAM_STREAM_AUTO_START='false',RVC_CAMERA_AUTO_START='false')
import django
django.setup()
from PyInstaller.archive.readers import CArchiveReader
from django.test.runner import DiscoverRunner
release=Path(sys.argv[1]).resolve()
archive=CArchiveReader(str(release/'AGVControl'/'AGVControl.exe')).open_embedded_archive('PYZ.pyz')
for name in ('apps.vision.rack_cloud_roi','apps.vision.rack_rivet','apps.vision.rack_robot_points',
             'apps.vision.rack_cloud_service','apps.devices.plc_position_debug','apps.vision.plc_defaults',
             'apps.vision.foam_selection','apps.workflow.plc_inputs','apps.workflow.station_service',
             'apps.vision.rack_dual_point_views', 'apps.vision.recipe_readiness'):
    exec(archive.extract(name),importlib.import_module(name).__dict__)
failed=DiscoverRunner(interactive=False,verbosity=1).run_tests([
    'apps.vision.tests_dual_defaults','apps.vision.tests_visual_recipe_color','apps.vision.tests_rack_rivet',
    'apps.workflow.tests_dual_rack','apps.workflow.tests_async_position',
    'apps.devices.tests_four_layer_local'])
print('Packaged regression failures:',failed)
raise SystemExit(bool(failed))
