"""Per-recipe system path validation and resolution for 3D history and 2D recordings."""
import os
import re
from pathlib import Path

from django.conf import settings

DEFAULT_HISTORY_3D_DIR = '3d_SDK/pic1'
DEFAULT_VIDEO_2D_DIR = '2d_SDK/pic'
MAX_PATH_LENGTH = 512

_INVALID_CHARS = set('<>"|?*')
_WINDOWS_RESERVED = {
    'CON', 'PRN', 'AUX', 'NUL',
    *(f'COM{i}' for i in range(1, 10)),
    *(f'LPT{i}' for i in range(1, 10)),
}
HISTORY_PACKAGE_NAME_RE = re.compile(r'^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_\d{6}_\d+$')


def _data_dir() -> Path:
    return Path(getattr(settings, 'DATA_DIR', settings.BASE_DIR))


def default_history_3d_dir() -> Path:
    configured = getattr(settings, 'VISION_HISTORY_PACKAGE_DIR', None)
    if configured:
        return Path(configured)
    return _data_dir() / '3d_SDK' / 'pic1'


def default_video_2d_dir() -> Path:
    return _data_dir() / '2d_SDK' / 'pic'


def _is_default_relative(raw: str, canonical_default: str) -> bool:
    normalized = raw.strip().replace('\\', '/').strip('/')
    return normalized == canonical_default


def validate_storage_path(value, *, label: str = '路径') -> str:
    """Validate and normalize a per-recipe directory path (relative to DATA_DIR or absolute)."""
    if not isinstance(value, str):
        raise ValueError(f'{label}必须为字符串路径')
    raw = value.strip()
    if not raw:
        raise ValueError(f'{label}不能为空')
    if len(raw) > MAX_PATH_LENGTH:
        raise ValueError(f'{label}长度不能超过 {MAX_PATH_LENGTH} 个字符')
    if any(ord(ch) < 32 for ch in raw):
        raise ValueError(f'{label}包含非法控制字符')

    is_unc = raw.startswith(('\\\\', '//'))
    has_drive = len(raw) >= 2 and raw[0].isalpha() and raw[1] == ':'

    if has_drive:
        if len(raw) < 3 or raw[2] not in ('/', '\\') or ':' in raw[2:]:
            raise ValueError(f'{label}格式无效，绝对路径请使用如 D:\\vision_data\\... 格式')
        rest = raw[3:].strip('/\\')
        if not rest:
            raise ValueError(f'{label}不能直接使用磁盘根目录')
        segments = [seg for seg in re.split(r'[\\/]+', rest) if seg]
        cleaned = raw.rstrip('/\\')
    elif is_unc:
        if ':' in raw:
            raise ValueError(f'{label}包含无效的冒号')
        rest = raw.lstrip('/\\').rstrip('/\\')
        parts = [seg for seg in re.split(r'[\\/]+', rest) if seg]
        if len(parts) < 3:
            raise ValueError(f'{label}共享目录路径不完整，需指定子目录')
        segments = parts
        cleaned = raw.rstrip('/\\')
    else:
        if ':' in raw:
            raise ValueError(f'{label}包含无效的冒号')
        if raw.startswith(('/', '\\')):
            if os.name == 'nt':
                raise ValueError(f'{label}格式无效：绝对路径请包含盘符（如 D:\\vision\\...），相对路径请勿以斜杠开头')
            rest = raw.strip('/')
            if not rest:
                raise ValueError(f'{label}不能直接使用根目录')
            segments = [seg for seg in rest.split('/') if seg]
            cleaned = '/' + '/'.join(segments)
        else:
            rest = raw.rstrip('/\\')
            segments = [seg for seg in re.split(r'[\\/]+', rest) if seg]
            if not segments:
                raise ValueError(f'{label}不能为空')
            cleaned = '/'.join(segments)

    if not segments:
        raise ValueError(f'{label}不能为空')

    for segment in segments:
        if segment in ('.', '..'):
            raise ValueError(f'{label}不允许包含 . 或 .. 路径段')
        if any(ch in _INVALID_CHARS for ch in segment):
            raise ValueError(f'{label}包含非法路径字符')
        if segment.endswith((' ', '.')):
            raise ValueError(f'{label}目录名不能以空格或句点结尾')
        if segment.split('.', 1)[0].upper() in _WINDOWS_RESERVED:
            raise ValueError(f'{label}不能使用系统保留名称：{segment}')

    candidate = Path(cleaned)
    target = candidate if candidate.is_absolute() else (_data_dir() / candidate)
    try:
        resolved = target.resolve()
    except OSError as exc:
        raise ValueError(f'{label}无法解析：{exc}') from exc

    if resolved == resolved.parent:
        raise ValueError(f'{label}不能直接使用磁盘根目录')

    for protected in (_data_dir(), Path(settings.BASE_DIR)):
        try:
            if resolved == protected.resolve():
                raise ValueError(f'{label}不能直接使用程序根目录')
        except OSError:
            pass

    try:
        if resolved.exists() and not resolved.is_dir():
            raise ValueError(f'{label}指向已有文件，请填写目录路径')
    except OSError:
        pass

    return cleaned


