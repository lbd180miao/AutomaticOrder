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


def detect_image(gray, roi, min_radius=4, max_radius=20):
    # A complete fitted boundary is stronger evidence than a small texture patch.
    # Do not promote enclosing-circle fallbacks (which can be head fragments).
    hits = rivet_test.detect(gray, roi, min_radius, max_radius, include_appearance=False)
    rings = _annular_heads(gray, roi, min_radius, max_radius)
    if rings:
        return rings, {'annular_verified': len(rings)}
    verified = [hit for hit in hits
                if hit['center_method'] in ('boundary_circle_fit', 'stable_ellipse')]
    if verified:
        verified.sort(key=lambda hit: hit['ranking_score'], reverse=True)
        return verified, {'geometry_verified': len(verified)}
    return appearance_detect(gray, roi, min_radius, max_radius)


def candidate_error(hits):
    if not hits:
        return '未识别到铆钉'
    if len(hits) > 1 and hits[1]['ranking_score'] > hits[0]['ranking_score'] * .85:
        return '存在多个相近候选，请缩小 ROI'
    return ''
