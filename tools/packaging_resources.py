"""Allowlist deployment assets; never copy historical media or SDK captures."""
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VISUAL_DATA_SUFFIXES = frozenset({
    '.avi', '.mp4', '.mov', '.mkv', '.wmv', '.webm', '.mpeg', '.mpg', '.m4v',
    '.avif', '.bmp', '.dib', '.exr', '.gif', '.heic', '.heif', '.ico', '.jfif',
    '.jpeg', '.jpg', '.pbm', '.pgm', '.png', '.ppm', '.svg', '.svgz', '.tga',
    '.tif', '.tiff', '.webp',
    '.asc', '.binpc', '.e57', '.las', '.laz', '.npy', '.npz', '.obj', '.pcd',
    '.ply', '.pts', '.stl', '.xyz', '.xyzn', '.xyzrgb',
})


# Fixed application artwork only; captures and arbitrary SVG files remain excluded.
UI_ICON_NAMES = ('server.svg', 'device-projector.svg', 'camera.svg',
                 'chevron-right.svg', 'chevron-down.svg', 'cube.svg')
UI_ASSET_PATHS = frozenset(f'{base}/devices/icons/{name}'
                           for base in ('static', 'staticfiles') for name in UI_ICON_NAMES)


FOAM_TEMPLATE_PATHS = frozenset(
    [f'vision/foam_stream_templates/pic2/{name}' for name in ('profile.json', 'far.png', 'near.png')] +
    ['vision/foam_stream_templates/rack4/profile.json',
     'vision/foam_stream_templates/rack4/normal_06_moving.png',
     'vision/foam_stream_templates/rack4/normal_11_mid.png',
     'vision/foam_stream_templates/rack4/normal_14_moving.png'] +
    [f'vision/foam_stream_templates/rack4/normal_{number:02d}.png'
     for number in (1, 2, 3, 5, 6, 7, 9, 11, 12, 14, 15, 16, 17, 18, 19, 20)]
)

HALCON_ASSET = 'apps/vision/algorithms/halcon_rivet/assets/30mm圆垫片识别.shm'

RIVET_ASSET = 'apps/vision/algorithms/rivet_vendor/assets/head_patterns.npz'


def is_ui_asset(path):
    return str(path).replace('\\', '/') in (UI_ASSET_PATHS | {RIVET_ASSET})


def is_visual_data(path):
    suffixes = [suffix.lower() for suffix in Path(path).suffixes]
    if suffixes and suffixes[-1] in {'.br', '.gz'}:
        suffixes.pop()
    return bool(suffixes and suffixes[-1] in VISUAL_DATA_SUFFIXES)


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from strings(child)


def copy_resources(destination):
    destination = Path(destination)
    source_root = (ROOT / 'media').resolve()
    required = {Path(name) for name in FOAM_TEMPLATE_PATHS}
    for relative in required:
        if not (source_root / relative).is_file():
            raise FileNotFoundError(f'Required continuous foam template missing: {relative}')
    # Retired single-image foam recipes remain in the database for preservation,
    # but their historical masks and source captures are not runtime resources.
    media = destination / 'media'
    # Do not silently leave captures from a previous release in the output.
    if media.exists() and any(p.is_file() for p in media.rglob('*')):
        raise ValueError('Output media must be empty. Build into a new deployment directory.')
    target = destination / RIVET_ASSET
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / RIVET_ASSET, target)
    manifest = [{'path': RIVET_ASSET, 'bytes': target.stat().st_size, 'kind': 'rivet_standard_template'}]
    target = destination / HALCON_ASSET
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / HALCON_ASSET, target)
    manifest.append({'path': HALCON_ASSET, 'bytes': target.stat().st_size, 'kind': 'halcon_shape_model'})
    for relative in sorted(UI_ASSET_PATHS):
        target = destination / relative
        source = ROOT / 'static' / 'devices/icons' / target.name
        if not target.is_file() or target.read_bytes() != source.read_bytes():
            raise ValueError(f'Missing or changed packaged UI icon: {relative}')
        manifest.append({'path': relative, 'bytes': target.stat().st_size, 'kind': 'ui_icon'})
    for relative in sorted(required):
        target = media / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_root / relative, target)
        manifest.append({'path': 'media/' + relative.as_posix(), 'bytes': target.stat().st_size})
    (destination / 'resource-manifest.json').write_text(json.dumps({
        'policy': 'Only fixed UI icons and current continuous-foam/rivet standard templates; no retired templates, history, captures, or point clouds.',
        'files': manifest,
    }, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'Included {len(required)} standard template assets and {len(UI_ASSET_PATHS)} UI icons; no historical captures.')


if __name__ == '__main__':
    import sys
    copy_resources(sys.argv[1])
