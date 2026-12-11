"""Foam stream inspection, independent of Django and camera I/O.

All two/three/four/five-layer recipes check only material presence in the two camera fields.
Each stream/window owns its temporal state.
"""
from collections import deque
import json
import math
from pathlib import Path
import time

import cv2
import numpy as np

VERSION = 'foam-collapse-stream-v1'
NORMAL, FALLEN, UNKNOWN = 'NORMAL', 'FALLEN', 'UNKNOWN'


def read_image(path):
    image = cv2.imdecode(np.frombuffer(Path(path).read_bytes(), np.uint8), cv2.IMREAD_GRAYSCALE)
    if image is None:
        raise ValueError(f'无法读取标准图：{path}')
    return image


def box_pixels(box, shape):
    if len(box) != 4 or not all(math.isfinite(float(x)) and 0 <= x <= 1 for x in box):
        raise ValueError('ROI 必须是四个 0~1 的比例坐标')
    x1, y1, x2, y2 = box
    if x2 <= x1 or y2 <= y1:
        raise ValueError('ROI 宽高必须大于零')
    h, w = shape[:2]
    return tuple(round(v * dim) for v, dim in zip(box, (w, h, w, h)))


class TemporalDecision:
    """Consecutive evidence for the current frame; preserve first NG timestamps."""
    def __init__(self, names, confirm_frames=3, confirm_seconds=.3, max_gap=1.):
        if confirm_frames < 1 or confirm_seconds < 0 or max_gap <= 0:
            raise ValueError('无效的多帧确认参数')
        self.names = tuple(names)
        self.confirm_frames, self.confirm_seconds, self.max_gap = confirm_frames, confirm_seconds, max_gap
        self.reset()

    def reset(self):
        self.history = {s: deque(maxlen=self.confirm_frames) for s in self.names}
        self.since = {}
        self.latched = set()
        self.last_time = None
        self.first_ng = {}

    def update(self, timestamp, observations):
        if not math.isfinite(timestamp) or (self.last_time is not None and timestamp <= self.last_time):
            raise ValueError('帧时间戳必须严格递增，跳转或换视频需重置检测会话')
        if self.last_time is not None and timestamp - self.last_time > self.max_gap:
            for history in self.history.values():
                history.clear()
            self.since.clear()
        self.last_time = timestamp
        results = {}
        for name in self.names:
            state = observations.get(name, UNKNOWN)
            history = self.history[name]
            if state == UNKNOWN or (history and history[-1][1] != state):
                history.clear()
                self.since.pop(name, None)
            if state != UNKNOWN:
                self.since.setdefault(name, timestamp)
                history.append((timestamp, state))
            confirmed = (len(history) == self.confirm_frames and
                         timestamp - self.since[name] + 1e-6 >= self.confirm_seconds)
            current = state if confirmed else UNKNOWN
            if current == FALLEN:
                self.latched.add(name)
                self.first_ng.setdefault(name, timestamp)
            results[name] = {'observation': state, 'state': current,
                             'votes': len(history), 'ng_latched': name in self.latched}
        overall = FALLEN if any(v['state'] == FALLEN for v in results.values()) else (
            NORMAL if all(v['state'] == NORMAL for v in results.values()) else UNKNOWN)
        return {'state': overall, 'sides': results, 'first_ng': dict(self.first_ng)}


