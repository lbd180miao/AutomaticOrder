"""Global & recipe-synchronized storage path validation and resolution for 3D history and 2D recordings."""
import os
import re
import tempfile
from pathlib import Path

from django.conf import settings
from django.db import transaction

DEFAULT_HISTORY_3D_DIR = 'D:/上位机视觉记录/3D'
DEFAULT_VIDEO_2D_DIR = 'D:/上位机视觉记录/2D'
DEFAULT_LOG_DIR = 'D:/上位机视觉记录/logs'
MAX_PATH_LENGTH = 512
MAX_KNOWN_DIRS = 50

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
    return Path(DEFAULT_HISTORY_3D_DIR)


def default_video_2d_dir() -> Path:
    return Path(getattr(settings, 'VISION_VIDEO_2D_DIR', DEFAULT_VIDEO_2D_DIR))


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


def validate_log_dir(value) -> str:
    return validate_storage_path(value, label='日志保存路径')


def get_global_log_dir_raw() -> str:
    return (_load_defaults_storage() or {}).get('log_dir') or DEFAULT_LOG_DIR


def resolve_log_dir() -> Path:
    return _resolve_raw_path(get_global_log_dir_raw(), canonical_default=DEFAULT_LOG_DIR,
                             default_factory=lambda: Path(DEFAULT_LOG_DIR), validator=validate_log_dir)


def _extract_field(recipe_or_path, attr: str) -> str:
    if recipe_or_path is None:
        return ''
    if isinstance(recipe_or_path, (str, Path)):
        return str(recipe_or_path)
    if isinstance(recipe_or_path, dict):
        return str(recipe_or_path.get(attr) or '')
    return str(getattr(recipe_or_path, attr, '') or '')


def _resolve_raw_path(raw: str, *, canonical_default: str, default_factory, validator, create: bool = False) -> Path:
    text = str(raw or '').strip()
    if not text or _is_default_relative(text, canonical_default):
        target = default_factory()
    else:
        cleaned = validator(text)
        candidate = Path(cleaned)
        target = candidate if candidate.is_absolute() else (_data_dir() / candidate)
    if create:
        target.mkdir(parents=True, exist_ok=True)
    return target


def _load_defaults_storage():
    from django.db.utils import OperationalError, ProgrammingError
    from .models import PlcVisionDefaults

    if _db_queries_blocked():
        return None
    try:
        return (
            PlcVisionDefaults.objects
            .filter(pk=1)
            .values('history_3d_dir', 'video_2d_dir', 'log_dir', 'known_history_3d_dirs', 'known_video_2d_dirs')
            .first()
        )
    except (OperationalError, ProgrammingError):
        return None


def get_global_history_3d_dir_raw() -> str:
    row = _load_defaults_storage()
    raw = (row or {}).get('history_3d_dir')
    if raw:
        try:
            return validate_history_3d_dir(raw)
        except ValueError:
            pass
    return DEFAULT_HISTORY_3D_DIR


def get_global_video_2d_dir_raw() -> str:
    row = _load_defaults_storage()
    raw = (row or {}).get('video_2d_dir')
    if raw:
        try:
            return validate_video_2d_dir(raw)
        except ValueError:
            pass
    return DEFAULT_VIDEO_2D_DIR


def effective_history_3d_dir_raw(recipe=None) -> str:
    global_raw = get_global_history_3d_dir_raw()
    if global_raw and not _is_default_relative(global_raw, DEFAULT_HISTORY_3D_DIR):
        return global_raw
    raw = _extract_field(recipe, 'history_3d_dir').strip()
    if raw:
        try:
            return validate_history_3d_dir(raw)
        except ValueError:
            pass
    return global_raw


def effective_video_2d_dir_raw(recipe=None) -> str:
    global_raw = get_global_video_2d_dir_raw()
    if global_raw and not _is_default_relative(global_raw, DEFAULT_VIDEO_2D_DIR):
        return global_raw
    raw = _extract_field(recipe, 'video_2d_dir').strip()
    if raw:
        try:
            return validate_video_2d_dir(raw)
        except ValueError:
            pass
    return global_raw


