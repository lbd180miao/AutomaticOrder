"""Start frozen roles with isolated data, disabled cameras and loopback-only endpoints."""
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import uuid
import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from camera_network import DEFAULTS as CAMERA_DEFAULTS
release = Path(sys.argv[1]).resolve()
scratch = ROOT / 'build' / ('release-pages-' + uuid.uuid4().hex[:8])
scratch.mkdir()


def port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


report = {}
for role in (('AGVControl',) if '--agv-only' in sys.argv else ('AGVControl', 'ExternalControl')):
    folder = release / role
    data = scratch / role
    data.mkdir()
    seed = ROOT / 'build/distributed_seed'
    if role == 'AGVControl':
        # AGV is a pure program package; verify it reads external params without
        # needing deployment.json inside the parameter directory.
        for name in ('db.sqlite3', 'plc_db_mapping.json', 'agv_gateway.json', 'rvc.json', 'Env.json'):
            shutil.copy2(seed / name, data / name)
        if (seed / 'camera_network.json').is_file():
            shutil.copy2(seed / 'camera_network.json', data / 'camera_network.json')
        for mfs_file in seed.glob('*.mfs'):
            shutil.copy2(mfs_file, data / mfs_file.name)
    else:
        for name in ('db.sqlite3', 'deployment.json', 'agv_gateway.json'):
            shutil.copy2(folder / name, data / name)
        if (folder / 'plc_db_mapping.json').is_file():
            shutil.copy2(folder / 'plc_db_mapping.json', data / 'plc_db_mapping.json')
    cfg = json.loads((data / 'agv_gateway.json').read_text())
    cfg['gateway_url'] = f'http://127.0.0.1:{port()}'
    (data / 'agv_gateway.json').write_text(json.dumps(cfg))
    if role == 'ExternalControl':
        cfg = json.loads((folder / 'gateway.json').read_text())
        cfg.update(port=port(), mes_url='http://127.0.0.1:1/MES')
        (data / 'gateway.json').write_text(json.dumps(cfg))
    db = sqlite3.connect(data / 'db.sqlite3')
    with db:
        db.execute('UPDATE devices_device SET enabled=0, address=?', ('127.0.0.1',))
        for table in ('vision_plcvisiondefaults', 'vision_racklocationrecipe'):
            db.execute(f'UPDATE {table} SET log_dir=?, history_3d_dir=?, video_2d_dir=?',
                       tuple(str(data / name) for name in ('logs', 'history_3d', 'video_2d')))
    db.close()
    env = dict(os.environ, AUTOMATIC_ORDER_REGISTER_STARTUP='false', RVC_CAMERA_AUTO_START='false',
               DM_CAMERA_AUTO_CONNECT='false', FOAM_STREAM_AUTO_START='false', OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1')
    for key in ('DJANGO_DATABASE_PATH', 'AUTOMATIC_ORDER_DATA_DIR', 'DJANGO_MEDIA_ROOT'):
        env.pop(key, None)
    web = port()
    if role == 'AGVControl':
        # Verify missing external parameter folder fails fast without creating an empty DB.
        missing_dir = scratch / 'missing-agv-params'
        missing_check = subprocess.run(
            [str(folder / 'AGVControl.exe'), '--data-dir', str(missing_dir), '--no-browser'],
            env=env, cwd=folder, capture_output=True, text=True, encoding='utf-8', errors='replace',
            timeout=30, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        assert missing_check.returncode != 0, 'AGV must reject missing parameter directory'
        assert not (missing_dir / 'db.sqlite3').exists(), 'AGV must not create an empty db.sqlite3'
    with (data / 'console.log').open('wb') as log, requests.Session() as http:
        http.trust_env = False
        proc = subprocess.Popen([str(folder / (role + '.exe')), '--data-dir', str(data), '--port', str(web), '--no-browser'],
                                env=env, cwd=data, stdout=log, stderr=subprocess.STDOUT,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            base = f'http://127.0.0.1:{web}'
            deadline = time.monotonic() + 50
            while time.monotonic() < deadline:
                assert proc.poll() is None, f'{role} exited: {data}'
                try:
                    response = http.get(base + '/devices/status/', timeout=2)
                    if response.status_code == 200:
                        break
                except requests.RequestException:
                    pass
                time.sleep(.5)
            else:
                raise RuntimeError(f'{role} startup failed: {data}')
            mes_page = http.get(base + '/mes/records/', timeout=5)
            assert mes_page.status_code == 200 and 'MES 接口测试' in mes_page.text
            home = http.get(base + '/', timeout=5, allow_redirects=False)
            if role == 'ExternalControl':
                assert home.headers['Location'] == '/mes/records/'
                for forbidden in ('本地绑定数据', 'binding-dialog', 'mes/records.js', 'aria-label="设备设置"', '>视觉</a>', '>检测</a>'):
                    assert forbidden not in mes_page.text, forbidden
                assert 'mes/manual_interfaces.js' in mes_page.text
            else:
                assert '本地绑定数据' in mes_page.text
            if role == 'ExternalControl':
                assert mes_page.headers['X-AutomaticOrder-UI'] == 'external-mes-only-v2'
                assert 'no-store' in mes_page.headers['Cache-Control']
                for old_path in ('/devices/status/', '/devices/settings/', '/vision/recipes/', '/vision/rack-locator/', '/devices/robot-trajectory-recipe/'):
                    redirected = http.get(base + old_path, timeout=5, allow_redirects=False)
                    assert redirected.status_code == 302 and redirected.headers['Location'] == '/mes/records/', old_path
                manual_js = http.get(base + '/static/mes/manual_interfaces.js', timeout=5)
                assert manual_js.status_code == 200 and 'mes-api-form' in manual_js.text
                report[role] = {'mes_only_ui': True, 'no_local_database_ui': True, 'old_pages_redirect': True, 'no_store': True}
                print('PASS frozen MES-only pages:', role, flush=True)
                continue
            assert 'device-foam-live' in response.text
            points_page = http.get(base + '/devices/plc-points/', timeout=5)
            assert points_page.status_code == 200
            assert 'data-point-address="scan_complete"' in points_page.text
            assert 'data-point-address="position_trigger"' in points_page.text
            assert 'data-point="foam_trigger"' not in response.text
            settings_page = http.get(base + '/devices/settings/', timeout=5)
            assert settings_page.status_code == 200
            assert 'id="plc-points-section"' in settings_page.text
            assert 'href="/devices/plc-points/"' in settings_page.text
            assert CAMERA_DEFAULTS['rvc_ip'] in settings_page.text and CAMERA_DEFAULTS['hik_ip'] in settings_page.text
            trajectory_page = http.get(base + '/devices/robot-trajectory-recipe/', timeout=5)
            assert trajectory_page.status_code == 200
            assert all(f'id="{name}"' in trajectory_page.text
                       for name in ('rack-layers', 'rack-rows', 'rack-recipes'))
            trajectory_js = http.get(base + '/static/devices/trajectory_recipe.js', timeout=5)
            assert trajectory_js.status_code == 200 and 'rows_bottom_up' in trajectory_js.text
            live = http.get(base + '/vision/api/foam/stream/live/', timeout=5).json()
            assert live['success'] and not live['running'], live
            foam_page = http.get(base + '/vision/foam-inspector/', timeout=5)
            assert foam_page.status_code == 200 and 'id="fs-recipe"' in foam_page.text
            recipes = http.get(base + '/vision/api/vision/3d/recipes/', timeout=5).json()
            assert recipes['success'] and all(r['foam_color'] in ('gray','white') for r in recipes['recipes'])
            config = http.get(base + '/vision/api/foam/stream/config/', timeout=5).json()
            assert config['success'] and 'recipes' in config and not config['auto_start']
            recipe_page = http.get(base + '/vision/recipes/', timeout=5)
            assert recipe_page.status_code == 200
            assert 'id="rp-auto-selection"' in recipe_page.text
            defaults = http.get(base + '/vision/api/recipes/plc-defaults/', timeout=5).json()
            assert defaults['success'] and 'rack_recipe_2_id' in defaults and 'active_rack_slot' in defaults
            enabled = [r for r in recipes['recipes'] if r['enabled']]
            assert enabled, 'Need an enabled seed recipe to verify independent default persistence'
            headers = {'X-CSRFToken': http.cookies.get('csrftoken', ''), 'Referer': base + '/vision/recipes/'}
            chosen = [enabled[0]['id'], enabled[-1]['id']]
            for slot, recipe_id in enumerate(chosen, 1):
                saved = http.post(base + '/vision/api/recipes/plc-defaults/',
                                  json={'kind':'rack', 'rack_slot':slot, 'recipe_id':recipe_id},
                                  headers=headers, timeout=5)
                assert saved.status_code == 200 and saved.json()['success'], saved.text[:300]
            saved = http.get(base + '/vision/api/recipes/plc-defaults/', timeout=5).json()
            assert [saved['rack_recipe_id'], saved['rack_recipe_2_id']] == chosen
            for recipe in enabled:
                if recipe['layer_count'] != 4:
                    continue
                for slot in (1, 2):
                    saved = http.post(base + '/vision/api/recipes/plc-defaults/',
                                      json={'kind':'rack', 'rack_slot':slot, 'recipe_id':recipe['id']},
                                      headers=headers, timeout=5)
                    assert saved.status_code == 200 and saved.json()['success'], saved.text[:300]
                saved = http.get(base + '/vision/api/recipes/plc-defaults/', timeout=5).json()
                assert [saved['rack_recipe_id'], saved['rack_recipe_2_id']] == [recipe['id']] * 2

            workbench = http.get(base + '/vision/rack-locator/', timeout=5)
            assert workbench.status_code == 200
            for control in ('dp-panel', 'dp-divider-enabled', 'dp-divider-slot', 'dp-canvas'):
                assert f'id="{control}"' in workbench.text, control
            invalid = http.get(base + '/vision/api/vision/3d/recipes/?layer_no=bad', timeout=5)
            assert invalid.status_code == 400 and not invalid.json()['success']
            js = http.get(base + '/static/devices/foam_live_status.js', timeout=5)
            assert js.status_code == 200 and 'processing_error' in js.text
            wb_js = http.get(base + '/static/vision/js/rack_locator_workbench.js', timeout=5)
            assert wb_js.status_code == 200 and 'releaseManualDebugOnLeave' in wb_js.text
            hb_js = http.get(base + '/static/devices/inspection_status.js', timeout=5)
            assert hb_js.status_code == 200 and 'data-heartbeat-resume' in hb_js.text and 'position_trigger' in hb_js.text
            fs_js = http.get(base + '/static/vision/js/foam_stream.js', timeout=5)
            assert fs_js.status_code == 200 and 'showPendingUi' in fs_js.text
            assert http.get(base + '/devices/status/?section=log', timeout=5).status_code == 200
            report[role] = {'page':200, 'live_api':True, 'camera_disabled':True, 'current_js':True,
                            'scan_complete_ui':True, 'dual_defaults_save_reload':True, 'four_layer_ui':True}
            print('PASS frozen pages:', role, flush=True)
        finally:
            proc.terminate()
            try:
                proc.wait(15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(5)
(release / 'pages-smoke-audit.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
