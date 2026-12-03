"""Pixel regions used to select the point-cloud registration template."""
import math

import numpy as np


def algorithm_keys(algorithm='cloud_center'):
    if algorithm not in ('cloud_center', 'rivet'):
        raise ValueError('旧定位算法已移除，请使用单框点云模板中心匹配')
    return 'cloud_center_config', 'cloud_center_reference'


def required_targets(config):
    algorithm_keys(config.get('algorithm', 'cloud_center'))
    if config.get('algorithm') == 'rivet':
        if config.get('rack_layers', 3) not in (2, 3, 4):
            raise ValueError('料架层数必须为 2、3 或 4')
        if config.get('rack_layout') not in (None, '', 'unloading'):
            raise ValueError('未知料架布局')
        if config.get('rack_layout') == 'unloading' and config.get('rack_layers') != 2:
            raise ValueError('下料框必须为两层料架')
        if config.get('rack_layers') == 2:
            return ('P1_rivet',)
        return ('P1_rivet', 'P2_rivet', 'P3_rivet') if config.get('rack_layers') == 4 else ('P1_rivet', 'P2_rivet')
    layers = config.get('rack_layers', 3)
    if layers not in (2, 3):
        raise ValueError('旧点云算法仅支持 2 或 3 层料架')
    return ('P1_cross',) if layers == 2 else ('P1_cross', 'P2_cross')


def cloud_config(config):
    """Only current capture and cloud-template settings belong in new packages."""
    return {key: value for key, value in (config or {}).items()
            if key in {'camera_roi', 'cloud_center_config', 'cloud_center_reference'}}


def config_status(config):
    config = config if isinstance(config, dict) else {}
    if config.get('algorithm') == 'rivet' and config.get('selection_mode') == 'two_rows_v1':
        complete = config.get('selected_row') in ('top', 'bottom')
        return {'has_saved_roi': False, 'configured_count': len(required_targets(config)),
                'is_complete': complete, 'rois': []}
    rois = config.get('rois') or []
    size = config.get('imageSize') or []
    try:
        targets = required_targets(config)
    except ValueError:
        targets = ()
    valid_targets = set()
    if isinstance(rois, list) and len(size) == 2:
        for roi in rois:
            try:
                image_roi(roi, (size[1], size[0]))
                if roi.get('target') in targets:
                    valid_targets.add(roi['target'])
            except (ValueError, TypeError, KeyError, OverflowError, AttributeError):
                continue
    return {
        'has_saved_roi': bool(valid_targets),
        'configured_count': len(valid_targets),
        'is_complete': bool(targets) and len(valid_targets) == len(targets) and len(rois) == len(targets),
        'rois': rois,
    }


def image_roi(raw, shape):
    x, y = float(raw['x']), float(raw['y'])
    width = float(raw.get('width', raw.get('w')))
    height = float(raw.get('height', raw.get('h')))
    if not np.isfinite([x, y, width, height]).all() or width < 3 or height < 3:
        raise ValueError('ROI 必须为有限数值且宽高至少 3 像素')
    x0, y0, x1, y1 = math.floor(x), math.floor(y), math.ceil(x+width), math.ceil(y+height)
    if x0 < 0 or y0 < 0 or x1 > shape[1] or y1 > shape[0]:
        raise ValueError('ROI 超出原图，禁止静默裁剪')
    return x0, y0, x1, y1
