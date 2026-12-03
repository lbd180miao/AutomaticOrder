"""Automatic two-row rivet detection; no user-drawn search boxes."""
import copy
import itertools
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
        if len(slots) > 1:
            raise ValueError('当前配方同时绑定两个3D触发，请分别设置料架1和料架2配方后再示教')
        rack_slot = slots[0] if slots else getattr(recipe, 'capture_pose_slot', None)
    slot = validate_slot(rack_slot)
    result.update(algorithm='rivet', selection_mode=MODE, rack_slot=slot,
                  selected_row='bottom' if slot == 1 else 'top', rois=[],
                  rack_layers=result.get('rack_layers', recipe.layer_count))
    if image_size is not None:
        result['imageSize'] = list(image_size)
    return result

def detect_rows(gray):
    height, width = gray.shape
    sx, sy = width / 1440., height / 1080.
    scale = min(sx, sy)
    equalized = cv2.createCLAHE(2, (8, 8)).apply(gray)
    circles = cv2.HoughCircles(cv2.GaussianBlur(equalized, (5, 5), 1), cv2.HOUGH_GRADIENT,
                              1, max(8, 22*scale), param1=70, param2=18,
                              minRadius=max(3, round(10*scale)), maxRadius=max(4, round(21*scale)))
    hits = []
    source = gray.astype(np.float32)
    angles = np.arange(64)*2*np.pi/64
    for x, y, radius in circles[0] if circles is not None else []:
        if not (100*sx < x < 1380*sx and 200*sy < y < 760*sy):
            continue
        def sample(r):
            return cv2.remap(source, (x+r*np.cos(angles)).astype(np.float32)[None, :],
                             (y+r*np.sin(angles)).astype(np.float32)[None, :], cv2.INTER_LINEAR)[0]
        inside = np.maximum.reduce([sample(radius*k) for k in (.65, .8, .95)])
        delta = inside-sample(radius*1.3)
        support, contrast = float(np.mean(delta > 8)), float(np.median(delta))
        if support < .5 or contrast < 8:
            continue
        score = support+min(contrast, 100)/100
        hits.append(dict(u=float(x), v=float(y), radius_px=float(radius),
                         score=score*50, ranking_score=score, center_method='two_row_circle',
                         angular_support=support))
    bands = [[p for p in hits if lo*sx < p['u'] < hi*sx]
             for lo, hi in ((100, 460), (550, 1000), (1150, 1380))]
    # Bound combinations on unexpectedly noisy images.
    bands = [sorted(b, key=lambda p: p['ranking_score'], reverse=True)[:24] for b in bands]
    triples = []
    for points in itertools.product(*bands):
        left, middle, right = points
        expected = left['v']+(right['v']-left['v'])*(middle['u']-left['u'])/(right['u']-left['u'])
        error = abs(middle['v']-expected)
        if error > 8*sy or abs(right['v']-left['v']) > 70*sy:
            continue
        triples.append((sum(p['ranking_score'] for p in points)-error*.12/sy, points, error))
    triples = sorted(triples, key=lambda t:t[0], reverse=True)[:160]
    pairs = []
    for top, bottom in itertools.combinations(triples, 2):
        if top[1][1]['v'] > bottom[1][1]['v']:
            top, bottom = bottom, top
        gaps = [bottom[1][i]['v']-top[1][i]['v'] for i in range(3)]
        if min(gaps) < 130*sy or max(gaps) > 280*sy:
            continue
        if max(abs(top[1][i]['u']-bottom[1][i]['u']) for i in range(3)) > 65*sx:
            continue
        pairs.append((top[0]+bottom[0], top, bottom))
    counts = dict(circle_candidates=len(hits), row_pairs=len(pairs))
    if not pairs:
        return dict(success=False, rows={}, counts=counts, error='未找到上下两排各三个共线铆钉')
    pairs.sort(key=lambda p:p[0], reverse=True)
    best = pairs[0]
    if len(pairs)>1 and best[0]-pairs[1][0] < .2:
        return dict(success=False, rows={}, counts=counts, error='存在多组相近铆钉排列，无法唯一确定上下排')
    return dict(success=True, rows={'top':list(best[1][1]), 'bottom':list(best[2][1])},
                counts=counts, line_error_px={'top':best[1][2], 'bottom':best[2][2]}, error='')

def annotate(image, detection):
    output = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR) if image.ndim == 2 else image.copy()
    for row, prefix, color in [('top', 'A', (0,220,255)), ('bottom', 'B', (0,255,70))]:
        points = (detection or {}).get('rows', {}).get(row, [])
        if len(points) != 3:
            continue
        center = lambda p: (round(p['u']), round(p['v']))
        cv2.line(output, center(points[0]), center(points[2]), color, 1, cv2.LINE_AA)
        for index, p in enumerate(points, 1):
            x,y = center(p)
            cv2.circle(output, (x,y), round(p['radius_px'])+4, color, 2, cv2.LINE_AA)
            cv2.drawMarker(output, (x,y), (0,0,255), cv2.MARKER_CROSS, 12, 1)
            label = f"{prefix}{index} ({p['u']:.1f},{p['v']:.1f})"
            pos = (max(5,min(x-70,output.shape[1]-235)), max(20,y-30))
            cv2.putText(output,label,pos,cv2.FONT_HERSHEY_SIMPLEX,.55,(0,0,0),4,cv2.LINE_AA)
            cv2.putText(output,label,pos,cv2.FONT_HERSHEY_SIMPLEX,.55,color,1,cv2.LINE_AA)
    return output