def get_global_storage_paths() -> dict[str, str]:
    history_raw = get_global_history_3d_dir_raw()
    video_raw = get_global_video_2d_dir_raw()
    return {
        'history_3d_dir': history_raw,
        'video_2d_dir': video_raw,
        'log_dir': get_global_log_dir_raw(),
        'resolved_log_dir': str(resolve_log_dir()),
        'resolved_history_3d_dir': str(
            _resolve_raw_path(
                history_raw,
                canonical_default=DEFAULT_HISTORY_3D_DIR,
                default_factory=default_history_3d_dir,
                validator=validate_history_3d_dir,
                create=False,
            )
        ),
        'resolved_video_2d_dir': str(
            _resolve_raw_path(
                video_raw,
                canonical_default=DEFAULT_VIDEO_2D_DIR,
                default_factory=default_video_2d_dir,
                validator=validate_video_2d_dir,
                create=False,
            )
        ),
    }


def _merge_known_dirs(existing, additions, *, validator) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for item in [*(existing or []), *(additions or [])]:
        if not isinstance(item, str) or not item.strip():
            continue
        try:
            cleaned = validator(item)
        except ValueError:
            continue
        key = cleaned.lower() if os.name == 'nt' else cleaned
        if key not in seen:
            seen.add(key)
            merged.append(cleaned)
    return merged[-MAX_KNOWN_DIRS:]


def update_global_storage_paths(
    *,
    history_3d_dir=None,
    video_2d_dir=None,
    log_dir=None,
    sync_recipes: bool = True,
) -> dict[str, str]:
    """Validate and apply global 3D/2D storage directories across the whole system."""
    from .models import PlcVisionDefaults, RackLocationRecipe

    validated_history = validate_history_3d_dir(history_3d_dir) if history_3d_dir is not None else None
    validated_video = validate_video_2d_dir(video_2d_dir) if video_2d_dir is not None else None

    validated_log = validate_log_dir(log_dir) if log_dir is not None else None

    if validated_history is None and validated_video is None and validated_log is None:
        return get_global_storage_paths()

    # Fail the save before committing if a requested destination cannot accept files.
    for raw, label in ((validated_history, '3D'), (validated_video, '2D'), (validated_log, '日志')):
        if raw is None:
            continue
        if label == '3D':
            target = resolve_history_3d_dir(raw)
        elif label == '2D':
            target = resolve_video_2d_dir(raw)
        else:
            target = Path(raw)
            if not target.is_absolute():
                target = _data_dir() / target
        try:
            target.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryFile(dir=target) as probe:
                probe.write(b'path-check')
                probe.flush()
        except OSError as exc:
            raise ValueError(f'{label}保存路径不可写：{target}（{exc}）') from exc

    with transaction.atomic():
        defaults, _ = PlcVisionDefaults.objects.get_or_create(pk=1)
        update_defaults_fields: list[str] = ['updated_at']
        recipe_updates: dict[str, str] = {}

        if validated_history is not None:
            previous_history = [defaults.history_3d_dir]
            previous_history.extend(
                RackLocationRecipe.objects.values_list('history_3d_dir', flat=True).distinct()
            )
            defaults.known_history_3d_dirs = _merge_known_dirs(
                defaults.known_history_3d_dirs,
                [*previous_history, validated_history],
                validator=validate_history_3d_dir,
            )
            defaults.history_3d_dir = validated_history
            update_defaults_fields.extend(['history_3d_dir', 'known_history_3d_dirs'])
            recipe_updates['history_3d_dir'] = validated_history

        if validated_video is not None:
            previous_video = [defaults.video_2d_dir]
            previous_video.extend(
                RackLocationRecipe.objects.values_list('video_2d_dir', flat=True).distinct()
            )
            defaults.known_video_2d_dirs = _merge_known_dirs(
                defaults.known_video_2d_dirs,
                [*previous_video, validated_video],
                validator=validate_video_2d_dir,
            )
            defaults.video_2d_dir = validated_video
            update_defaults_fields.extend(['video_2d_dir', 'known_video_2d_dirs'])
            recipe_updates['video_2d_dir'] = validated_video

        if validated_log is not None:
            defaults.log_dir = validated_log
            update_defaults_fields.append('log_dir')
            recipe_updates['log_dir'] = validated_log

        defaults.save(update_fields=update_defaults_fields)
        if sync_recipes and recipe_updates:
            RackLocationRecipe.objects.all().update(**recipe_updates)

        if validated_video is not None:
            from .foam_live import retry_automatic_after_recipe_change
            transaction.on_commit(retry_automatic_after_recipe_change)

    return get_global_storage_paths()


