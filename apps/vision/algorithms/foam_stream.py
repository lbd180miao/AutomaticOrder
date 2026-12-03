"""Reference-guided foam collapse inspection, independent of Django and camera I/O.

Legacy references use upright foam; four-layer references label each side
as PRESENT (half-folded normal) or MISSING (negative example). Anchor boxes contain rigid product /
fixture features, never the foam itself. Each stream/window owns its own state.
No first-frame self-learning: a clip may start with an already collapsed sheet.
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
        if confirm_frames < 2 or confirm_seconds < 0 or max_gap <= 0:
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
    def __init__(self, profile_path, *, foam_color='gray', foam_algorithm='rack_2_3'):
        if foam_algorithm not in ('rack_2_3', 'rack_4'):
            raise ValueError('无效的泡棉算法')
        self.foam_algorithm = foam_algorithm
        if foam_color not in ('gray', 'white'):
            raise ValueError('泡棉颜色只能为灰色或白色')
        self.foam_color = foam_color
        path = Path(profile_path)
        self.config = json.loads(path.read_text(encoding='utf-8'))
        if foam_algorithm == 'rack_4' and self.config.get('foam_algorithm') != 'rack_4':
            raise ValueError('四层算法必须使用半倾倒正常模板，不能使用二/三层直立模板')
        if foam_algorithm == 'rack_4' and self.config.get('presence_version') != 2:
            raise ValueError('请更新四层模板：需要逐侧标注有棉/缺棉，旧正常模板不可继续使用')
        self.width = int(self.config.get('width', 1200))
        if not 320 <= self.width <= 1600:
            raise ValueError('检测宽度须在 320~1600 之间')
        self.orb = cv2.ORB_create(nfeatures=3000, fastThreshold=7, edgeThreshold=12)
        self.matcher = cv2.BFMatcher(cv2.NORM_HAMMING)
        self.references = []
        names = None
        for view in self.config['views']:
            ref_path = Path(view['image'])
            gray = read_image(ref_path if ref_path.is_absolute() else path.parent / ref_path)
            gray = self.resize(gray)
            mask = np.zeros_like(gray)
            groups = np.zeros_like(gray)
            if len(view['anchors']) < 2:
                raise ValueError('至少示教两个刚性结构定位区域')
            for i, box in enumerate(view['anchors'], 1):
                x1, y1, x2, y2 = box_pixels(box, gray.shape)
                mask[y1:y2, x1:x2] = 255
                groups[y1:y2, x1:x2] = i
            rois = {s: box_pixels(b, gray.shape) for s, b in view['regions'].items()}
            side_labels = view.get('side_labels', {})
            if foam_algorithm == 'rack_4' and (set(side_labels) != set(rois) or
                    any(label not in ('PRESENT', 'MISSING') for label in side_labels.values())):
                raise ValueError('四层模板必须逐侧标注 PRESENT 或 MISSING')
            if not rois or any(min(x2-x1, y2-y1) < 20 for x1,y1,x2,y2 in rois.values()):
                raise ValueError('泡棉检测区域过小或未配置')
            for x1, y1, x2, y2 in rois.values():
                mask[y1:y2, x1:x2] = 0
            keypoints, descriptors = self.orb.detectAndCompute(gray, mask)
            if descriptors is None or len(keypoints) < 20:
                raise ValueError('定位区域纹理不足，请选择孔位、边框接头或标记')
            if names is not None and set(rois) != names:
                raise ValueError('不同观察位置的泡棉编号必须一致')
            names = set(rois)
            self.references.append(dict(name=view['name'], gray=gray, mask=mask, groups=groups,
                                        keypoints=keypoints, descriptors=descriptors, rois=rois, side_labels=side_labels))
        if not self.references:
            raise ValueError('请先示教正常泡棉与定位区域')
        self.temporal = TemporalDecision(sorted(names), **self.config.get('temporal', {}))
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
        if self.foam_algorithm == 'rack_4':
            # Four-layer views have few rigid features amid highly textured
            # distant backgrounds. Reserve feature capacity for the fixture.
            search_mask = np.zeros_like(gray)
            h, w = gray.shape
            search_mask[round(h*.25):round(h*.88), round(w*.30):round(w*.75)] = 255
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
            if self.foam_algorithm == 'rack_4':
                # The fixture stays nearly level in this installation. A few
                # matches on background rails must not rotate foam ROIs onto
                # an empty shelf. Require distributed rigid-feature evidence.
                group_counts = [sum(int(ref['groups'][round(y), round(x)]) == group
                                    for x, y in points) for group in (1, 2)]
                if count < 30 or abs(angle) > 3 or min(group_counts) < 5:
                    continue
            score = float(count)
            if self.foam_algorithm == 'rack_4':
                # Several explicitly taught half-folded normal shapes share
                # this fixture. Choose the closest registered normal view.
                aligned = cv2.warpAffine(gray, matrix, ref['gray'].shape[::-1],
                    flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP)
                visible = cv2.warpAffine(np.full_like(gray, 255), matrix, ref['gray'].shape[::-1],
                    flags=cv2.INTER_NEAREST | cv2.WARP_INVERSE_MAP) > 0
                anchor = (ref['mask'] > 0) & visible
                if anchor.sum() < .95 * np.count_nonzero(ref['mask']):
                    continue
                a = cv2.GaussianBlur(aligned, (5, 5), 0)[anchor].astype(float)
                b = cv2.GaussianBlur(ref['gray'], (5, 5), 0)[anchor].astype(float)
                correlation = float(np.corrcoef(a, b)[0, 1]) if min(a.std(), b.std()) > 2 else 0.
                strong_geometry = (count >= 70 and count / len(matches) >= .65 and
                                   min(group_counts) >= 25 and abs(angle) <= 1.5 and .9 <= scale <= 1.12)
                if not math.isfinite(correlation) or correlation < (.58 if strong_geometry else .65):
                    continue
                offset = np.median(aligned[anchor].astype(float) - ref['gray'][anchor])
                differences = []
                for x1, y1, x2, y2 in ref['rois'].values():
                    delta = aligned[y1:y2, x1:x2].astype(float) - offset - ref['gray'][y1:y2, x1:x2]
                    differences.append(float(np.minimum(np.abs(delta), 80).mean()))
                score = -float(np.mean(differences))
            if best is None or score > best['score']:
                best = dict(ref=ref, matrix=matrix, inliers=count, scale=scale, angle=angle, score=score)
        return best

    def process(self, image, *, timestamp, frame_id):
        started = time.perf_counter()
        if frame_id <= self.last_frame_id:
            raise ValueError('不能重复处理或倒序处理同一帧')
        gray = self.resize(image)
        registration = self._register(gray)
        details = {}
        if registration is not None:
            ref, matrix = registration['ref'], registration['matrix']
            h, w = ref['gray'].shape
            aligned = cv2.warpAffine(gray, matrix, (w, h), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP)
            aligned_color = None
            if self.foam_color == 'white':
                color = image if image.ndim == 3 else cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
                color = cv2.resize(color, (gray.shape[1], gray.shape[0]), interpolation=cv2.INTER_AREA)
                aligned_color = cv2.warpAffine(color, matrix, (w, h), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP)
            valid = cv2.warpAffine(np.full_like(gray, 255), matrix, (w, h),
                                   flags=cv2.INTER_NEAREST | cv2.WARP_INVERSE_MAP) > 0
            anchor_valid = (ref['mask'] > 0) & valid
            # Compensate modest exposure drift using ONLY rigid anchors.
            offset = float(np.median(aligned[anchor_valid].astype(float)-ref['gray'][anchor_valid]))
            for side, (x1, y1, x2, y2) in ref['rois'].items():
                region = aligned[y1:y2, x1:x2].astype(np.float32) - offset
                standard = ref['gray'][y1:y2, x1:x2].astype(np.float32)
                visible = valid[y1:y2, x1:x2]
                details[side] = (self._measure_four_layer(region, standard, visible,
                                     raw_region=aligned[y1:y2, x1:x2],
                                     reference_present=ref['side_labels'][side] == 'PRESENT',
                                     upper_border_changed=self._upper_border_change(
                                         aligned, ref['gray'], valid, (x1, y1, x2, y2), offset))
                                 if self.foam_algorithm == 'rack_4' else self._measure_white(aligned_color[y1:y2, x1:x2], visible)
                                 if self.foam_color == 'white' else self._measure(region, standard, visible))
                corners = np.float32([[x1,y1],[x2,y1],[x2,y2],[x1,y2]])
                mapped = cv2.transform(corners[None], matrix)[0]
                details[side]['polygon'] = (mapped / [gray.shape[1], gray.shape[0]]).tolist()
            pose = {k: registration[k] for k in ('inliers', 'scale', 'angle')}
            pose.update(status='REGISTERED', view=ref['name'])
        else:
            pose = {'status': 'INVALID', 'reason': '未找到可靠的产品/料架定位结构'}
        decision = self.temporal.update(float(timestamp), {s: d['observation'] for s, d in details.items()})
        self.last_frame_id = frame_id
        for side, state in decision['sides'].items():
            state.update(details.get(side, {'reason': '定位失败或不在示教观察范围'}))
        if self.foam_algorithm == 'rack_4':
            # A clear first image has a valid visual verdict even before the
            # independent temporal decision is ready to release the PLC.
            decision['frame_state'] = frame_observation(decision)
            decision['confirmation_pending'] = (decision['state'] == UNKNOWN and
                                                 decision['frame_state'] != UNKNOWN)
        decision.update(version=('foam-four-layer-v3' if self.foam_algorithm == 'rack_4' else VERSION), foam_algorithm=self.foam_algorithm, foam_color=self.foam_color, frame_id=frame_id, timestamp=timestamp, registration=pose,
                        elapsed_ms=round((time.perf_counter()-started)*1000, 2))
        return decision

    @staticmethod
    def _upper_border_change(aligned, standard, valid, box, offset):
        """Measure change in the rigid strip immediately above a four-layer ROI."""
        x1, y1, x2, y2 = box
        band_h = max(12, round((y2 - y1) * .25))
        ay1 = max(0, y1 - band_h)
        if ay1 >= y1:
            return 0.0
        vis = valid[ay1:y1, x1:x2]
        if vis.mean() < .5:
            return 0.0
        cur = cv2.GaussianBlur(aligned[ay1:y1, x1:x2].astype(np.float32) - offset, (9, 9), 0)
        ref = cv2.GaussianBlur(standard[ay1:y1, x1:x2].astype(np.float32), (9, 9), 0)
        return float(((np.abs(cur - ref) > 40) & vis).sum() / vis.sum())

    def _measure_four_layer(self, region, standard, valid, *, raw_region=None, reference_present=True,
                            upper_border_changed=0.0):
        """Compare the hanging body against a taught half-folded NORMAL sheet.

        No upright-height assumption or learning from the current clip.
        Presence is checked before template similarity. A missing upper body needs a retained lower body
        before it can be called collapse; occlusion remains UNKNOWN.
        """
        if valid.mean() < .95:
            return {'observation': UNKNOWN, 'reason': '四层泡棉区域不完整'}
        presence = self._four_layer_presence(region if raw_region is None else raw_region, valid)
        if presence['status'] == 'MISSING':
            return {'observation': FALLEN, 'defect_type': 'MISSING',
                    'reason': '泡棉主体缺失：检测区露出连续暗色空隙/料架结构', **presence}
        if presence['status'] != 'PRESENT' or not reference_present:
            return {'observation': UNKNOWN, 'defect_type': None,
                    'reason': '无法确认泡棉主体；缺棉对照不能作为正常通过依据', **presence}
        current = cv2.GaussianBlur(region, (9, 9), 0)
        reference = cv2.GaussianBlur(standard, (9, 9), 0)
        delta = np.abs(current - reference)
        changed = (delta > 40) & valid
        top_end = max(1, round(len(region) * .55))
        change = float(changed.sum() / valid.sum())
        upper_loss = float(changed[:top_end].sum() / max(1, valid[:top_end].sum()))
        lower_retained = 1 - float(changed[top_end:].sum() / max(1, valid[top_end:].sum()))
        visible_body = float(((current > 25) & (current < 245) & valid).sum() / valid.sum())
        if visible_body < .3:
            state, reason = UNKNOWN, '四层泡棉过暗、过曝或被遮挡'
        elif upper_loss >= .65 and lower_retained >= .65:
            if upper_border_changed >= .45:
                state, reason = UNKNOWN, '四层泡棉上边界外同步变化，疑似料架横梁或运动遮挡待确认'
            else:
                state, reason = FALLEN, '相对半倾倒标准，上部主体大面积丢失且下部保留'
        elif change <= .35:
            state, reason = NORMAL, '符合四层半倾倒正常形态'
        else:
            state, reason = UNKNOWN, '四层形态变化或遮挡待确认'
        return {'observation': state, 'reason': reason,
                'defect_type': 'COLLAPSED' if state == FALLEN else None, **presence,
                'changed_ratio': round(change, 4), 'upper_loss_ratio': round(upper_loss, 4),
                'lower_retained_ratio': round(lower_retained, 4), 'body_ratio': round(visible_body, 4),
                'upper_border_changed_ratio': round(float(upper_border_changed), 4)}

    @staticmethod
    def _four_layer_presence(region, valid):
        """Require material evidence independently of template similarity.

        A wide, continuous low-intensity slot exposes the fixture on the
        reviewed missing-foam example. Relative contrast tolerates exposure
        changes; a globally dark/flat field stays UNKNOWN, never missing/OK.
        Local folds and partial dark patches do not span the required width.
        A true missing-foam slot is bounded by brighter structure both above
        and below, preventing a bright descending shelf bar from turning
        uniform gray foam below it into a false dark gap.
        This check is identical for left and right and uses no clip identity.
        """
        smooth = cv2.GaussianBlur(np.asarray(region, np.float32), (5, 5), 0)
        values = smooth[valid]
        low, upper, high = np.percentile(values, [10, 75, 90])
        threshold = min(upper * .70, upper - 12)
        dark = (smooth < threshold) & valid
        row_width = dark.sum(axis=1) / np.maximum(1, valid.sum(axis=1))
        run = longest = start = end = 0
        for index, gap in enumerate(row_width >= .70):
            run = run + 1 if gap else 0
            if run > longest:
                longest, start, end = run, index - run + 1, index + 1
        slot = longest / len(region)
        bounded_slot = False
        if longest and start / len(region) >= .20 and end / len(region) <= .95:
            above = smooth[:start][valid[:start]]
            inside = smooth[start:end][valid[start:end]]
            below = smooth[end:][valid[end:]]
            if above.size and inside.size and below.size:
                wall = min(float(np.median(above)), float(np.median(below)))
                valley = float(np.median(inside))
                bounded_slot = valley <= wall * .75 and wall - valley >= 9
        if upper < 35 or low > 245 or high - low < 5:
            status = UNKNOWN
        elif slot >= .18 and upper - low >= 12 and bounded_slot:
            status = 'MISSING'
        else:
            status = 'PRESENT'
        return {'status': status, 'slot_height_ratio': round(slot, 4),
                'dark_gap_ratio': round(float(dark.sum() / valid.sum()), 4),
                'material_contrast': round(float(high - low), 2)}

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
    colors = {NORMAL:(80,210,70), FALLEN:(40,40,240), UNKNOWN:(80,210,70)}
    four_layer = result.get('foam_algorithm') == 'rack_4'
    display_state = result.get('frame_state', frame_observation(result)) if four_layer else result['state']
    for side, data in result.get('sides', {}).items():
        side_state = data.get('observation', UNKNOWN) if four_layer else data['state']
        color = colors[side_state]
        if 'polygon' in data:
            points = np.int32(np.array(data['polygon'])*[w,h])
            cv2.polylines(frame, [points], True, color, 2)
            x, y = points[0]
            label = 'MISSING NG' if side_state == FALLEN and data.get('defect_type') == 'MISSING' else ({NORMAL:'OK', FALLEN:'NG', UNKNOWN:'OK'}[side_state] if four_layer else ('OK' if side_state == UNKNOWN else side_state))
            cv2.putText(frame, f"{side}: {label}", (max(5,x), max(60,y-8)),
                        cv2.FONT_HERSHEY_SIMPLEX, .65, color, 2)
    cv2.rectangle(frame,(0,0),(w,38),(20,25,30),-1)
    label = 'MISSING NG' if display_state == FALLEN and any(
        side.get('defect_type') == 'MISSING' and side.get('observation' if four_layer else 'state') == FALLEN
        for side in result.get('sides', {}).values()) else ({NORMAL:'OK', FALLEN:'NG', UNKNOWN:'OK'}[display_state] if four_layer else ('OK' if result['state'] == UNKNOWN else result['state']))
    if four_layer:
        label = f"FRAME {label} | CONFIRM { {NORMAL:'OK', FALLEN:'NG', UNKNOWN:'OK'}[result['state']]}"
    cv2.putText(frame, f"{label} | {result['timestamp']:.2f}s | {result['elapsed_ms']:.0f}ms",
                (12,26), cv2.FONT_HERSHEY_SIMPLEX, .7, colors[display_state], 2)
    return frame
