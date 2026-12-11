"""Unified external parameter and runtime data storage paths.

AGV deployments (and normal source runs) store all mutable parameters in
``D:/上位机视觉记录/参数`` and runtime queues/locks/caches in
``D:/上位机视觉记录/运行数据``, keeping the packaged AGV program directory
parameter-free so software updates never overwrite field parameters.

ExternalControl deployments keep their existing adjacent-directory layout.
Explicit ``--data-dir`` / ``AUTOMATIC_ORDER_DATA_DIR`` overrides and automated
test runs remain isolated from the workstation parameter directory.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

DEFAULT_PARAMS_DIR = Path('D:/上位机视觉记录/参数')
DEFAULT_RUNTIME_DIR = Path('D:/上位机视觉记录/运行数据')
DEFAULT_HIK_MFS_NAME = 'MV-CS200-10GM_DA1512004.mfs'
DEFAULT_HIK_SDK_LIB_DIR = 'C:/Program Files (x86)/Common Files/MVS/Runtime/Win64_x64'

AGV_EXCLUDED_PACKAGE_FILES = (
    'db.sqlite3',
    'db.sqlite3-wal',
    'db.sqlite3-shm',
    'db.sqlite3-journal',
    'plc_db_mapping.json',
    'camera_network.json',
    'agv_gateway.json',
    'gateway.json',
    'Env.json',
    'rvc.json',
    '3d_SDK/rvc.json',
)


def _same_path(left: Path, right: Path) -> bool:
    try:
        a = os.path.normcase(os.path.abspath(str(left)))
        b = os.path.normcase(os.path.abspath(str(right)))
        return a == b
    except OSError:
        return False


def build_role(executable: Path | str | None = None) -> str | None:
    role = getattr(sys, '_automatic_order_build_role', None)
    if role in ('agv', 'external'):
        return role
    candidate = Path(executable) if executable is not None else (
        Path(sys.executable) if getattr(sys, 'frozen', False) else None
    )
    if candidate is not None:
        return {'agvcontrol': 'agv', 'externalcontrol': 'external'}.get(candidate.stem.lower())
    return None


def is_test_invocation(argv: list[str] | None = None) -> bool:
    if os.environ.get('AUTOMATIC_ORDER_USE_EXTERNAL_PARAMS', '').strip().lower() in {'1', 'true', 'yes', 'on'}:
        return False
    if os.environ.get('PYTEST_CURRENT_TEST'):
        return True
    args = list(sys.argv if argv is None else argv)
    if not args:
        return False
    prog = Path(args[0]).name.lower()
    if prog.startswith(('pytest', 'test')) or 'unittest' in args[0].lower():
        return True
    for token in args[1:3]:
        if token in ('test', 'unittest', 'pytest'):
            return True
    if any(arg.startswith('tests_') or '.tests_' in arg or arg.endswith('.tests') for arg in args[1:4]):
        return True
    return False


def _extract_cli_data_dir(argv: list[str] | None) -> str | None:
    if not argv:
        return None
    for index, value in enumerate(argv):
        if value.startswith('--data-dir='):
            return value.split('=', 1)[1]
        if value == '--data-dir' and index + 1 < len(argv):
            return argv[index + 1]
    return None


def _default_params_drive_available() -> bool:
    anchor = DEFAULT_PARAMS_DIR.anchor
    return bool(anchor) and Path(anchor).exists()


def resolve_data_dir(
    *,
    argv: list[str] | None = None,
    data_dir: Path | str | None = None,
    base_dir: Path | str | None = None,
    executable: Path | str | None = None,
) -> Path:
    """Resolve the active parameter/data directory."""
    explicit = str(data_dir).strip() if data_dir is not None else ''
    if not explicit:
        explicit = (_extract_cli_data_dir(argv) or '').strip()
    if not explicit:
        explicit = os.environ.get('AUTOMATIC_ORDER_DATA_DIR', '').strip()
    if explicit:
        return Path(explicit).resolve()

    frozen = getattr(sys, 'frozen', False)
    exe_path = Path(executable).resolve() if executable is not None else (
        Path(sys.executable).resolve() if frozen else None
    )
    role = build_role(exe_path)

    if role == 'external':
        if exe_path is not None:
            return exe_path.parent
        return (Path(base_dir) if base_dir is not None else Path(__file__).resolve().parent).resolve()

    if role == 'agv':
        return DEFAULT_PARAMS_DIR.resolve()

    if frozen:
        if DEFAULT_PARAMS_DIR.is_dir():
            return DEFAULT_PARAMS_DIR.resolve()
        return exe_path.parent if exe_path is not None else Path(__file__).resolve().parent

    fallback = (Path(base_dir) if base_dir is not None else Path(__file__).resolve().parent).resolve()
    if is_test_invocation():
        return fallback
    if _default_params_drive_available():
        return DEFAULT_PARAMS_DIR.resolve()
    return fallback


def is_external_params_dir(data_dir: Path | str) -> bool:
    return _same_path(Path(data_dir), DEFAULT_PARAMS_DIR)


def runtime_data_dir(data_dir: Path | str | None = None) -> Path:
    """Return directory for runtime state DBs, locks, spools, and temporary media."""
    explicit = os.environ.get('AUTOMATIC_ORDER_RUNTIME_DIR', '').strip()
    if explicit:
        return Path(explicit).resolve()
    base = Path(data_dir).resolve() if data_dir is not None else resolve_data_dir()
    if is_external_params_dir(base):
        return DEFAULT_RUNTIME_DIR.resolve()
    return base


def default_media_root(data_dir: Path | str | None = None) -> Path:
    explicit = os.environ.get('DJANGO_MEDIA_ROOT', '').strip()
    if explicit:
        return Path(explicit).resolve()
    return (runtime_data_dir(data_dir) / 'media').resolve()


def resolve_rvc_config_path(
    data_dir: Path | str | None = None,
    base_dir: Path | str | None = None,
    *,
    allow_base_fallback: bool | None = None,
) -> Path:
    explicit = os.environ.get('RVC_CAMERA_CONFIG_FILE', '').strip()
    if explicit:
        return Path(explicit).resolve()
    params = Path(data_dir).resolve() if data_dir is not None else resolve_data_dir()
    if allow_base_fallback is None:
        allow_base_fallback = build_role() != 'agv'
    for candidate in (params / 'rvc.json', params / '3d_SDK' / 'rvc.json'):
        if candidate.is_file():
            return candidate
    if allow_base_fallback and base_dir is not None:
        bundled = Path(base_dir).resolve() / '3d_SDK' / 'rvc.json'
        if bundled.is_file():
            return bundled
    return params / 'rvc.json'


def _find_mfs_in_dir(directory: Path) -> Path | None:
    if not directory.is_dir():
        return None
    preferred = directory / DEFAULT_HIK_MFS_NAME
    if preferred.is_file():
        return preferred
    matches = sorted(p for p in directory.glob('*.mfs') if p.is_file())
    return matches[0] if matches else None


def resolve_hik_feature_file(
    data_dir: Path | str | None = None,
    base_dir: Path | str | None = None,
    *,
    allow_base_fallback: bool | None = None,
) -> Path:
    explicit = os.environ.get('HIK_CAMERA_FEATURE_FILE', '').strip()
    if explicit:
        return Path(explicit)
    params = Path(data_dir).resolve() if data_dir is not None else resolve_data_dir()
    if allow_base_fallback is None:
        allow_base_fallback = build_role() != 'agv'
    for folder in (params, params / '2d_SDK'):
        found = _find_mfs_in_dir(folder)
        if found is not None:
            return found
    if allow_base_fallback and base_dir is not None:
        found = _find_mfs_in_dir(Path(base_dir).resolve() / '2d_SDK')
        if found is not None:
            return found
    return params / DEFAULT_HIK_MFS_NAME


def resolve_hik_env_file(
    data_dir: Path | str | None = None,
    base_dir: Path | str | None = None,
    *,
    allow_base_fallback: bool | None = None,
) -> Path:
    params = Path(data_dir).resolve() if data_dir is not None else resolve_data_dir()
    if allow_base_fallback is None:
        allow_base_fallback = build_role() != 'agv'
    candidate = params / 'Env.json'
    if candidate.is_file():
        return candidate
    if allow_base_fallback and base_dir is not None:
        bundled = Path(base_dir).resolve() / 'Env.json'
        if bundled.is_file():
            return bundled
    return candidate


def load_hik_sdk_lib_dir(
    data_dir: Path | str | None = None,
    base_dir: Path | str | None = None,
) -> str:
    explicit = os.environ.get('HIK_CAMERA_SDK_LIB_DIR', '').strip()
    if explicit:
        return explicit
    env_file = resolve_hik_env_file(data_dir, base_dir)
    if env_file.is_file():
        try:
            payload = json.loads(env_file.read_text(encoding='utf-8-sig'))
            for item in payload.get('envs') or []:
                if isinstance(item, dict) and item.get('key') == 'HCMVS_LIB':
                    value = str(item.get('value') or '').strip()
                    if value:
                        return value
        except (OSError, ValueError, TypeError):
            pass
    return DEFAULT_HIK_SDK_LIB_DIR


def resolve_deployment_file(
    data_dir: Path | str | None = None,
    *,
    executable: Path | str | None = None,
    base_dir: Path | str | None = None,
) -> Path | None:
    candidates = []
    if data_dir is not None:
        candidates.append(Path(data_dir) / 'deployment.json')
    if executable is not None:
        candidates.append(Path(executable).resolve().parent / 'deployment.json')
    elif getattr(sys, 'frozen', False):
        candidates.append(Path(sys.executable).resolve().parent / 'deployment.json')
    if base_dir is not None:
        candidates.append(Path(base_dir) / 'deployment.json')
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def validate_agv_params_dir(data_dir: Path | str) -> None:
    """Fail fast with a clear operator message if AGV external params are missing."""
    directory = Path(data_dir).resolve()
    if not directory.is_dir():
        raise FileNotFoundError(
            f'未找到 AGV 参数目录：{directory}。\n'
            f'请先将准备好的参数文件夹复制到 {directory} 后再重新启动软件。'
        )
    missing = []
    db_path = directory / 'db.sqlite3'
    if not db_path.is_file() or db_path.stat().st_size == 0:
        missing.append('db.sqlite3（数据库与配方/标定参数）')
    if not (directory / 'plc_db_mapping.json').is_file():
        missing.append('plc_db_mapping.json（PLC DB 点位配置）')
    if not (directory / 'agv_gateway.json').is_file():
        missing.append('agv_gateway.json（外部电脑网关地址与配对 token）')
    rvc_path = resolve_rvc_config_path(directory, allow_base_fallback=False)
    if not rvc_path.is_file():
        missing.append('rvc.json（3D 相机采集参数）')
    mfs_path = resolve_hik_feature_file(directory, allow_base_fallback=False)
    if not mfs_path.is_file():
        missing.append(f'{DEFAULT_HIK_MFS_NAME}（2D 相机 .mfs 参数文件）')
    if not (directory / 'Env.json').is_file():
        missing.append('Env.json（海康 MVS SDK 路径配置）')
    if missing:
        items = '\n'.join(f'  - {item}' for item in missing)
        raise FileNotFoundError(
            f'AGV 参数目录 {directory} 缺少以下必需参数文件：\n{items}\n'
            f'请将完整参数文件复制到 {directory} 后再重新启动。'
        )


def read_valid_token(paths) -> str | None:
    """Return the first valid pairing token (>=24 non-whitespace chars) found in JSON files."""
    for candidate in paths:
        path = Path(candidate)
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            token = data.get('token')
            if isinstance(token, str) and len(token) >= 24 and not any(c.isspace() for c in token):
                return token
    return None
