"""Rack-specific geometry preference without changing the vendor detector."""
import cv2
import numpy as np

from .algorithms.rivet_vendor import rivet_test
from .algorithms.rivet_vendor.localize_rivets import detect_image as appearance_detect


def _annular_heads(gray, roi, min_radius, max_radius):
    """Fit complete metal rings at several levels, including dim heads.

    Hough seeds and a single bright-component threshold can miss a ring or
    merge it with a strap. Require a compact outer boundary, a central hole,
    and a stable center across thresholds; never fit a cropped strap fragment.
    """
    x, y, w, h = map(int, roi)
    patch = cv2.GaussianBlur(gray[y:y+h, x:x+w], (3, 3), 0)
    tracks = []
    for threshold in range(20, 246, 5):
        contours, hierarchy = cv2.findContours(
            (patch > threshold).astype('uint8'), cv2.RETR_CCOMP, cv2.CHAIN_APPROX_NONE)
        if hierarchy is None:
            continue
        for index, contour in enumerate(contours):
            if hierarchy[0, index, 3] != -1 or len(contour) < 12:
                continue
            left, top, width, height = cv2.boundingRect(contour)
            if (min(left, top, w-left-width, h-top-height) < 2
                    or max(width, height) > 2*max_radius+3):
                continue
            area = cv2.contourArea(contour)
            perimeter = cv2.arcLength(contour, True)
            if area < 30 or 4*np.pi*area/max(perimeter**2, 1) < .65:
                continue
            boundary = contour.reshape(-1, 2).astype(float)
            origin = boundary.mean(0)
            q = boundary-origin
            coeff, _, rank, _ = np.linalg.lstsq(
                np.c_[2*q, np.ones(len(q))], (q*q).sum(1), rcond=None)
            center = origin+coeff[:2]
            distances = np.linalg.norm(boundary-center, axis=1)
            radius = float(distances.mean())
            rms = float(np.sqrt(np.mean((distances-radius)**2)))
            if rank != 3 or not min_radius <= radius <= max_radius or rms > .12*radius:
                continue
            child = hierarchy[0, index, 2]
            hole_ok = False
            while child >= 0:
                hole = contours[child]
                moments = cv2.moments(hole)
                if .06*area <= moments['m00'] <= .65*area:
                    hole_center = np.array([moments['m10'], moments['m01']])/moments['m00']
                    if np.linalg.norm(hole_center-center) < .35*radius:
                        hole_ok = True
                        break
                child = hierarchy[0, child, 0]
            if not hole_ok:
                continue
            track = next((t for t in tracks if t[-1][0] == threshold-5
                          and np.linalg.norm(t[-1][1]-center) < 1.5
                          and .8 < radius/t[-1][2] < 1.15), None)
            item = (threshold, center, radius, rms)
            if track is None:
                tracks.append([item])
            else:
                track.append(item)
    hits = []
    for track in sorted(tracks, key=len, reverse=True):
        if len(track) < 3:
            continue
        # Use the roundest of the lower thresholds: weak pixels can pull the
        # first boundary sideways, while high thresholds shrink to highlights.
        _, center, radius, rms = min(track[:max(1, len(track)//2)], key=lambda p: p[3]/p[2])
        u, v = center
        if any(np.hypot(u+x-hit['u'], v+y-hit['v']) < max(radius, hit['radius_px']) for hit in hits):
            continue
        yy, xx = np.indices(patch.shape)
        distance = np.hypot(xx-u, yy-v)
        ring = patch[(distance > .55*radius) & (distance < .9*radius)]
        background = patch[(distance > 1.2*radius) & (distance < 1.6*radius)]
        if not len(background) or not len(ring):
            continue
        contrast = float(np.median(ring)-np.median(background))
        if contrast < 8:
            continue
        hits.append(dict(u=float(u+x), v=float(v+y), radius_px=radius,
                         score=float(min(100, 50+contrast)), ranking_score=float(100+min(contrast, 100)),
                         contrast=contrast, center_method='stable_annular_boundary',
                         center_rechecked=True, boundary_rms_px=rms, threshold_support=len(track)))
    return sorted(hits, key=lambda hit: hit['ranking_score'], reverse=True)


def _dark_heads(gray, roi, min_radius, max_radius):
    """Fallback: persistent closed dark core surrounded by a radial metal rim.

    Work in original intensities: contrast enhancement alone can turn noise
    into circles. Require angular support and an exterior background as well.
    """
    x, y, w, h = map(int, roi)
    patch = cv2.GaussianBlur(gray[y:y+h, x:x+w], (3, 3), 0)
    tracks = []
    for threshold in range(10, 181, 3):
        contours, _ = cv2.findContours((patch < threshold).astype('uint8'),
                                      cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
        for contour in contours:
            if len(contour) < 12 or cv2.contourArea(contour) < 20:
                continue
            (u, v), (a, b), _ = cv2.fitEllipse(contour)
            area = cv2.contourArea(contour)
            if not (3 <= min(a, b) and max(a, b) <= 1.5*max_radius
                    and min(a, b)/max(a, b) >= .6
                    and .8 <= area/(np.pi*a*b/4) <= 1.15):
                continue
            core = (a+b)/4
            angles = np.arange(32)*2*np.pi/32
            def sample(radius):
                return cv2.remap(patch.astype(np.float32),
                                 (u+radius*np.cos(angles)).astype(np.float32)[None, :],
                                 (v+radius*np.sin(angles)).astype(np.float32)[None, :],
                                 cv2.INTER_LINEAR)[0]
            radii = np.arange(max(min_radius*.7, core*1.4), max_radius*.85, .5)
            if not len(radii):
                continue
            profiles = [sample(r) for r in radii]
            index = int(np.argmax([np.percentile(p, 25) for p in profiles]))
            radius = float(radii[index]/.75)
            if not min_radius <= radius <= max_radius or min(u, v, w-1-u, h-1-v) < 1.6*radius:
                continue
            rim, outside, inside = profiles[index], sample(1.5*radius), sample(.5*core)
            if (np.mean(rim-inside > 10) < .85 or np.mean(rim-outside > 5) < .65
                    or np.median(rim-outside) < 8):
                continue
            item = (threshold, np.array([u, v]), radius)
            track = next((t for t in tracks if t[-1][0] == threshold-3
                          and np.linalg.norm(t[-1][1]-item[1]) < 1
                          and abs(t[-1][2]-radius) < 2), None)
            if track is None:
                tracks.append([item])
            else:
                track.append(item)
    hits = []
    for track in sorted(tracks, key=len, reverse=True):
        if len(track) < 3:
            continue
        center = np.median([p[1] for p in track], axis=0)
        radius = float(np.median([p[2] for p in track]))
        u, v = center + [x, y]
        if any(np.hypot(u-p['u'], v-p['v']) < radius for p in hits):
            continue
        hits.append(dict(u=float(u), v=float(v), radius_px=radius,
                         score=60., ranking_score=60., center_method='dark_core_radial_rim',
                         center_rechecked=True, threshold_support=len(track)))
    return hits


def detect_image(gray, roi, min_radius=4, max_radius=20):
    # A complete fitted boundary is stronger evidence than a small texture patch.
    # Run the fast annular ring detector first; only invoke Hough/ellipse scan if needed.
    rings = _annular_heads(gray, roi, min_radius, max_radius)
    if rings:
        return rings, {'annular_verified': len(rings)}
    hits = rivet_test.detect(gray, roi, min_radius, max_radius, include_appearance=False)
    verified = [hit for hit in hits
                if hit['center_method'] in ('boundary_circle_fit', 'stable_ellipse')]
    # A crescent reflection on a dark head can itself fit a stable ellipse.
    # Prefer the surrounding, angularly supported rim over that local highlight.
    dark = _dark_heads(gray, roi, min_radius, max_radius)
    if dark:
        verified = [hit for hit in verified if not (
            hit['center_method'] == 'stable_ellipse' and any(
                np.hypot(hit['u']-head['u'], hit['v']-head['v']) < 1.5*head['radius_px']
                for head in dark))]
        for head in dark:
            if not any(np.hypot(hit['u']-head['u'], hit['v']-head['v']) < head['radius_px']
                       for hit in verified):
                verified.append(head)
    if verified:
        verified.sort(key=lambda hit: hit['ranking_score'], reverse=True)
        return verified, {'geometry_verified': len(verified)}
    appearance, counts = appearance_detect(gray, roi, min_radius, max_radius)
    if appearance:
        return appearance, counts
    counts['dark_verified'] = len(dark)
    return dark, counts


def candidate_error(hits):
    if not hits:
        return '未识别到铆钉'
    if len(hits) > 1 and hits[1]['ranking_score'] > hits[0]['ranking_score'] * .85:
        return '存在多个相近候选，请缩小 ROI'
    return ''
