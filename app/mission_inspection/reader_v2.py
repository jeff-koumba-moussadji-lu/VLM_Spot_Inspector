"""Mission reader corrections around the installed classical/Qwen engine.

No ground-truth labels are loaded. VLM receives the registered target pixels;
marks are projected back from classical evidence to the captured image and are
suppressed whenever that evidence does not support the returned candidate.
"""
import copy
import hashlib
import json
import math
import time
from pathlib import Path


def numeric(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def unit_key(value):
    return ''.join(str(value).lower().split()) if isinstance(value, str) else None


def checked_evidence(evidence, expected_unit, physical_range=None):
    result = copy.deepcopy(evidence)
    value = result.get('value')
    if value is None:
        return result
    reason = None
    if not numeric(value):
        reason = 'Reader returned a non-finite or non-numeric measurement'
    elif unit_key(result.get('unit')) != unit_key(expected_unit):
        reason = 'Reader unit does not match the commissioned unit'
    elif physical_range is not None:
        if len(physical_range) != 2 or not all(numeric(v) for v in physical_range) or physical_range[0] >= physical_range[1]:
            raise ValueError('Invalid commissioned physical range')
        if not physical_range[0] <= value <= physical_range[1]:
            reason = 'Measurement lies outside the commissioned physical scale; no clamping'
    if reason:
        # Preserve the rejected value as diagnostic evidence, never as a reading.
        result['rejected_value'] = str(value) if not numeric(value) else value
        result['value'] = None
        result['reason'] = reason
        result.pop('marks', None)
        result.pop('box', None)
    return result


def roi_pixels(roi, width, height):
    if len(roi) != 4 or not all(numeric(x) for x in roi):
        raise ValueError('ROI must contain four finite normalized coordinates')
    x0, y0, x1, y1 = roi
    if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
        raise ValueError('ROI is outside the commissioned view')
    return [int(x0 * width), int(y0 * height), max(int(x0 * width) + 1, int(x1 * width)),
            max(int(y0 * height) + 1, int(y1 * height))]


def target_pixels(source, asset, row, reference_size=None, warp=None):
    """Use the SAME registration and ROI as the classical measurement.

    ``warp`` is cv2.warpPerspective in production; injection allows geometry
    regression tests without installing the inference stack.
    """
    alignment = row.get('alignment') or {}
    working = source
    if asset.get('reference_image'):
        if alignment.get('method') == 'same reference pixels':
            pass
        elif alignment.get('matrix') is not None and reference_size and warp:
            import numpy as np
            matrix = np.asarray(alignment['matrix'], dtype=float)
            if matrix.shape != (3, 3) or not np.isfinite(matrix).all():
                raise ValueError('Invalid registration matrix')
            working = warp(source, matrix, tuple(reference_size), borderValue=(255, 255, 255))
        else:
            raise ValueError('A commissioned reference exists but registration is unavailable')
    h, w = working.shape[:2]
    roi = asset.get('roi', [0, 0, 1, 1])
    selection = 'commissioned_roi'
    # Historical calibrated dials often have a full-frame ROI. The pivot and
    # scale anchors locate the dial independently of its live reading; use them
    # to exclude unrelated instruments from the VLM image.
    if list(roi) == [0, 0, 1, 1] and asset.get('calibration'):
        cal = asset['calibration']
        center = cal.get('center')
        anchors = [point.get('point') for point in cal.get('scale_points', [])]
        if len(anchors) < 2 or any(not isinstance(point, (list, tuple)) or len(point) != 2
                                   or not all(numeric(v) and 0 <= v <= 1 for v in point)
                                   for point in [center] + anchors):
            raise ValueError('Dial crop requires a finite normalized pivot and scale anchors')
        cx, cy = center
        radii = [math.hypot((point[0] - cx) * w, (point[1] - cy) * h) for point in anchors]
        if any(radius <= 0 for radius in radii):
            raise ValueError('Dial scale anchors cannot coincide with the pivot')
        padding = max(radii) * 1.2
        # Do not silently clip an incomplete calibrated dial to the image border.
        # A frame missing its scale needs a corrected commissioning crop/view.
        roi = [cx - padding / w, cy - padding / h, cx + padding / w, cy + padding / h]
        selection = 'commissioned_dial_pivot_and_scale_anchors'
    x0, y0, x1, y1 = roi_pixels(roi, w, h)
    selected = working[y0:y1, x0:x1]
    if not selected.size:
        raise ValueError('Commissioned target ROI has no pixels')
    return selected, {'coordinate_frame': 'registered_reference_pixels' if asset.get('reference_image') else 'exif_transposed_original_pixels',
                      'roi_pixels': [x0, y0, x1, y1], 'selection_method': selection,
                      'working_dimensions': [w, h],
                      'registration': copy.deepcopy(alignment)}


def source_marks(primary, asset, row, source_size, working_size, supported):
    """Return geometry tied to the retained classical candidate, in source pixels."""
    if not supported or not numeric(primary.get('value')):
        return []
    import numpy as np
    w, h = working_size
    x0, y0, _, _ = roi_pixels(asset.get('roi', [0, 0, 1, 1]), w, h)
    shapes = []
    if primary.get('marks'):
        marks = primary['marks']
        shapes = [{'type': 'needle', 'points': [marks['center'], marks['tip']]}]
        if marks.get('scale_points'):
            shapes.append({'type': 'calibration_anchors', 'points': marks['scale_points'],
                           'origin': 'commissioned_scale_anchors'})
    elif primary.get('box'):
        shapes = [{'type': 'ocr_polygon', 'points': [[p[0] + x0, p[1] + y0] for p in primary['box']]}]
    alignment = row.get('alignment') or {}
    inverse = np.eye(3)
    if asset.get('reference_image') and alignment.get('method') != 'same reference pixels':
        matrix = np.asarray(alignment.get('matrix'), dtype=float)
        if matrix.shape != (3, 3) or not np.isfinite(matrix).all():
            return []
        try:
            inverse = np.linalg.inv(matrix)
        except np.linalg.LinAlgError:
            return []
    sw, sh = source_size
    result = []
    for shape in shapes:
        points = np.asarray(shape['points'], dtype=float)
        if points.ndim != 2 or points.shape[1] != 2 or not np.isfinite(points).all():
            return []
        homogeneous = np.c_[points, np.ones(len(points))] @ inverse.T
        if (np.abs(homogeneous[:, 2]) < 1e-9).any():
            return []
        mapped = homogeneous[:, :2] / homogeneous[:, 2, None]
        if not np.isfinite(mapped).all() or (mapped[:, 0] < 0).any() or (mapped[:, 0] > sw).any() or (mapped[:, 1] < 0).any() or (mapped[:, 1] > sh).any():
            return []
        result.append(dict(shape, points=mapped.tolist(), coordinate_frame='exif_transposed_original_pixels'))
    return result


def write_annotation(source, row, path):
    """Replace the legacy marked image, including when there are no valid marks."""
    from PIL import Image, ImageDraw
    image = Image.fromarray(source[:, :, ::-1])
    original_size = image.size
    image.thumbnail((1600, 1600))
    scale_x, scale_y = image.width / original_size[0], image.height / original_size[1]
    draw = ImageDraw.Draw(image)
    for mark in row['reading_marks']:
        points = [(p[0] * scale_x, p[1] * scale_y) for p in mark['points']]
        if mark['type'] == 'needle':
            draw.line(points, fill=(20, 220, 110), width=3)
            x, y = points[0]
            draw.ellipse((x - 5, y - 5, x + 5, y + 5), outline=(40, 130, 255), width=2)
        elif mark['type'] == 'ocr_polygon':
            draw.line(points + points[:1], fill=(20, 220, 110), width=3)
        elif mark['type'] == 'calibration_anchors':
            for x, y in points:
                draw.ellipse((x - 3, y - 3, x + 3, y + 3), outline=(30, 160, 255), width=2)
    value = row.get('candidate_value')
    caption = '%s | %s %s' % (row['status'], value if value is not None else 'no reading', row.get('unit') or '')
    if not row['reading_marks']:
        caption += ' | reading marks unavailable'
    # ASCII fallback supports older Pillow fonts on the deployed Python 3.8 stack.
    caption = caption.encode('ascii', 'replace').decode()
    draw.rectangle((0, 0, image.width, 24), fill=(22, 28, 37))
    draw.text((8, 6), caption, fill='white')
    image.save(path, 'JPEG', quality=92)
    row['source_dimensions'] = list(original_size)
    row['marked_image_dimensions'] = list(image.size)
    row['marked_image_scale'] = [scale_x, scale_y]


class ReaderV2:
    def __init__(self, root, strategy='hybrid', ocr_backend='cpu', threads=2, gpu_evidence=None):
        from edge.hybrid import Hybrid
        self.legacy = Hybrid(root=root, strategy=strategy, ocr_backend=ocr_backend,
                             threads=threads, gpu_evidence=gpu_evidence)
        self.root = Path(root)
        self.strategy = strategy
        self.pipe = self.legacy.pipe
        self.vlm = self.legacy.vlm
        self.identity = dict(self.legacy.identity, mission_adapter_version='0.2.0',
                             target_selection='registered_commissioned_roi',
                             marks_policy='classical_evidence_supporting_retained_candidate')

    def close(self):
        self.legacy.close()

    def inspect(self, capture, outdir):
        from edge.common import safe_path
        from edge.hybrid import fuse
        from edge.vision import load_image
        import cv2
        started = time.perf_counter()
        row = self.pipe.inspect(capture, outdir)
        asset = self.pipe.assets.get(capture.get('element_id'), {})
        profile = self.pipe.profiles.get(row.get('profile_id'), {})
        physical_range = profile.get('physical_range')
        if asset.get('calibration'):
            values = [x['value'] for x in asset['calibration']['scale_points']]
            physical_range = [min(values), max(values)]
        primary = checked_evidence(row.get('evidence', {'value': None}), profile.get('unit'), physical_range)
        row['evidence'] = primary
        row['candidate_value'] = primary.get('value')
        row['unit_source'] = primary.get('unit_source', 'instrument_profile')
        if primary.get('value') is None:
            row['value'] = None
            if row.get('status') == 'ok':
                row['status'] = 'unreadable'
                row['reasons'] = [primary.get('reason', 'Invalid classical measurement')]
        source = load_image(safe_path(self.root, capture['image']))
        working_size = [source.shape[1], source.shape[0]]
        reference_size = None
        if asset.get('reference_image') and row.get('alignment'):
            reference = load_image(safe_path(self.root, asset['reference_image']))
            reference_size = [reference.shape[1], reference.shape[0]]
            working_size = reference_size
            del reference
        supported_marks = numeric(primary.get('value'))
        row.update(strategy=self.strategy, vlm_called=False, vlm_gpu_offload_verified=False,
                   mission_adapter_version='0.2.0')
        eligible = (profile.get('reader') in ('ocr', 'dial') and row.get('quality', {}).get('passed')
                    and row.get('roi_quality', {}).get('passed', True)
                    and capture.get('alignment_status') != 'STATUS_ALIGNMENT_FAILED'
                    and row.get('status') not in ('error', 'unsupported'))
        if asset.get('reference_image') and not row.get('alignment'):
            eligible = False
        # An uncommissioned full-scene OCR view contains many unrelated numbers.
        if profile.get('reader') == 'ocr' and asset.get('roi', [0, 0, 1, 1]) == [0, 0, 1, 1]:
            eligible = False
        needed = (self.strategy in ('verify', 'vlm') or primary.get('value') is None
                  or primary.get('always_review') or (profile.get('reader') == 'dial' and not asset.get('approved')))
        if self.vlm and eligible and needed:
            try:
                selected, target = target_pixels(source, asset, row, reference_size, cv2.warpPerspective)
            except (ValueError, KeyError, TypeError) as error:
                # This is a per-image configuration problem before any model
                # request. Keep the candidate and continue the queue.
                selected = None
                row['vlm_skip_reason'] = str(error)
                row['reasons'] = list(row.get('reasons', [])) + ['VLM target unavailable: ' + str(error)]
                if primary.get('value') is None:
                    row['status'] = 'unconfigured'
            if selected is not None:
                row['vlm_target'] = target
                secondary = checked_evidence(self.vlm.read(selected, profile), profile.get('unit'), physical_range)
                tolerance = profile.get('crosscheck_tolerance', 0.0 if profile['reader'] == 'ocr' else .02)
                if not numeric(tolerance) or tolerance < 0:
                    raise ValueError('Invalid cross-check tolerance')
                answer = secondary if self.strategy == 'vlm' else fuse(primary, secondary, tolerance)
                row.update(evidence=answer, candidate_value=answer.get('value'), value=None,
                           status='needs_review' if answer.get('value') is not None else ('conflict' if answer.get('conflict') else 'unreadable'),
                           reasons=[answer.get('reason', ''), 'Unvalidated candidate; review required'],
                           reader='vlm_only' if self.strategy == 'vlm' else 'hybrid_' + profile['reader'],
                           vlm_called=True, inference_device='CPU CV/OCR + local VLM; see backend evidence')
                row['timings']['vlm_seconds'] = secondary['wall_seconds']
                if self.strategy == 'vlm' or not numeric(primary.get('value')):
                    row['unit_source'] = 'instrument_profile_checked_against_vlm_output'
                # A VLM candidate has no measured needle or text polygon. Agreement
                # retains the primary value; conflict and VLM-only remove old marks.
                supported_marks = self.strategy != 'vlm' and numeric(primary.get('value')) and answer.get('value') == primary.get('value') and not answer.get('conflict')
        row['reading_marks'] = source_marks(primary, asset, row,
                                           [source.shape[1], source.shape[0]], working_size, supported_marks)
        row['marks_status'] = ('available' if row['reading_marks'] else
                               'suppressed_conflict' if row.get('status') == 'conflict' else 'unavailable')
        row['marks_note'] = ('Green marks show measured classical evidence; blue points are commissioned scale anchors.'
                             if row['reading_marks'] else 'No image-derived geometry supports the returned candidate; no needle or OCR mark invented.')
        target_path = safe_path(self.root, row['marked_image'])
        write_annotation(source, row, target_path)
        row['marked_image_sha256'] = hashlib.sha256(target_path.read_bytes()).hexdigest()
        row['timings']['total_seconds'] = time.perf_counter() - started
        row['reader_provenance'] = dict(self.identity, labels_used=False)
        return row
