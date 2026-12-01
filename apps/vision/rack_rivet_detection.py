"""Rack-specific geometry preference without changing the vendor detector."""
from .algorithms.rivet_vendor import rivet_test
from .algorithms.rivet_vendor.localize_rivets import detect_image as appearance_detect


def detect_image(gray, roi, min_radius=4, max_radius=20):
    # A complete fitted boundary is stronger evidence than a small texture patch.
    # Do not promote enclosing-circle fallbacks (which can be head fragments).
    hits = rivet_test.detect(gray, roi, min_radius, max_radius, include_appearance=False)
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
