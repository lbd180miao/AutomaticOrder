"""Verify current runtime code and continuous detection templates in both EXEs."""
import json
import marshal
import sys
import types
from pathlib import Path
from PyInstaller.archive.readers import CArchiveReader

ROOT = Path(__file__).resolve().parents[1]
release = Path(sys.argv[1]).resolve()


def signature(code):
    return (code.co_code, code.co_names, code.co_varnames,
            tuple(signature(value) if isinstance(value, types.CodeType) else value for value in code.co_consts))


report = {}
for role in (('AGVControl',) if '--agv-only' in sys.argv else ('AGVControl', 'ExternalControl')):
    folder = release / role
    executable_archive = CArchiveReader(str(folder / (role + '.exe')))
    role_script = 'frozen_agv_role' if role == 'AGVControl' else 'frozen_external_role'
    role_code = marshal.loads(executable_archive.extract(role_script))
    assert signature(role_code) == signature(compile((ROOT / 'tools' / (role_script + '.py')).read_text(), role_code.co_filename, 'exec'))
    archive = executable_archive.open_embedded_archive('PYZ.pyz')
    assert 'tools.issue_machine_license' not in archive.toc
    assert 'issue_machine_license' not in archive.toc
    assert not (folder / 'license-ed25519.pem').exists()
    modules = ('apps.vision.algorithms.foam_presence', 'apps.devices.operator_logs',
               'apps.vision.migrations.0044_foam_presence_label',
               'apps.vision.migrations.0045_all_layers_foam_presence',
               'AutomaticOrder.settings', 'camera_network', 'apps.rvc_camera.apps',
               'rvc_service.__main__', 'apps.mes.services', 'apps.mes.remote_client',
               'apps.mes.yfpo_soap_client', 'mes_gateway_project.gateway',
               'mes_gateway_project.mes_client', 'apps.mes.binding_service', 'apps.vision.recipe_utils',
               'apps.vision.history_cycle', 'apps.vision.rack_rivet_detection',
               'rvc_service.camera_controller', 'rvc_service.server',
               'apps.vision.rack_rivet', 'apps.vision.rack_rivet_rows', 'apps.vision.rack_cloud_roi', 'apps.vision.rack_robot_points',
               'apps.vision.rack_cloud_service', 'apps.vision.rack_location', 'apps.vision.rack_dual_point_views',
               'apps.vision.migrations.0031_dual_rack_vision_defaults', 'apps.vision.foam_selection', 'apps.vision.plc_defaults', 'apps.vision.views_foam_stream',
               'apps.vision.foam_trigger_video', 'apps.vision.foam_video_sessions', 'apps.vision.views', 'apps.vision.models', 'apps.vision.foam_live', 'apps.vision.foam_ng_log', 'apps.vision.algorithms.foam_stream',
               'apps.workflow.station_service', 'apps.workflow.plc_inputs', 'apps.devices.views',
               'apps.vision.recipe_readiness',
               'apps.devices.adapters.plc', 'apps.devices.plc_db100', 'apps.devices.plc_io',
               'apps.devices.health', 'apps.devices.heartbeat_status',
               'apps.devices.services', 'apps.workflow.listener', 'apps.devices.process_snapshot',
               'apps.devices.trajectory_recipe', 'apps.vision.rack_absolute', 'apps.mes.models',
               'apps.mes.migrations.0012_localbinding_recovery_codes', 'apps.devices.models', 'apps.devices.urls',
               'apps.devices.migrations.0006_robottrajectory',
               'apps.devices.inspection_events', 'apps.devices.plc_position_debug', 'deployment',
               'param_storage', 'machine_license', 'license_public_key')
    for module in modules:
        code = archive.extract(module)
        source = ROOT / (module.replace('.', '/') + '.py')
        assert signature(code) == signature(compile(source.read_text(encoding='utf-8'), code.co_filename, 'exec')), module
    for relative in ('static/devices/status.css', 'staticfiles/devices/status.css',
                     'staticfiles/devices/foam_live_status.js', 'staticfiles/vision/js/foam_stream.js',
                     'static/vision/js/rack_locator_workbench.js',
                     'staticfiles/vision/js/rack_locator_workbench.js', 'templates/vision/rack_locator_panel.html',
                     'static/vision/js/rack_dual_point.js', 'static/vision/js/rack_result_tables.js',
                     'staticfiles/vision/js/rivet_recipes.js', 'staticfiles/vision/js/rack_result_tables.js',
                     'staticfiles/vision/js/rack_dual_point.js', 'templates/vision/rack_dual_point_panel.html',
                     'static/vision/css/rivet_recipes.css', 'static/devices/foam_live_status.js', 'static/vision/js/foam_stream.js',
                     'static/devices/inspection_status.js', 'staticfiles/devices/inspection_status.js',
                     'static/devices/process_panel.js', 'staticfiles/devices/process_panel.js',
                     'static/vision/js/rivet_recipes.js', 'static/vision/foam_stream.css',
                     'templates/vision/recipe_management.html', 'templates/vision/foam_stream_workbench.html',
                     'templates/devices/settings.html', 'templates/devices/inspection_status.html', 'templates/devices/inspection_log.html',
                     'templates/devices/latest_inspections.html', 'templates/devices/status.html',
                     'templates/devices/plc_points.html', 'templates/devices/trajectory_recipe.html', 'static/devices/trajectory_recipe.js',
                     'staticfiles/devices/trajectory_recipe.js'):
        assert (folder / relative).read_bytes() == (ROOT / relative).read_bytes(), relative
    profile = folder / 'media/vision/foam_stream_templates/pic2/profile.json'
    for view in json.loads(profile.read_text(encoding='utf-8'))['views']:
        assert (profile.parent / view['image']).is_file(), view['image']
    assert not (folder / 'foam_ng.sqlite3').exists(), 'Development NG history must not ship'
    report[role] = {'current_modules_verified': list(modules), 'templates_verified': True}
(release / 'current-runtime-audit.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
print('PASS: both executables contain current continuous detection, NG logging and PLC runtime code.')