def validate_history_3d_dir(value) -> str:
    return validate_storage_path(value, label='3D 历史记录路径')


def validate_video_2d_dir(value) -> str:
    return validate_storage_path(value, label='2D 视频保存路径')


def _extract_field(recipe_or_path, attr: str) -> str:
    if recipe_or_path is None:
        return ''
    if isinstance(recipe_or_path, (str, Path)):
        return str(recipe_or_path)
    if isinstance(recipe_or_path, dict):
        return str(recipe_or_path.get(attr) or '')
    return str(getattr(recipe_or_path, attr, '') or '')


def resolve_history_3d_dir(recipe_or_path=None, *, create: bool = False) -> Path:
    raw = _extract_field(recipe_or_path, 'history_3d_dir').strip()
    if not raw or _is_default_relative(raw, DEFAULT_HISTORY_3D_DIR):
        target = default_history_3d_dir()
    else:
        cleaned = validate_history_3d_dir(raw)
        candidate = Path(cleaned)
        target = candidate if candidate.is_absolute() else (_data_dir() / candidate)
    if create:
        target.mkdir(parents=True, exist_ok=True)
    return target


def resolve_video_2d_dir(recipe_or_path=None, *, create: bool = False) -> Path:
    raw = _extract_field(recipe_or_path, 'video_2d_dir').strip()
    if not raw or _is_default_relative(raw, DEFAULT_VIDEO_2D_DIR):
        target = default_video_2d_dir()
    else:
        cleaned = validate_video_2d_dir(raw)
        candidate = Path(cleaned)
        target = candidate if candidate.is_absolute() else (_data_dir() / candidate)
    if create:
        target.mkdir(parents=True, exist_ok=True)
    return target


def _dedupe_paths(paths) -> list[Path]:
    result = []
    seen = set()
    for path in paths:
        try:
            key = str(Path(path).resolve())
            if os.name == 'nt':
                key = key.lower()
        except OSError:
            continue
        if key not in seen:
            seen.add(key)
            result.append(Path(path))
    return result


def _db_queries_blocked() -> bool:
    from django.db import connections
    conn = connections['default']
    return any(
        type(getattr(conn, attr, None)).__name__ == '_DatabaseFailure'
        for attr in ('cursor', 'ensure_connection')
    )


def configured_video_2d_dirs() -> list[Path]:
    """Return the default 2D video directory plus all valid per-recipe 2D video directories."""
    from django.db.utils import OperationalError, ProgrammingError
    from .models import RackLocationRecipe

    dirs = [default_video_2d_dir()]
    if _db_queries_blocked():
        return _dedupe_paths(dirs)
    try:
        values = list(RackLocationRecipe.objects.values_list('video_2d_dir', flat=True).distinct())
    except (OperationalError, ProgrammingError):
        return _dedupe_paths(dirs)
    for value in values:
        if not value:
            continue
        try:
            dirs.append(resolve_video_2d_dir(value, create=False))
        except ValueError:
            continue
    return _dedupe_paths(dirs)


def configured_custom_history_3d_dirs() -> list[Path]:
    """Return valid per-recipe 3D history directories that differ from the default pic1 directory."""
    from django.db.utils import OperationalError, ProgrammingError
    from .models import RackLocationRecipe

    if _db_queries_blocked():
        return []
    default_resolved = default_history_3d_dir().resolve()
    protected = {default_resolved}
    for candidate in (_data_dir(), Path(settings.BASE_DIR), getattr(settings, 'OFFLINE_DATA_PACKAGE_DIR', None)):
        if candidate is not None:
            try:
                protected.add(Path(candidate).resolve())
            except OSError:
                pass

    try:
        values = list(RackLocationRecipe.objects.values_list('history_3d_dir', flat=True).distinct())
    except (OperationalError, ProgrammingError):
        return []

    dirs = []
    for value in values:
        if not value:
            continue
        try:
            resolved = resolve_history_3d_dir(value, create=False).resolve()
        except (ValueError, OSError):
            continue
        if resolved in protected or resolved == resolved.parent:
            continue
        dirs.append(resolved)
    return _dedupe_paths(dirs)
