"""Verify clean deployment files and preserved recipe/calibration tables."""
import json
import sqlite3
import sys
from pathlib import Path
from package_halcon import RUNTIME_NAME, RUNTIME_FILES, runtime_source
from packaging_resources import is_visual_data, UI_ASSET_PATHS, RIVET_ASSET, HALCON_ASSET, FOAM_TEMPLATE_PATHS

root = Path(__file__).resolve().parents[1]
if str(root) not in sys.path:
    sys.path.insert(0, str(root))
import param_storage

release = Path(sys.argv[1]).resolve()
history = ('vision_visiontask', 'vision_visionimage', 'vision_racklocationresult',
           'vision_foaminspectionresult', 'vision_racklayermeasurement')
with sqlite3.connect(root / 'build/distributed_seed/preserved-baseline.sqlite3') as source:
    tables = [row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")
              if any(word in row[0] for word in ('recipe', 'calibration', 'measurementprofile', 'cameraconfig', 'plcvisiondefaults', 'robottrajectory'))]
    expected = {table: source.execute(f'SELECT * FROM "{table}" ORDER BY id').fetchall() for table in tables}
report = {}
for role in (('AGVControl',) if '--agv-only' in sys.argv else ('AGVControl', 'ExternalControl')):
    folder = release / role
    if role == 'AGVControl':
        assert (folder / '硬盘绑定与授权规则.md').read_bytes() == (root / 'docs/machine-licensing.md').read_bytes()
        for forbidden in param_storage.AGV_EXCLUDED_PACKAGE_FILES:
            assert not (folder / forbidden).exists(), f'AGV pure package must not bundle parameter file: {forbidden}'
        bundled_mfs = [str(p.relative_to(folder)) for p in folder.rglob('*.mfs') if p.is_file()]
        assert not bundled_mfs, f'AGV pure package must not bundle .mfs files: {bundled_mfs}'
    for relative in RUNTIME_FILES:
        assert (folder / RUNTIME_NAME / relative).read_bytes() == (runtime_source() / relative).read_bytes(), relative
    assert (folder / '使用包内HALCON启动.cmd').is_file()
    assert (folder / 'setup_halcon.ps1').read_bytes() == (root / 'tools/setup_halcon.ps1').read_bytes()
    if role == 'ExternalControl':
        mapping = root / 'build/distributed_seed/plc_db_mapping.json'
        source_mapping = (
            (param_storage.DEFAULT_PARAMS_DIR / 'plc_db_mapping.json')
            if (param_storage.DEFAULT_PARAMS_DIR / 'plc_db_mapping.json').is_file()
            else (root / 'plc_db_mapping.json')
        )
        if mapping.is_file():
            assert (folder / mapping.name).read_bytes() == mapping.read_bytes(), 'PLC mapping was not preserved'
            assert mapping.read_bytes() == source_mapping.read_bytes(), 'PLC mapping changed during build; rebuild the release'
        else:
            assert not (folder / 'plc_db_mapping.json').exists(), 'Unexpected PLC mapping'
    manifest = json.loads((folder / 'resource-manifest.json').read_text(encoding='utf-8'))
    allowed = {entry['path'] for entry in manifest['files']}
    expected_assets = set(UI_ASSET_PATHS) | {RIVET_ASSET, HALCON_ASSET} | {
        'media/' + name for name in FOAM_TEMPLATE_PATHS}
    assert allowed == expected_assets, 'Resource manifest differs from current runtime allowlist'
    assert not (folder / 'media/standard_masks').exists(), 'Retired foam assets must not ship'
    if role == 'ExternalControl':
        assert {p.relative_to(folder / '2d_SDK').suffix.lower() for p in (folder / '2d_SDK').rglob('*') if p.is_file()} <= {'.mfs'}, 'Unexpected 2D SDK resources'
    for relative in UI_ASSET_PATHS:
        target = folder / relative
        assert target.is_file(), relative
        assert target.read_bytes() == (root / 'static/devices/icons' / target.name).read_bytes(), relative
    files = [p for p in folder.rglob('*') if p.is_file()]
    unexpected = [str(p.relative_to(folder)) for p in files
                  if is_visual_data(p) and p.relative_to(folder).as_posix() not in allowed]
    assert not unexpected, unexpected
    if role == 'ExternalControl':
        with sqlite3.connect(folder / 'db.sqlite3') as db:
            counts = {table: db.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] for table in history}
            assert not any(counts.values()), counts
            for table, rows in expected.items():
                assert db.execute(f'SELECT * FROM "{table}" ORDER BY id').fetchall() == rows, table
            assert not db.execute('PRAGMA foreign_key_check').fetchall()
            assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        report[role] = dict(bytes=sum(p.stat().st_size for p in files), visual_history=counts,
                            template_assets=len(allowed - UI_ASSET_PATHS), ui_icons=len(UI_ASSET_PATHS), preserved_tables=tables,
                            plc_mapping_preserved=True)
    else:
        report[role] = dict(bytes=sum(p.stat().st_size for p in files), external_params_only=True,
                            template_assets=len(allowed - UI_ASSET_PATHS), ui_icons=len(UI_ASSET_PATHS))
(release / 'clean-release-audit.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
print(json.dumps(report, ensure_ascii=False, indent=2))
