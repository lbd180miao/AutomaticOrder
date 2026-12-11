"""Export a clean AGV parameter folder (default: D:/上位机视觉记录/参数).

Copies and cleans the SQLite database (removing transient visual history and
PLC logs while preserving all recipes, calibrations, trajectories, PLC device
records and MES mappings) together with all standalone camera/PLC/gateway
parameter files into one self-contained directory ready to run locally or copy
to an AGV machine.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import secrets
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from camera_network import DEFAULTS as CAMERA_DEFAULTS, load as load_camera_network, validate as validate_camera_network
import param_storage

TRANSIENT_TABLES = (
    'vision_visionarchivejob',
    'vision_visionimage',
    'vision_racklocationresult',
    'vision_foaminspectionresult',
    'vision_visiontask',
    'vision_racklayermeasurement',
    'workflow_stationcycle',
    'devices_plclistenerlog',
    'devices_plclogwindow',
    'devices_devicesignalrecord',
)

PRESERVED_SUMMARY_TABLES = (
    'devices_device',
    'devices_robottrajectory',
    'mes_pkgtypemapping',
    'vision_hand_eye_calibration',
    'vision_racklocationrecipe',
    'vision_plcvisiondefaults',
    'vision_visionrecipe',
    'vision_calibrationprofile',
    'production_rackrecipe',
)

MANAGED_PARAM_NAMES = (
    'db.sqlite3',
    'plc_db_mapping.json',
    'camera_network.json',
    'agv_gateway.json',
    'rvc.json',
    'Env.json',
)


def _backup_and_clean_db(source_db: Path, target_db: Path, *, clean_history: bool = True) -> dict[str, int]:
    if not source_db.is_file() or source_db.stat().st_size == 0:
        raise FileNotFoundError(f'源数据库不存在或为空：{source_db}')
    for suffix in ('', '-wal', '-shm', '-journal'):
        (target_db.parent / (target_db.name + suffix)).unlink(missing_ok=True)
    with closing(sqlite3.connect(str(source_db))) as src, closing(sqlite3.connect(str(target_db))) as dest:
        src.backup(dest)
    with closing(sqlite3.connect(str(target_db))) as db:
        db.execute('PRAGMA foreign_keys=ON')
        existing = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        removed: dict[str, int] = {}
        if clean_history:
            for table in TRANSIENT_TABLES:
                if table in existing:
                    count = db.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                    db.execute(f'DELETE FROM "{table}"')
                    removed[table] = int(count)
            db.commit()
            db.execute('PRAGMA temp_store=MEMORY')
            db.execute('VACUUM')
        fk_errors = db.execute('PRAGMA foreign_key_check').fetchall()
        if fk_errors:
            raise RuntimeError(f'导出数据库存在外键完整性错误：{fk_errors[:5]}')
        integrity = db.execute('PRAGMA integrity_check').fetchone()[0]
        if integrity != 'ok':
            raise RuntimeError(f'导出数据库完整性校验失败：{integrity}')
        db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        db.execute('PRAGMA journal_mode=DELETE')
        preserved = {
            table: int(db.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
            for table in PRESERVED_SUMMARY_TABLES
            if table in existing
        }
    for suffix in ('-wal', '-shm', '-journal'):
        (target_db.parent / (target_db.name + suffix)).unlink(missing_ok=True)
    return {'removed': removed, 'preserved': preserved}


def _pick_first_file(*candidates: Path | None) -> Path | None:
    for candidate in candidates:
        if candidate is not None and candidate.is_file():
            return candidate
    return None


def _build_agv_gateway_config(source_dir: Path) -> dict:
    existing_cfg = {}
    for candidate in (
        source_dir / 'agv_gateway.json',
        ROOT / 'build' / 'distributed_seed' / 'agv_gateway.json',
        ROOT / 'agv_gateway.json',
    ):
        if candidate.is_file():
            try:
                loaded = json.loads(candidate.read_text(encoding='utf-8-sig'))
                if isinstance(loaded, dict):
                    existing_cfg = loaded
                    break
            except (OSError, ValueError):
                pass
    token = param_storage.read_valid_token([
        source_dir / 'agv_gateway.json',
        ROOT / 'build' / 'distributed_seed' / 'pairing.json',
        ROOT / 'build' / 'distributed_seed' / 'agv_gateway.json',
        ROOT / 'agv_gateway.json',
    ]) or secrets.token_urlsafe(36)
    gateway_url = str(existing_cfg.get('gateway_url') or 'http://192.168.3.10:8001').strip()
    wait_seconds = existing_cfg.get('wait_seconds', 45)
    try:
        wait_seconds = int(wait_seconds)
    except (TypeError, ValueError):
        wait_seconds = 45
    return {
        'gateway_url': gateway_url,
        'token': token,
        'wait_seconds': wait_seconds,
    }


def _build_camera_network_config(source_dir: Path) -> dict:
    for folder in (source_dir, ROOT):
        loaded = load_camera_network(folder)
        if loaded:
            return loaded
    return validate_camera_network(CAMERA_DEFAULTS)


def export_agv_params(
    *,
    source_dir: Path | None = None,
    output_dir: Path = param_storage.DEFAULT_PARAMS_DIR,
    clean_history: bool = True,
    force: bool = False,
) -> dict:
    output = Path(output_dir).resolve()
    if source_dir is None:
        if (
            (param_storage.DEFAULT_PARAMS_DIR / 'db.sqlite3').is_file()
            and not param_storage._same_path(output, param_storage.DEFAULT_PARAMS_DIR)
        ):
            source = param_storage.DEFAULT_PARAMS_DIR.resolve()
        else:
            source = ROOT.resolve()
    else:
        source = Path(source_dir).resolve()

    if output.exists() and not force:
        existing_files = [
            name for name in MANAGED_PARAM_NAMES if (output / name).exists()
        ] + [p.name for p in output.glob('*.mfs') if p.is_file()]
        if existing_files:
            raise FileExistsError(
                f'目标参数目录 {output} 已存在参数文件（{", ".join(existing_files)}）。\n'
                f'为防止覆盖现场参数，默认拒绝写入；如确认要覆盖请加 --force，或改用新的 --output 目录。'
            )

    source_db = source / 'db.sqlite3'
    source_plc = _pick_first_file(source / 'plc_db_mapping.json', ROOT / 'plc_db_mapping.json')
    source_rvc = _pick_first_file(
        source / 'rvc.json',
        source / '3d_SDK' / 'rvc.json',
        ROOT / '3d_SDK' / 'rvc.json',
    )
    source_mfs = (
        param_storage._find_mfs_in_dir(source)
        or param_storage._find_mfs_in_dir(source / '2d_SDK')
        or param_storage._find_mfs_in_dir(ROOT / '2d_SDK')
    )
    source_env = _pick_first_file(source / 'Env.json', ROOT / 'Env.json')

    if source_plc is None:
        raise FileNotFoundError('未找到 plc_db_mapping.json')
    if source_rvc is None:
        raise FileNotFoundError('未找到 rvc.json（3d_SDK/rvc.json）')
    if source_mfs is None:
        raise FileNotFoundError('未找到 2D 相机 .mfs 参数文件（2d_SDK/*.mfs）')
    if source_env is None:
        raise FileNotFoundError('未找到 Env.json')

    with tempfile.TemporaryDirectory(prefix='agv-params-stage-') as tmp:
        stage = Path(tmp)
        db_report = _backup_and_clean_db(source_db, stage / 'db.sqlite3', clean_history=clean_history)
        shutil.copy2(source_plc, stage / 'plc_db_mapping.json')
        (stage / 'camera_network.json').write_text(
            json.dumps(_build_camera_network_config(source), ensure_ascii=False, indent=2) + '\n',
            encoding='utf-8',
        )
        (stage / 'agv_gateway.json').write_text(
            json.dumps(_build_agv_gateway_config(source), ensure_ascii=False, indent=2) + '\n',
            encoding='utf-8',
        )
        shutil.copy2(source_rvc, stage / 'rvc.json')
        shutil.copy2(source_mfs, stage / source_mfs.name)
        shutil.copy2(source_env, stage / 'Env.json')

        # Validate staged directory against AGV startup contract before publishing.
        param_storage.validate_agv_params_dir(stage)

        output.mkdir(parents=True, exist_ok=True)
        for suffix in ('-wal', '-shm', '-journal'):
            (output / f'db.sqlite3{suffix}').unlink(missing_ok=True)
        written = []
        for item in sorted(stage.iterdir()):
            target = output / item.name
            shutil.copy2(item, target)
            written.append({'name': item.name, 'bytes': target.stat().st_size})

    param_storage.validate_agv_params_dir(output)
    return {
        'source': str(source),
        'output': str(output),
        'clean_history': clean_history,
        'files': written,
        **db_report,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='导出干净的 AGV 外置参数目录')
    parser.add_argument('--source', type=Path, default=None, help='源目录（默认优先现有外置参数目录或项目根目录）')
    parser.add_argument('--output', type=Path, default=param_storage.DEFAULT_PARAMS_DIR,
                        help=f'目标参数目录（默认 {param_storage.DEFAULT_PARAMS_DIR}）')
    parser.add_argument('--keep-history', action='store_true', help='保留历史视觉任务和日志，不清理')
    parser.add_argument('--force', action='store_true', help='允许覆盖目标目录中已有参数文件')
    args = parser.parse_args(argv)
    report = export_agv_params(
        source_dir=args.source,
        output_dir=args.output,
        clean_history=not args.keep_history,
        force=args.force,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
