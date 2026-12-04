"""Automatic two-row rivet detection; no user-drawn search boxes."""
import copy
import itertools
import math
import cv2
import numpy as np

MODE = 'two_rows_v1'

def recipe_config(recipe, config=None, *, rack_slot=None, image_size=None):
    from .models import PlcVisionDefaults
    from .plc_defaults import validate_slot
    result = copy.deepcopy(config if config is not None else (recipe.roi_config or {}).get('cloud_center_config') or {})
    if rack_slot is None:
        defaults = PlcVisionDefaults.objects.filter(pk=1).first()
        slots = [s for s, field in ((1, 'rack_recipe_id'), (2, 'rack_recipe_2_id'))
                 if defaults and getattr(defaults, field) == recipe.pk]
        # A layer recipe may serve both racks; automatic calls always pass their trigger slot.
        rack_slot = slots[0] if len(slots) == 1 else (
            defaults.active_rack_slot if defaults and defaults.active_rack_slot in (1, 2) else 1)
    slot = validate_slot(rack_slot)
    result.update(algorithm='rivet', selection_mode=MODE, rack_slot=slot,
                  selected_row='bottom', rois=[],
                  rack_layers=result.get('rack_layers', recipe.layer_count))
    if image_size is not None:
        result['imageSize'] = list(image_size)
    return result

