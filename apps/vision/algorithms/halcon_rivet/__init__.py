"""Direct HALCON/Python translation of the supplied 30 mm washer matcher.

No image enhancement, rescaling, circle fitting or alternate detector is used.
Row grouping and 3D measurement belong to the application's downstream code.
"""
import atexit
import math
from pathlib import Path
from threading import RLock

import numpy as np
from .runtime import Halcon1911

MODEL_PATH = Path(__file__).resolve().parent / 'assets' / '30mm圆垫片识别.shm'
ALGORITHM = 'halcon_30mm_aniso_v1'
_lock = RLock()
_halcon = None
_model = None


def close():
    global _model
    with _lock:
        if _model is not None:
            _halcon.clear_shape_model(_model)
            _model = None


atexit.register(close)


def detect_image(gray, options=None):
    """Return every match, preserving HALCON's subpixel center and raw score."""
    global _halcon, _model
    from ...rivet_settings import MATCH_DEFAULTS
    params = dict(MATCH_DEFAULTS, **(options or {}))
    if gray.ndim != 2 or gray.dtype != np.uint8:
        raise ValueError('HALCON 铆钉识别需要原始 uint8 灰度图像')
    with _lock:
        image = None
        try:
            if _halcon is None:
                _halcon = Halcon1911()
            if _model is None:
                _halcon.set_system('border_shape_models', 'false')
                _model = _halcon.read_shape_model(str(MODEL_PATH))
            image = _halcon.himage_from_numpy_array(np.ascontiguousarray(gray))
            # Saved settings take effect per call; defaults reproduce the supplied .hdev.
            rows, columns, angles, scale_rows, scale_columns, scores = (
                _halcon.find_aniso_shape_model(
                    image, _model, math.radians(params['halcon_angle_start']), math.radians(params['halcon_angle_extent']),
                    params['halcon_scale_row_min'], params['halcon_scale_row_max'],
                    params['halcon_scale_column_min'], params['halcon_scale_column_max'],
                    params['halcon_min_score'], params['halcon_num_matches'], params['halcon_max_overlap'],
                    params['halcon_subpixel'], [params['halcon_pyramid_start'], params['halcon_pyramid_end']], params['halcon_greediness']))
        except (ImportError, OSError) as exc:
            raise ValueError('HALCON 运行环境不可用：需要 HALCON 19.11 运行库、有效许可及 pythonnet；' + str(exc)) from exc
        except Exception as exc:
            raise ValueError('HALCON 30mm 圆垫片模板匹配失败：' + str(exc)) from exc
        finally:
            if image is not None:
                _halcon.clear_image(image)
    hits = []
    for row, column, angle, scale_row, scale_column, score in zip(
            rows, columns, angles, scale_rows, scale_columns, scores):
        hits.append(dict(
            u=float(column), v=float(row), angle=float(angle),
            scale_row=float(scale_row), scale_column=float(scale_column),
            score=float(score), ranking_score=float(score),
            # Model ROI outer radius, for display/3D neighborhood only.
            radius_px=20.02 * math.sqrt(float(scale_row) * float(scale_column)),
            center_method=ALGORITHM,
        ))
    return hits
