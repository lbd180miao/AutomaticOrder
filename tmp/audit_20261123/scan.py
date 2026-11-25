import ast
import pathlib
import subprocess
from collections import Counter

roots = ['apps', 'AutomaticOrder', 'rvc_service', 'mes_gateway_project', 'tools', 'tests', 'Hik_camera']
files = [p for root in roots for p in pathlib.Path(root).rglob('*.py')]
files += list(pathlib.Path('.').glob('*.py'))
errors = []
for path in files:
    try:
        ast.parse(path.read_text(encoding='utf-8-sig'), filename=str(path))
    except Exception as exc:
        errors.append((str(path), str(exc)))
print('Python files:', len(files), 'syntax errors:', errors)
js = list(pathlib.Path('static').rglob('*.js'))
for path in js:
    result = subprocess.run(['node', '--check', str(path)], capture_output=True, text=True)
    if result.returncode:
        print(path, result.stderr)
print('JavaScript files:', len(js))
log = pathlib.Path('tmp/audit_20261123/venv-tests.log')
if log.exists():
    content = log.read_text(encoding='utf-8-sig', errors='replace')
    lines = content.splitlines()
    print('Test failure modules:', Counter(line.split(' (')[-1].split('.')[0:3][-1] for line in lines if line.startswith(('ERROR:', 'FAIL:'))))
    print('Exception categories:', Counter(line.split(':')[0] for line in lines if 'Error:' in line and not line.startswith(' ')))