def detect_rows(gray, rack_layers=4, options=None, selected_row='top'):
    from .rivet_settings import DEFAULTS
    options = dict(DEFAULTS, **(options or {}))
    if selected_row not in ('top', 'bottom'):
        raise ValueError('未知铆钉排')
    if isinstance(rack_layers, bool) or rack_layers not in (2, 3, 4):
        raise ValueError('料架层数必须为 2、3 或 4')
    row_size = rack_layers - 1
    height, width = gray.shape
    sx, sy = width / 1440., height / 1080.
    scale = min(sx, sy)
    equalized = cv2.createCLAHE(2, (8, 8)).apply(gray)
    circles = cv2.HoughCircles(cv2.GaussianBlur(equalized, (5, 5), 1), cv2.HOUGH_GRADIENT,
                              1, max(1, options['min_distance']*scale) if options['distance_enabled'] else 1,
                              param1=options['edge_threshold'] if options['custom_hough'] else 70,
                              param2=options['circle_threshold'] if options['custom_hough'] else 18,
                              minRadius=max(1, round(options['min_radius']*scale)) if options['radius_enabled'] else 1,
                              maxRadius=max(2, round(options['max_radius']*scale)) if options['radius_enabled'] else 0)
    hits = []
    source = gray.astype(np.float32)
    angles = np.arange(64)*2*np.pi/64
    for x, y, radius in circles[0] if circles is not None else []:
        def sample(r):
            return cv2.remap(source, (x+r*np.cos(angles)).astype(np.float32)[None, :],
                             (y+r*np.sin(angles)).astype(np.float32)[None, :], cv2.INTER_LINEAR)[0]
        inside = np.maximum.reduce([sample(radius*k) for k in (.65, .8, .95)])
        delta = inside-sample(radius*1.3)
        support, contrast = float(np.mean(delta > options['brightness_delta'])), float(np.median(delta))
        score = (support+max(0, min(contrast, options['brightness_cap']))/options['brightness_cap']
                 if options['brightness_enabled'] else 1.)
        hits.append(dict(u=float(x), v=float(y), radius_px=float(radius),
                         score=score*50, ranking_score=score, center_method='two_row_circle',
                         angular_support=support))
    # Geometry ranks candidates; absolute position, slope and spacing never
    # reject a detected circle. Bound the search cost on noisy full frames.
    candidates = sorted(hits, key=lambda p: p['ranking_score'], reverse=True)
    if options['candidate_limit_enabled']:
        candidates = candidates[:options['candidate_limit']]
    if math.comb(len(candidates), row_size) > 200000:
        raise ValueError('二维候选组合超过计算预算，请启用候选数量截断或收紧找圆参数')
    candidates.sort(key=lambda p: p['u'])
    triples = []
    for points in itertools.combinations(candidates, row_size):
        error = spacing_error = 0.
        if row_size == 3:
            left, middle, right = points
            dx, dy = right['u']-left['u'], right['v']-left['v']
            length = max(float(np.hypot(dx, dy)), 1e-6)
            error = abs(dx*(middle['v']-left['v'])-dy*(middle['u']-left['u']))/length
            spacing_error = abs(np.hypot(middle['u']-left['u'], middle['v']-left['v'])
                                - np.hypot(right['u']-middle['u'], right['v']-middle['v']))/length
        radius = max(float(np.mean([p['radius_px'] for p in points])), 1.)
        score = sum(p['ranking_score'] for p in points)
        if options['geometry_enabled']:
            score -= error/radius+spacing_error
        triples.append((score, points, error))
    triples = sorted(triples, key=lambda t:t[0], reverse=True)
    if options['combination_limit_enabled']:
        triples = triples[:options['combination_limit']]
    if not options['require_both_rows']:
        if not triples:
            return dict(success=False, rows={}, counts=dict(circle_candidates=len(hits), row_pairs=0),
                        error=f'未找到目标排所需的 {row_size} 个铆钉候选')
        # Position is a soft preference when only one row is requested.
        def single_score(item):
            y = sum(p['v'] for p in item[1])/row_size/height
            return item[0] + (1-y if selected_row == 'top' else y)
        best = max(triples, key=single_score)
        if options['min_score_enabled'] and best[0]/row_size < options['min_score']:
            return dict(success=False, rows={}, counts=dict(circle_candidates=len(hits), row_pairs=0),
                        error='目标排评分低于设置的最低平均排列评分')
        return dict(success=True, rows={selected_row:list(best[1])},
                    counts=dict(circle_candidates=len(hits), row_pairs=0),
                    line_error_px={selected_row:best[2]}, error='')
    if math.comb(len(triples), 2) > 1000000:
        raise ValueError('二维行配对超过计算预算，请启用组合数量截断')
    pairs = []
    for top, bottom in itertools.combinations(triples, 2):
        if {id(p) for p in top[1]} & {id(p) for p in bottom[1]}:
            continue
        if sum(p['v'] for p in top[1]) > sum(p['v'] for p in bottom[1]):
            top, bottom = bottom, top
        gaps = [bottom[1][i]['v']-top[1][i]['v'] for i in range(row_size)]
        # Preserve top/bottom identity and never reuse a circle in both rows.
        if min(gaps) <= 0:
            continue
        consistency = (max(gaps)-min(gaps))/max(float(np.mean(gaps)), 1.)
        pairs.append((top[0]+bottom[0]-(consistency if options['geometry_enabled'] else 0), top, bottom))
    counts = dict(circle_candidates=len(hits), row_pairs=len(pairs))
    if not pairs:
        return dict(success=False, rows={}, counts=counts,
                    error=f'未找到可组成上下两排各 {row_size} 个的 {2*row_size} 个独立铆钉候选')
    pairs.sort(key=lambda p:p[0], reverse=True)
    best = pairs[0]
    if options['min_score_enabled'] and best[0]/(2*row_size) < options['min_score']:
        return dict(success=False, rows={}, counts=counts, error='双排评分低于设置的最低平均排列评分')
    return dict(success=True, rows={'top':list(best[1][1]), 'bottom':list(best[2][1])},
                counts=counts, line_error_px={'top':best[1][2], 'bottom':best[2][2]}, error='')

def annotate(image, detection):
    output = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR) if image.ndim == 2 else image.copy()
    for row, prefix, color in [('top', 'A', (0,220,255)), ('bottom', 'B', (0,255,70))]:
        points = (detection or {}).get('rows', {}).get(row, [])
        if not points:
            continue
        center = lambda p: (round(p['u']), round(p['v']))
        if len(points) > 1:
            cv2.line(output, center(points[0]), center(points[-1]), color, 1, cv2.LINE_AA)
        for index, p in enumerate(points, 1):
            x,y = center(p)
            cv2.circle(output, (x,y), round(p['radius_px'])+4, color, 2, cv2.LINE_AA)
            cv2.drawMarker(output, (x,y), (0,0,255), cv2.MARKER_CROSS, 12, 1)
            label = f"{prefix}{index} ({p['u']:.1f},{p['v']:.1f})"
            pos = (max(5,min(x-70,output.shape[1]-235)), max(20,y-30))
            cv2.putText(output,label,pos,cv2.FONT_HERSHEY_SIMPLEX,.55,(0,0,0),4,cv2.LINE_AA)
            cv2.putText(output,label,pos,cv2.FONT_HERSHEY_SIMPLEX,.55,color,1,cv2.LINE_AA)
    return output
