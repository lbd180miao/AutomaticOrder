"""Recipe-owned normalized divider endpoints, independent for both rack slots."""
import math

DEFAULT_IMAGE_SIZE = [1440, 1080]
DEFAULT_PIXELS = {'1': [3.71, 401.89, 1427.33, 376.08],
                  '2': [0., 587.56, 1409.12, 558.72]}


def with_defaults(config):
    config = dict(config)
    if 'divider_lines' not in config:
        config['divider_lines'] = {
            slot: [v / DEFAULT_IMAGE_SIZE[i % 2] for i, v in enumerate(line)]
            for slot, line in DEFAULT_PIXELS.items()}
    config.setdefault('imageSize', list(DEFAULT_IMAGE_SIZE))
    return config


def validate(config, *, require_slot=None):
    enabled = config.get('divider_enabled', False)
    if not isinstance(enabled, bool):
        raise ValueError('分割线开关必须为布尔值')
    lines = config.get('divider_lines', {})
    if not isinstance(lines, dict) or set(lines) - {'1', '2'}:
        raise ValueError('分割线必须对应料架1或料架2')
    for slot, line in lines.items():
        if (not isinstance(line, list) or len(line) != 4 or
                any(isinstance(v, bool) or not isinstance(v, (int, float)) or
                    not math.isfinite(v) or not 0 <= v <= 1 for v in line) or
                abs(line[2]-line[0]) < .01):
            raise ValueError(f'料架{slot}分割线无效，请画非竖直的两点线')
    if enabled and require_slot is not None and str(require_slot) not in lines:
        raise ValueError(f'请先绘制并保存料架{require_slot}分割线')
    return lines


def filter_hits(hits, config, shape):
    slot = config['rack_slot']
    line = validate(config, require_slot=slot)[str(slot)]
    h, w = shape
    x1, y1, x2, y2 = line
    def keep(hit):
        y = y1 + (hit['u']/w-x1)*(y2-y1)/(x2-x1)
        distance = hit['v']/h-y
        return distance > 0 if slot == 1 else distance < 0
    return [hit for hit in hits if keep(hit)]


def set_enabled(recipe, enabled, pixels=None, image_size=None):
    if not isinstance(enabled, bool):
        raise ValueError('分割线开关必须为布尔值')
    roi = dict(recipe.roi_config or {})
    config = with_defaults(roi.get('cloud_center_config') or {})
    config['divider_enabled'] = enabled
    if pixels is not None:
        size = image_size or config.get('imageSize')
        if (not isinstance(size, list) or len(size) != 2 or
                any(isinstance(v, bool) or not isinstance(v, int) or v <= 0 for v in size)):
            raise ValueError('请输入有效的分割线原图宽度和高度')
        if not isinstance(pixels, dict) or set(pixels) - {'1', '2'}:
            raise ValueError('分割线坐标必须对应料架1或料架2')
        lines = {}
        for slot, line in pixels.items():
            if (not isinstance(line, list) or len(line) != 4 or
                    any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in line)):
                raise ValueError(f'料架{slot}需填写完整的两个端点坐标')
            lines[slot] = [v/size[i % 2] for i, v in enumerate(line)]
        config['divider_lines'] = lines
        config['imageSize'] = size
    validate(config)
    roi['cloud_center_config'] = config
    recipe.roi_config = roi


def pixel_fields(recipe):
    config = with_defaults((recipe.roi_config or {}).get('cloud_center_config') or {})
    size = config.get('imageSize')
    pixels = {}
    if size and len(size) == 2:
        for slot, line in config.get('divider_lines', {}).items():
            ordered = line if line[0] < line[2] else line[2:] + line[:2]
            pixels[slot] = [v*size[i % 2] for i, v in enumerate(ordered)]
    return {'divider_image_size': size, 'divider_pixels': pixels}