def resolve_history_3d_dir(recipe_or_path=None, *, create: bool = False) -> Path:
    if isinstance(recipe_or_path, (str, Path)):
        return _resolve_raw_path(
            str(recipe_or_path),
            canonical_default=DEFAULT_HISTORY_3D_DIR,
            default_factory=default_history_3d_dir,
            validator=validate_history_3d_dir,
            create=create,
        )
    global_raw = get_global_history_3d_dir_raw()
    if global_raw and not _is_default_relative(global_raw, DEFAULT_HISTORY_3D_DIR):
        raw = global_raw
    else:
        raw = _extract_field(recipe_or_path, 'history_3d_dir').strip() or global_raw
    return _resolve_raw_path(
        raw,
        canonical_default=DEFAULT_HISTORY_3D_DIR,
        default_factory=default_history_3d_dir,
        validator=validate_history_3d_dir,
        create=create,
    )


def resolve_video_2d_dir(recipe_or_path=None, *, create: bool = False) -> Path:
    if isinstance(recipe_or_path, (str, Path)):
        return _resolve_raw_path(
            str(recipe_or_path),
            canonical_default=DEFAULT_VIDEO_2D_DIR,
            default_factory=default_video_2d_dir,
            validator=validate_video_2d_dir,
            create=create,
        )
    global_raw = get_global_video_2d_dir_raw()
    if global_raw and not _is_default_relative(global_raw, DEFAULT_VIDEO_2D_DIR):
        raw = global_raw
    else:
        raw = _extract_field(recipe_or_path, 'video_2d_dir').strip() or global_raw
    return _resolve_raw_path(
        raw,
        canonical_default=DEFAULT_VIDEO_2D_DIR,
        default_factory=default_video_2d_dir,
        validator=validate_video_2d_dir,
        create=create,
    )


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
    """Return the active global 2D video directory, default directory, and any previously used/recipe directories."""
    from django.db.utils import OperationalError, ProgrammingError
    from .models import RackLocationRecipe

    dirs: list[Path] = []
    if _db_queries_blocked():
        return _dedupe_paths([default_video_2d_dir()])

    row = _load_defaults_storage() or {}
    candidates: list[str] = []
    if row.get('video_2d_dir'):
        candidates.append(row['video_2d_dir'])
    if isinstance(row.get('known_video_2d_dirs'), list):
        candidates.extend(row['known_video_2d_dirs'])
    try:
        candidates.extend(RackLocationRecipe.objects.values_list('video_2d_dir', flat=True).distinct())
    except (OperationalError, ProgrammingError):
        pass

    for value in candidates:
        if not value:
            continue
        try:
            dirs.append(resolve_video_2d_dir(str(value), create=False))
        except ValueError:
            continue
    dirs.append(default_video_2d_dir())
    dirs.append(_data_dir() / '2d_SDK' / 'pic')
    return _dedupe_paths(dirs)


def configured_custom_history_3d_dirs() -> list[Path]:
    """Return valid configured/previously used 3D history directories that differ from the default pic1 directory."""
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

    row = _load_defaults_storage() or {}
    candidates: list[str] = []
    if row.get('history_3d_dir'):
        candidates.append(row['history_3d_dir'])
    if isinstance(row.get('known_history_3d_dirs'), list):
        candidates.extend(row['known_history_3d_dirs'])
    try:
        candidates.extend(RackLocationRecipe.objects.values_list('history_3d_dir', flat=True).distinct())
    except (OperationalError, ProgrammingError):
        pass

    dirs = []
    for value in candidates:
        if not value:
            continue
        try:
            resolved = resolve_history_3d_dir(str(value), create=False).resolve()
        except (ValueError, OSError):
            continue
        if resolved in protected or resolved == resolved.parent:
            continue
        dirs.append(resolved)
    return _dedupe_paths(dirs)


def configured_history_3d_dirs() -> list[Path]:
    """Return active global, default, and previously used 3D history directories."""
    dirs: list[Path] = []
    try:
        dirs.append(resolve_history_3d_dir(get_global_history_3d_dir_raw(), create=False))
    except ValueError:
        pass
    dirs.append(default_history_3d_dir())
    dirs.append(_data_dir() / '3d_SDK' / 'pic1')
    dirs.extend(configured_custom_history_3d_dirs())
    return _dedupe_paths(dirs)
