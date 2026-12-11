"""Prepare reproducible, separate AGV and gateway deployment directories."""
import json
import secrets
import shutil
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import param_storage

STAGE = ROOT / 'build' / 'distributed_seed'
STAGE.mkdir(parents=True, exist_ok=True)
for suffix in ('', '-wal', '-shm'):
    (STAGE / f'db.sqlite3{suffix}').unlink(missing_ok=True)

PARAMS_DIR = param_storage.DEFAULT_PARAMS_DIR
SOURCE_DB = (PARAMS_DIR / 'db.sqlite3') if (PARAMS_DIR / 'db.sqlite3').is_file() else (ROOT / 'db.sqlite3')
with sqlite3.connect(SOURCE_DB) as source, sqlite3.connect(STAGE / 'db.sqlite3') as dest:
    source.backup(dest)
    dest.execute('PRAGMA journal_mode=DELETE')

spec = (ROOT / 'MyApp.spec').read_text(encoding='utf-8')
spec = spec.replace("('db.sqlite3', '.')", "('build/distributed_seed/db.sqlite3', '.')")
spec = spec.replace("name='MyApp'", "name='AGVControl'")
spec = spec.replace('bundle_visual_data = True', 'bundle_visual_data = False')
spec = spec.replace('    a.scripts,', "    [*a.scripts[:-1], ('frozen_agv_role', str(Path('tools/frozen_agv_role.py').resolve()), 'PYSOURCE'), a.scripts[-1]],")
spec = spec.replace('coll = COLLECT(', """external_exe = EXE(
    pyz,
    [*a.scripts[:-1], ('frozen_external_role', str(Path('tools/frozen_external_role.py').resolve()), 'PYSOURCE'), a.scripts[-1]],
    [], exclude_binaries=True, name='ExternalControl', debug=False,
    bootloader_ignore_signals=False, strip=False, upx=False, console=True,
    disable_windowed_traceback=False, contents_directory='.',
)
coll = COLLECT(""")
spec = spec.replace('    exe,\n', '    exe,\n    external_exe,\n')
(ROOT / 'AGVControl.spec').write_text(spec, encoding='utf-8')

# Reuse the workstation AGV parameter token first so rebuilding ExternalControl
# never breaks pairing with an existing AGV external parameter folder.
pairing = STAGE / 'pairing.json'
existing_token = param_storage.read_valid_token([
    PARAMS_DIR / 'agv_gateway.json',
    pairing,
    ROOT / 'agv_gateway.json',
])
if existing_token:
    pairing.write_text(json.dumps({'token': existing_token}), encoding='utf-8')
elif not pairing.exists():
    pairing.write_text(json.dumps({'token': secrets.token_urlsafe(36)}), encoding='utf-8')
token = json.loads(pairing.read_text(encoding='utf-8-sig'))['token']

agv_gateway_src = (PARAMS_DIR / 'agv_gateway.json') if (PARAMS_DIR / 'agv_gateway.json').is_file() else (ROOT / 'agv_gateway.json')
agv_gateway_defaults = {'gateway_url': 'http://192.168.3.10:8001', 'wait_seconds': 45}
if agv_gateway_src.is_file():
    try:
        loaded = json.loads(agv_gateway_src.read_text(encoding='utf-8-sig'))
        if isinstance(loaded, dict):
            if loaded.get('gateway_url'):
                agv_gateway_defaults['gateway_url'] = str(loaded['gateway_url']).strip()
            if loaded.get('wait_seconds') is not None:
                agv_gateway_defaults['wait_seconds'] = int(loaded['wait_seconds'])
    except (OSError, ValueError, TypeError):
        pass

(STAGE / 'agv_gateway.json').write_text(json.dumps({
    'gateway_url': agv_gateway_defaults['gateway_url'],
    'token': token,
    'wait_seconds': agv_gateway_defaults['wait_seconds'],
}, ensure_ascii=False, indent=2), encoding='utf-8')
(STAGE / 'gateway.json').write_text(json.dumps({
    'port': 8001, 'token': token,
    'mes_url': 'http://10.252.165.162/MESService/BaseService.svc?singleWsdl',
    'factory_code': '1060', 'prod_line_code': 'I004', 'mes_timeout': 20,
    'mes_authorization': '', 'mes_headers': {},
}, ensure_ascii=False, indent=2), encoding='utf-8')
print('Prepared database snapshot, independent build spec and paired configuration.')

# Only explicit parameter files are staged for ExternalControl and build smoke tests.
mapping = (PARAMS_DIR / 'plc_db_mapping.json') if (PARAMS_DIR / 'plc_db_mapping.json').is_file() else (ROOT / 'plc_db_mapping.json')
target_mapping = STAGE / mapping.name
if mapping.is_file():
    shutil.copy2(mapping, target_mapping)
else:
    target_mapping.unlink(missing_ok=True)

camera_net = (PARAMS_DIR / 'camera_network.json') if (PARAMS_DIR / 'camera_network.json').is_file() else (ROOT / 'camera_network.json')
if camera_net.is_file():
    shutil.copy2(camera_net, STAGE / 'camera_network.json')
else:
    (STAGE / 'camera_network.json').unlink(missing_ok=True)

rvc_src = (
    (PARAMS_DIR / 'rvc.json')
    if (PARAMS_DIR / 'rvc.json').is_file()
    else (ROOT / '3d_SDK' / 'rvc.json')
)
if rvc_src.is_file():
    shutil.copy2(rvc_src, STAGE / 'rvc.json')

for old_mfs in STAGE.glob('*.mfs'):
    old_mfs.unlink(missing_ok=True)
mfs_src = param_storage._find_mfs_in_dir(PARAMS_DIR) or param_storage._find_mfs_in_dir(ROOT / '2d_SDK')
if mfs_src is not None:
    shutil.copy2(mfs_src, STAGE / mfs_src.name)

env_src = (PARAMS_DIR / 'Env.json') if (PARAMS_DIR / 'Env.json').is_file() else (ROOT / 'Env.json')
if env_src.is_file():
    shutil.copy2(env_src, STAGE / 'Env.json')
