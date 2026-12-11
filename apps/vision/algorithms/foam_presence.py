"""Direct material-presence checks in the fixed camera's left/right fields.

No rack registration, shape standard, completeness or collapse measurement.
This is an appearance heuristic for the installed gray/white foam camera,
not a general semantic object detector.
"""
import cv2
import numpy as np


VERSION = 'foam-presence-v3'
REGIONS = {'left': (.05, .42, .45, .82), 'right': (.60, .42, .95, .82)}
MIN_PRESENCE_RATIO = .12
SURFACE_GRADIENT_LIMIT = 2.


def inspect_presence(image, color):
    """Find a substantial neutral, locally smooth material patch on each side.

    Fixed broad search fields separate the two sides. Background can still be
    visible inside them, so neutral color alone is insufficient. Shape/coverage against a standard is never
    used. Exposure failures remain unconfirmed rather than becoming an OK.
    """
    h, w = image.shape[:2]
    image = cv2.resize(image, (600, max(1, round(h * 600 / w))), interpolation=cv2.INTER_AREA)
    if image.ndim == 2:
        image = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    results = {}
    h, w = gray.shape
    for side, box in REGIONS.items():
        x1, y1, x2, y2 = [round(v*d) for v, d in zip(box, (w, h, w, h))]
        roi = gray[y1:y2, x1:x2]
        colors = hsv[y1:y2, x1:x2]
        polygon = [[box[0], box[1]], [box[2], box[1]], [box[2], box[3]], [box[0], box[3]]]
        low, high = np.percentile(roi, (5, 95))
        if high < 35 or low > 245 or high-low < 5:
            results[side] = dict(observation='UNKNOWN', reason='画面过暗、过曝或缺少可区分的材质证据',
                                 polygon=polygon, presence_ratio=0., defect_type=None)
            continue
        smooth = cv2.GaussianBlur(roi, (5, 5), 0).astype(np.float32)
        gx = cv2.Sobel(smooth, cv2.CV_32F, 1, 0, ksize=3) / 8
        gy = cv2.Sobel(smooth, cv2.CV_32F, 0, 1, ksize=3) / 8
        # Gray foam in shadow can be near 20/255; whole-field exposure and
        # contrast checks above still reject blackouts and uniform dark fields.
        neutral = (colors[:, :, 1] <= 70) & (colors[:, :, 2] >= (140 if color == 'white' else 20)) & (colors[:, :, 2] < 249)
        # Require a continuous low-gradient surface, rather than joining gray
        # rails, floor reflections and background through weak edge bridges.
        # At the canonical 600px width, the former limit of 9 admitted those
        # bridges even in an empty rack. Keep the area requirement unchanged;
        # this check concerns surface continuity, not uprightness or shape.
        material = (neutral & (cv2.magnitude(gx, gy) < SURFACE_GRADIENT_LIMIT)).astype(np.uint8)
        material = cv2.morphologyEx(material, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
        count, labels, stats, _ = cv2.connectedComponentsWithStats(material)
        candidates = []
        flat_candidate = False
        for index, s in enumerate(stats[1:], 1):
            if s[cv2.CC_STAT_WIDTH] < .20*roi.shape[1] or s[cv2.CC_STAT_HEIGHT] < .20*roi.shape[0]:
                continue
            # A plain backing patch is not material evidence, even when the
            # surrounding search field has contrast from rails/background.
            values = roi[labels == index]
            p10, p90 = np.percentile(values, (10, 90))
            if p90-p10 < 5:
                flat_candidate = True
                continue
            candidates.append(s)
        area = max((int(s[cv2.CC_STAT_AREA]) for s in candidates), default=0)
        ratio = area / roi.size
        present = ratio >= MIN_PRESENCE_RATIO
        uncertain = not present and flat_candidate
        results[side] = dict(observation='NORMAL' if present else 'UNKNOWN' if uncertain else 'FALLEN',
                             reason='检测到连续泡棉候选表面，仅判断有无' if present else '纯色区域缺少泡棉材质证据' if uncertain else '该侧未检测到足够的连续泡棉表面',
                             polygon=polygon, presence_ratio=round(ratio, 4),
                             defect_type=None if present or uncertain else 'MISSING')
    return results