class FoamStreamInspector:
    """One instance per clip or production window; process() performs no file writes."""
    def __init__(self, profile_path, *, foam_color='gray', foam_algorithm='rack_2_3', single_frame=False):
        if foam_algorithm not in ('rack_2_3', 'rack_4', 'rack_5'):
            raise ValueError('无效的泡棉算法')
        self.foam_algorithm = foam_algorithm
        if foam_color not in ('gray', 'white'):
            raise ValueError('泡棉颜色只能为灰色或白色')
        self.foam_color = foam_color
        # Both persisted recipe values now use the same presence-only rule.
        # Keep profile_path in the API for compatibility; no template is read.
        self.width = 1200
        self.references = []
        self.temporal = TemporalDecision(
            ('left', 'right'), confirm_frames=1 if single_frame else 3,
            confirm_seconds=0 if single_frame else .3,
        )
        self.last_frame_id = -1

    def resize(self, image):
        if image is None or image.size == 0 or image.dtype != np.uint8:
            raise ValueError('需要非空的 8 位相机图像')
        if image.ndim == 3:
            image = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        return cv2.resize(image, (self.width, round(image.shape[0] * self.width / image.shape[1])),
                          interpolation=cv2.INTER_AREA)

    def reset(self):
        self.temporal.reset()
        self.last_frame_id = -1

    def _register(self, gray):
        search_mask = None
        keypoints, descriptors = self.orb.detectAndCompute(gray, search_mask)
        if descriptors is None or len(descriptors) < 2:
            return None
        best = None
        for ref in self.references:
            pairs = self.matcher.knnMatch(ref['descriptors'], descriptors, k=2)
            matches = [p[0] for p in pairs if len(p) == 2 and p[0].distance < .75*p[1].distance]
            # A destination feature must not vote multiple times.
            unique = {}
            for match in sorted(matches, key=lambda m: m.distance):
                unique.setdefault(match.trainIdx, match)
            matches = list(unique.values())
            if len(matches) < 12:
                continue
            src = np.float32([ref['keypoints'][m.queryIdx].pt for m in matches])
            dst = np.float32([keypoints[m.trainIdx].pt for m in matches])
            matrix, inliers = cv2.estimateAffinePartial2D(src, dst, method=cv2.RANSAC,
                                                         ransacReprojThreshold=3)
            if matrix is None:
                continue
            good = inliers.ravel().astype(bool)
            count = int(good.sum())
            scale = float(np.hypot(matrix[0, 0], matrix[0, 1]))
            angle = math.degrees(math.atan2(matrix[1, 0], matrix[0, 0]))
            points = src[good]
            groups = {int(ref['groups'][round(y), round(x)]) for x, y in points}
            if (count < 12 or count/len(matches) < .35 or not .8 <= scale <= 1.25 or
                    abs(angle) > 10 or len(groups - {0}) < 2 or np.ptp(points, axis=0).max() < .12*self.width):
                continue
            score = float(count)
            if best is None or score > best['score']:
                best = dict(ref=ref, matrix=matrix, inliers=count, scale=scale, angle=angle, score=score)
        return best

    def process(self, image, *, timestamp, frame_id):
        started = time.perf_counter()
        if frame_id <= self.last_frame_id:
            raise ValueError('不能重复处理或倒序处理同一帧')
        gray = self.resize(image)
        from .foam_presence import inspect_presence, VERSION as presence_version
        details = inspect_presence(image, self.foam_color)
        decision = self.temporal.update(float(timestamp), {s: d['observation'] for s, d in details.items()})
        self.last_frame_id = frame_id
        for side, data in decision['sides'].items():
            data.update(details[side])
        decision['frame_state'] = frame_observation(decision)
        decision['confirmation_pending'] = decision['state'] == UNKNOWN and decision['frame_state'] != UNKNOWN
        decision.update(version=presence_version, foam_algorithm=self.foam_algorithm, foam_color=self.foam_color,
                        detection_mode='presence_only', frame_id=frame_id, timestamp=timestamp,
                        registration={'status': 'NOT_REQUIRED', 'reason': '仅检查左右泡棉有无，无需料架定位'},
                        elapsed_ms=round((time.perf_counter()-started)*1000, 2))
        return decision

    def _measure_white(self, region, valid):
        """White foam: retain a lower body and require loss of the upright top.

        Unlike gray foam, a bright backing is not collapse evidence. Inspect
        neutral bright material directly; absent/occluded bodies remain UNKNOWN.
        Geometry comes from the installation's existing stream configuration.
        """
        top_end = max(1, round(len(region) * .4))
        if valid.mean() < .85 or valid[:top_end].mean() < .9:
            return {'observation': UNKNOWN, 'reason': '泡棉检测区域不完整'}
        hsv = cv2.cvtColor(region, cv2.COLOR_BGR2HSV)
        white = ((hsv[:, :, 1] <= 70) & (hsv[:, :, 2] >= 160) & valid).astype(np.uint8)
        white = cv2.morphologyEx(white, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        count, labels, stats, _ = cv2.connectedComponentsWithStats(white)
        body = labels == (1 + np.argmax(stats[1:, cv2.CC_STAT_AREA])) if count > 1 else np.zeros_like(valid)
        top = float((body[:top_end] & valid[:top_end]).sum() / valid[:top_end].sum())
        lower = float((body[top_end:] & valid[top_end:]).sum() / max(1, valid[top_end:].sum()))
        dark_top = float(((hsv[:top_end, :, 2] < 110) & valid[:top_end]).sum() / valid[:top_end].sum())
        blown = float(((hsv[:, :, 2] >= 250) & valid).sum() / valid.sum())
        # A bright field filling the search region is not evidence of a foam
        # body. Require an internal material boundary with brightness contrast.
        coverage = float((body & valid).sum() / valid.sum())
        outside = valid & ~body
        contrast = (float(np.median(hsv[:, :, 2][body & valid])) -
                    float(np.median(hsv[:, :, 2][outside]))) if body.any() and outside.any() else 0.0
        bounded_body = .04 <= coverage <= .95 and contrast >= 25
        if blown > .8:
            state, reason = UNKNOWN, '画面过曝，无法确认白色泡棉形态'
        elif not bounded_body:
            state, reason = UNKNOWN, '缺少可区分背景的泡棉边界，无法确认白色泡棉形态'
        elif top >= .55 and lower >= .55:
            state, reason = NORMAL, '白色泡棉上下展开区域连续，未见倒伏特征'
        elif top < .2 and lower >= .35 and dark_top >= .4:
            state, reason = FALLEN, '白色泡棉上部展开区域丢失，下部主体仍可见'
        else:
            state, reason = UNKNOWN, '白色泡棉形态证据不足或主体不可见'
        return {'observation': state, 'reason': reason, 'top_white_ratio': round(top, 4),
                'lower_white_ratio': round(lower, 4), 'top_dark_ratio': round(dark_top, 4),
                'body_coverage': round(coverage, 4), 'body_contrast': round(contrast, 2)}

    def _measure(self, region, standard, valid):
        top_end = max(1, round(len(region)*.4))
        if valid.mean() < .85 or valid[:top_end].mean() < .9:
            return {'observation': UNKNOWN, 'reason': '泡棉检测区域不完整'}
        delta = region - standard
        threshold = float(self.config.get('gray_difference', 30))
        bright = (delta > threshold) & valid
        changed = (np.abs(delta) > threshold) & valid
        exposed = float(bright.sum()/valid.sum())
        top_exposed = float(bright[:top_end].sum()/valid[:top_end].sum())
        top_changed = float(changed[:top_end].sum()/valid[:top_end].sum())
        upper = float(np.percentile(standard, 95) + threshold)
        foam = ((region > 25) & (region < upper) & valid).astype(np.uint8)
        foam = cv2.morphologyEx(foam, cv2.MORPH_OPEN, np.ones((3,3), np.uint8))
        contours, _ = cv2.findContours(foam, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        area = max((cv2.contourArea(c) for c in contours), default=0) / valid.sum()
        # Bright backing + loss of the upright upper area is evidence of collapse.
        # Darkness alone (shadow, dark foam, blackout) must never become NG.
        if exposed >= .08 and top_exposed >= .15 and top_changed >= .25 and area >= .04:
            observation, reason = FALLEN, '上部展开区域丢失，背板露出，泡棉发生倒伏/折叠'
        elif exposed < .04 and area >= .65:
            observation, reason = NORMAL, '展开区域保持，未见倒伏特征'
        else:
            observation, reason = UNKNOWN, '形态变化待确认或泡棉不可见'
        return {'observation': observation, 'reason': reason, 'exposed_ratio': round(exposed,4),
                'top_exposed_ratio': round(top_exposed,4), 'top_changed_ratio': round(top_changed,4),
                'foam_area_ratio': round(float(area),4)}


class RecordingWindowDecision:
    """Keep confirmed evidence while a rack passes through the camera view.

    This is a recording verdict, never a replacement for the current frame's
    visibility. Any confirmed NG wins, including after a normal observation.
    Unresolved NG evidence prevents an earlier normal frame from passing
    the window; confirmed normal can clear a transient unconfirmed suspicion.
    """
    def __init__(self):
        self.normal = self.fallen = self.last = None
        self.frames = self.unknown_frames = 0
        self.pending_ng = None

    def update(self, result, preview=None):
        self.frames += 1
        self.last = (result, preview)
        self.unknown_frames += result['state'] == UNKNOWN
        if result['state'] == FALLEN:
            self.fallen = (result, preview)
        elif result['state'] == NORMAL:
            self.normal = (result, preview)
            self.pending_ng = None
        elif any(side.get('observation') == FALLEN for side in result.get('sides', {}).values()):
            # Do not let an earlier OK hide a later unresolved missing/collapsed sheet.
            self.pending_ng = (result, preview)

    def finish(self):
        if self.last is None:
            raise ValueError('录像没有有效帧')
        result, preview = self.fallen or self.pending_ng or self.normal or self.last
        result = dict(result)
        result['window'] = {'frames': self.frames, 'unknown_frames': self.unknown_frames,
                            'last_frame_state': self.last[0]['state'],
                            'evidence_frame_id': result.get('frame_id'),
                            'policy': 'confirmed_ng_then_unresolved_ng_then_confirmed_normal'}
        return result, preview


FourLayerWindowDecision = RecordingWindowDecision


def frame_observation(result):
    """Aggregate single-frame evidence without changing confirmed state."""
    sides = result.get('sides', {})
    observations = [sides.get(name, {}).get('observation', UNKNOWN) for name in ('left', 'right')]
    if FALLEN in observations:
        return FALLEN
    return NORMAL if all(state == NORMAL for state in observations) else UNKNOWN


def annotate(image, result):
    frame = image.copy()
    if frame.ndim == 2:
        frame = cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)
    h, w = frame.shape[:2]
    colors = {NORMAL:(80,210,70), FALLEN:(40,40,240), UNKNOWN:(40,40,240)}
    display_state = result['state']
    labels = {NORMAL: 'OK', FALLEN: 'NG', UNKNOWN: 'NG - UNRECOGNIZED'}
    for side, data in result.get('sides', {}).items():
        side_state = data.get('state', UNKNOWN)
        color = colors[side_state]
        if 'polygon' in data:
            points = np.int32(np.array(data['polygon'])*[w,h])
            cv2.polylines(frame, [points], True, color, 2)
            x, y = points[0]
            label = 'MISSING NG' if data.get('defect_type') == 'MISSING' else labels[side_state]
            cv2.putText(frame, f"{side}: {label}", (max(5,x), max(60,y-8)),
                        cv2.FONT_HERSHEY_SIMPLEX, .65, color, 2)
    cv2.rectangle(frame,(0,0),(w,38),(20,25,30),-1)
    label = labels[display_state]
    cv2.putText(frame, f"{label} | {result['timestamp']:.2f}s | {result['elapsed_ms']:.0f}ms",
                (12,26), cv2.FONT_HERSHEY_SIMPLEX, .7, colors[display_state], 2)
    return frame
