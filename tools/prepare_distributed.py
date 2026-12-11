"""Prepare reproducible, separate AGV and gateway deployment directories."""
import json
import secrets
import shutil
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STAGE = ROOT / 'build' / 'distributed_seed'
STAGE.mkdir(parents=True, exist_ok=True)
for suffix in ('', '-wal', '-shm'):
    (STAGE / f'db.sqlite3{suffix}').unlink(missing_ok=True)
with sqlite3.connect(ROOT / 'db.sqlite3') as source, sqlite3.connect(STAGE / 'db.sqlite3') as dest:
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

# Both releases receive the same random pairing secret; never print it.
pairing = STAGE / 'pairing.json'
if not pairing.exists():
    pairing.write_text(json.dumps({'token': secrets.token_urlsafe(36)}), encoding='utf-8')
token = json.loads(pairing.read_text())['token']
(STAGE / 'agv_gateway.json').write_text(json.dumps({
    'gateway_url': 'http://192.168.3.10:8001', 'token': token, 'wait_seconds': 45,
}, ensure_ascii=False, indent=2), encoding='utf-8')
(STAGE / 'gateway.json').write_text(json.dumps({
    'port': 8001, 'token': token,
    'mes_url': 'http://10.252.165.162/MESService/BaseService.svc?singleWsdl',
    'factory_code': '1060', 'prod_line_code': 'I004', 'mes_timeout': 20,
    'mes_authorization': '', 'mes_headers': {},
}, ensure_ascii=False, indent=2), encoding='utf-8')
print('Prepared database snapshot, independent build spec and paired configuration.')

# Only this explicit configuration file is added, never the entire data folder.
mapping = ROOT / 'plc_db_mapping.json'
target_mapping = STAGE / mapping.name
if mapping.is_file():
    shutil.copy2(mapping, target_mapping)
else:
    target_mapping.unlink(missing_ok=True)
