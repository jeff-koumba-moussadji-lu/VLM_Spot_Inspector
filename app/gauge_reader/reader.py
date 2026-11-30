"""Analog gauge reader: dial -> graduation marks -> printed scale -> pointer -> value.

Entry point: :func:`read_gauge`. Everything is computed from the pixels of the
image passed in. An optional approved calibration (see calibration.py) replaces
the printed-scale recovery for gauges that were commissioned once.
"""
import math
import time

import cv2
import numpy as np

from . import dial as dial_mod
from . import needle as needle_mod
from . import ocr as ocr_mod
from . import scale as scale_mod
from . import ticks as ticks_mod

VERSION = '1.0.0'
NEEDLE_SIZE = 512
OCR_SIZE = 960
OK_CONFIDENCE = 0.60


def _to_bgr(image):
    if image.ndim == 2:
        return cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
    if image.shape[2] == 4:
        return cv2.cvtColor(image, cv2.COLOR_BGRA2BGR)
    return image


def _dial_candidates(gray):
    h, w = gray.shape
    out = []
    for c in dial_mod.find_circles(gray):
        centrality = 1.0 - min(1.0, math.hypot(c['cx'] - w / 2.0, c['cy'] - h / 2.0) / (0.75 * math.hypot(w, h) / 2.0))
        size = min(1.0, c['r'] / (0.30 * h))
        score = (0.35 + 0.65 * c['support']) * (0.40 + 0.60 * size) * (0.55 + 0.45 * centrality)
        out.append({'circle': c, 'score': float(score)})
    out.sort(key=lambda d: -d['score'])
    # close-up fallback: a dial larger than the frame has no visible rim
    out.append({'circle': {'cx': w / 2.0, 'cy': h / 2.0, 'r': 0.60 * h, 'support': 0.0, 'visible': 0.0},
                'score': 0.0, 'whole_frame': True})
    return out


def _ocr_views(image, circle, extra_views):
    """Rectified crops submitted to OCR (all share one source->canvas matrix)."""
    rect, M = dial_mod.rectify(image, circle, OCR_SIZE)
    views = [('plain', rect)]
    if extra_views:
        lab = cv2.cvtColor(rect, cv2.COLOR_BGR2LAB)
        clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(6, 6))
        lab[:, :, 0] = clahe.apply(lab[:, :, 0])
        enhanced = cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)
        blur = cv2.GaussianBlur(enhanced, (0, 0), 2.0)
        views.append(('enhanced', cv2.addWeighted(enhanced, 1.6, blur, -0.6, 0)))
    return views, M


def _merge_ocr(batches):
    """Union of OCR tokens from several views; overlapping duplicates keep the best score."""
    merged = []
    for name, items in batches:
        for it in items:
            box = np.asarray(it['box'], dtype=np.float64)
            cx, cy = box[:, 0].mean(), box[:, 1].mean()
            size = max(4.0, float(np.linalg.norm(box[2] - box[0])) * 0.5)
            entry = dict(it, _cx=cx, _cy=cy, _size=size, view=name)
            dup = None
            for i, m in enumerate(merged):
                if math.hypot(m['_cx'] - cx, m['_cy'] - cy) < 0.45 * max(size, m['_size']):
                    dup = i
                    break
            if dup is None:
                merged.append(entry)
            elif it['score'] > merged[dup]['score']:
                merged[dup] = entry
    for m in merged:
        for k in ('_cx', '_cy', '_size'):
            m.pop(k, None)
    return merged


def _arc_reliable(tk):
    """The graduated arc is trusted when its gap sits at the bottom of the dial."""
    if tk is None or tk['n'] < 16:
        return False
    mid_gap = ((tk['end'] + tk['gap_deg'] / 2.0) % 360.0)
    off_bottom = min(mid_gap, 360.0 - mid_gap)
    return 50.0 <= tk['gap_deg'] <= 125.0 and off_bottom <= 22.0


def _confidence(scale, reading, needle, runner_up, in_scale, centre_source, arc_score):
    """Heuristic evidence score in [0, 1]; thresholds are tuned on development data only."""
    if reading.get('value') is None:
        return 0.0
    c = 1.0
    n = scale['n']
    if scale.get('source') == 'commissioned_arc':
        # the scale itself is approved; what remains uncertain is the arc and the pointer
        c, arc_score = 0.95, None
    else:
        c *= {2: 0.34, 3: 0.60, 4: 0.82, 5: 0.92}.get(n, 1.0)
    if scale.get('source') == 'tick_arc':
        # both ends pinned by graduation marks; numbers only choose the full-scale value
        c = {1: 0.52, 2: 0.74, 3: 0.86}.get(n, 0.9) * (1.0 if scale.get('full_scale_snapped') else 0.85)
        arc_score = None
    if arc_score is not None:
        # the tick arc independently confirms (or contradicts) a sparse scale
        if arc_score >= 0.5:
            c = max(c, {2: 0.70, 3: 0.82}.get(n, c)) if n <= 3 else min(1.0, c * 1.05)
    c *= max(0.3, 1.0 - scale['rms_deg'] / 12.0)
    c *= {'interpolated': 1.0, 'modelled': 0.9, 'extended_to_zero': 0.85, 'extrapolated': 0.62}.get(reading['method'], 0.4)
    if reading['beyond'] > 0:
        c *= max(0.2, 1.0 - 0.5 * reading['beyond'])
    c *= min(1.0, 0.40 + needle['length_frac'])
    if needle.get('ambiguous'):
        c *= 0.8
    if runner_up is not None:
        ratio = needle['score'] / max(runner_up['score'], 1e-6)
        c *= min(1.0, 0.55 + 0.3 * ratio)
    if not in_scale:
        c *= 0.6
    if scale['sweep_deg'] < 60:
        c *= 0.6
    c *= {'ticks': 1.0, 'numbers': 0.95, 'rim': 0.72}.get(centre_source, 0.7)
    return float(max(0.0, min(1.0, c)))


def read_gauge(image, calibration=None, use_ocr=True, ocr_fn=None, extra_ocr_views=True,
               max_dials=2, threads=2, hints=None):
    """Read the analog gauge in ``image`` (BGR ndarray).

    Returns a JSON-serialisable dict:
      status        'ok' | 'needs_review' | 'unreadable'
      value, unit   primary reading (None when unreadable)
      readings      every (scale, value, unit) derived from the pointer
      confidence    evidence score in [0, 1] (not a probability)
      geometry      dial circle, pivot, tip and anchors in SOURCE pixels (for marks)
      timings       seconds per stage
      reasons       plain-language notes explaining the status
    """
    started = time.time()
    image = _to_bgr(image)
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    timings = {'ocr_seconds': 0.0, 'pointer_seconds': 0.0, 'ticks_seconds': 0.0}
    result = {'reader': 'gauge_geometry', 'version': VERSION, 'status': 'unreadable', 'value': None, 'unit': None,
              'readings': [], 'confidence': 0.0, 'geometry': None, 'timings': timings, 'reasons': [],
              'calibrated': False}
    t = time.time()
    cands = _dial_candidates(gray)
    timings['dial_seconds'] = time.time() - t
    if calibration is not None:
        _read_commissioned(image, gray, calibration, cands, use_ocr, ocr_fn, extra_ocr_views, threads, timings, result)
        result['calibrated'] = True
        timings['total_seconds'] = time.time() - started
        return result
    if not cands:
        result['reasons'].append('No circular gauge face found')
        timings['total_seconds'] = time.time() - started
        return result
    best = _read_auto(image, cands, use_ocr, ocr_fn, extra_ocr_views, max_dials, threads, timings, hints)
    best.pop('_prior_mode', None)
    best.pop('_rank', None)
    best.pop('_dial_evidence', None)
    result.update(best)
    result['ocr'] = ocr_mod.state() if use_ocr else {'state': 'disabled'}
    timings['total_seconds'] = time.time() - started
    return result


def _read_auto(image, cands, use_ocr, ocr_fn, extra_views, max_dials, threads, timings, hints=None):
    """Automatic reading over the dial candidates.

    The best-supported rim is read first. Another candidate is examined only when
    that one shows no dial evidence (no graduation marks and no numbered scale),
    and it replaces the first only with an accepted reading.
    """
    best = None
    tried = cands[:max_dials]
    if cands[-1].get('whole_frame') and cands[-1] not in tried:
        tried = tried + [cands[-1]]
    for cand in tried:
        attempt = _read_candidate(image, cand, use_ocr, ocr_fn, extra_views, threads, timings, hints)
        if best is None:
            best = attempt
        elif attempt['status'] == 'ok' and best['status'] != 'ok':
            best = attempt
        elif best['value'] is None and attempt['_rank'] > best['_rank']:
            best = attempt
        if best['status'] == 'ok' or best.get('_dial_evidence'):
            break
    return best


def _prior_arc(prior, tk):
    """The graduated arc of this image when it matches the commissioned gauge."""
    if prior is None or not prior.get('arc') or tk is None or tk['n'] < 16:
        return None
    expected = prior['arc'].get('gap_deg')
    if expected is None:
        ok = _arc_reliable(tk)
    else:
        ok = abs(tk['gap_deg'] - expected) <= 15.0
        at = prior['arc'].get('start_deg')
        if ok and at is not None:
            ok = abs(((tk['start'] - at + 180.0) % 360.0) - 180.0) <= 45.0
    return {'start': tk['start'], 'end': tk['end']} if ok else None


def _on_commissioned_scale(reading_result, prior):
    """The automatic reading expressed on the commissioned scale.

    Returns (value, fits): ``value`` in the commissioned unit (None when the
    automatic reading cannot be expressed in it) and ``fits`` = False when the
    numbers printed on the dial in this capture contradict the approved range.
    """
    lo, hi = prior['range']
    pad = 0.04 * (hi - lo)
    unit = prior.get('unit')
    value, scale, from_unit = None, None, None
    readings = reading_result.get('readings') or []
    # Only the primary scale is trusted here: a second scale recovered from a few
    # stray characters must not be allowed to vouch for the commissioned unit.
    if readings and readings[0].get('value') is not None:
        first = readings[0]
        if first.get('unit') in (None, unit) or unit is None:
            value, scale, from_unit = float(first['value']), first.get('scale'), unit
        else:
            converted = scale_mod.convert(first['value'], first['unit'], unit)
            if converted is None:
                # a different physical quantity is printed on this dial: not the commissioned gauge
                return None, False
            value, scale, from_unit = float(converted), first.get('scale'), first['unit']
    if value is None:
        return None, True
    fits = lo - pad <= value <= hi + pad
    if scale and scale.get('numbers_used', 0) >= 3:
        top, bottom = scale.get('max_number'), scale.get('min_number')
        if from_unit != unit:
            top = scale_mod.convert(top, from_unit, unit) if top is not None else None
            bottom = scale_mod.convert(bottom, from_unit, unit) if bottom is not None else None
        if top is not None and (top > hi + max(pad, 0.12 * (hi - lo)) or top < lo + 0.3 * (hi - lo)):
            fits = False
        if bottom is not None and bottom < lo - max(pad, 0.12 * (hi - lo)):
            fits = False
    return value, fits


def _read_commissioned(image, gray, calibration, cands, use_ocr, ocr_fn, extra_views, threads, timings, result):
    """Read a commissioned gauge; fills ``result`` in place.

    The automatic reading is always made. The approved calibration then supplies
    the unit, checks the reading against the approved range, and provides two
    text-free readings of its own:
      'arc'        the approved scale laid on the graduated arc measured in this image;
      'same_view'  the approved image-frame anchors, valid while the dial sits where
                   it sat at commissioning.
    Decision ('calibration.mode' in the result):
      arc              arc reading; accepted outright when the automatic reading agrees
      automatic        automatic reading that fits the approved range (unit from the calibration)
      same_view        approved anchors, when the automatic reading is missing or does not fit
      image_frame      approved anchors although the view changed: always for review
      mismatch         the dial in this capture contradicts the approved scale: for review
    """
    from . import calibration as cal_mod
    cal_mod.validate(calibration)
    prior = cal_mod.prior(calibration)
    lo, hi = prior['range']
    span = hi - lo
    info = {'source': calibration.get('source'), 'approved_by': calibration.get('approved_by'),
            'approved_at': calibration.get('approved_at'), 'mode': None, 'automatic_value': None,
            'arc_value': None, 'anchors_value': None}
    result['calibration'] = info
    who = calibration.get('approved_by') or 'an operator'
    auto = _read_auto(image, cands, use_ocr, ocr_fn, extra_views, 2, threads, timings) if cands else None
    auto_value, fits = (None, True) if auto is None else _on_commissioned_scale(auto, prior)
    info['automatic_value'] = auto_value
    arc = None
    if prior.get('arc'):
        for cand in cands[:3]:
            attempt = _read_candidate(image, cand, False, None, False, threads, timings, None, prior)
            if attempt.get('_prior_mode') == 'arc' and attempt['value'] is not None:
                arc = attempt
                break
    anchors = None
    if calibration.get('anchors'):
        anchors = cal_mod.read_calibrated(image, gray, calibration, timings)
        if anchors.get('value') is None:
            anchors = None
    info['arc_value'] = None if arc is None else arc['value']
    info['anchors_value'] = None if anchors is None else anchors['value']
    same_view = bool(anchors is not None and anchors.get('same_view'))
    agree = lambda a, b: a is not None and b is not None and abs(a - b) <= 0.05 * span
    notes = []
    if arc is not None and fits:
        chosen, info['mode'] = arc, 'arc'
        if agree(auto_value, arc['value']) or (same_view and agree(anchors['value'], arc['value'])):
            chosen['confidence'] = max(chosen['confidence'], 0.9)
            chosen['status'] = 'ok'
            notes.append('Confirmed by an independent reading of the same capture')
        elif auto_value is not None and auto['status'] == 'ok':
            chosen['status'] = 'needs_review'
            notes.append('Automatic reading %.4g disagrees with the commissioned-arc reading' % auto_value)
    elif auto_value is not None and fits:
        chosen, info['mode'] = auto, 'automatic'
        chosen['value'] = float(auto_value)
        notes.append('Automatic reading within the range approved by %s; unit from the calibration' % who)
        if same_view and agree(anchors['value'], auto_value):
            chosen['confidence'] = max(chosen['confidence'], 0.9)
            chosen['status'] = 'ok'
            notes.append('Confirmed by the approved anchors (unchanged view)')
        elif same_view and chosen['status'] != 'ok':
            # two readings of an unchanged view disagree and the automatic one is weak
            chosen, info['mode'] = anchors, 'same_view'
    elif same_view and fits:
        chosen, info['mode'] = anchors, 'same_view'
    elif not fits:
        chosen, info['mode'] = (auto if auto is not None else {'reasons': []}), 'mismatch'
        chosen['status'] = 'needs_review' if chosen.get('value') is not None else 'unreadable'
        chosen['confidence'] = min(chosen.get('confidence', 0.0), 0.3)
        notes.append('The dial in this capture does not fit the approved scale %.4g..%.4g %s: wrong gauge in view '
                     'or wrong calibration' % (lo, hi, calibration.get('unit') or ''))
    elif anchors is not None:
        chosen, info['mode'] = anchors, 'image_frame'
        chosen['status'] = 'needs_review'
        notes.append('The view differs from the commissioned one and no other reading was possible; kept for review')
    else:
        chosen = auto if auto is not None else {'reasons': ['Commissioned gauge not found in this capture']}
        info['mode'] = 'automatic' if chosen.get('value') is not None else None
    for key in ('_rank', '_dial_evidence', '_prior_mode', 'calibration', 'same_view'):
        chosen.pop(key, None)
    result.update(chosen)
    result['reasons'] = list(result.get('reasons') or []) + notes
    if info['mode'] != 'mismatch':
        # the approved unit replaces whatever the text recognition made of it
        unit = calibration.get('unit')
        if result.get('value') is not None and result.get('readings'):
            primary = dict(result['readings'][0], value=float(result['value']), unit=unit)
            extra = []
            for other in calibration.get('secondary_units') or []:
                conv = scale_mod.convert(result['value'], unit, other)
                if conv is not None:
                    extra.append({'value': float(conv), 'unit': other, 'method': 'converted_from_primary',
                                  'scale': None, 'beyond_steps': primary.get('beyond_steps', 0.0),
                                  'source': 'unit_conversion'})
            result['readings'] = [primary] + extra
        result['unit'] = unit
    result['ocr'] = ocr_mod.state() if use_ocr else {'state': 'disabled'}
    return result


def _opposite(scale, phi):
    """What the other end of the pointer would read: kept so a tip/tail mix-up can be recognised."""
    other = scale_mod.read_scale(scale, (phi + 180.0) % 360.0)
    kind, dist = scale_mod.angle_position(scale, (phi + 180.0) % 360.0)
    return {'value': other['value'], 'method': other['method'], 'position': kind, 'degrees_off_scale': dist,
            'at_rest_stop': bool(other.get('clamped'))}


def _read_candidate(image, cand, use_ocr, ocr_fn, extra_views, threads, timings, hints=None, prior=None):
    circle = cand['circle']
    out = {'status': 'unreadable', 'value': None, 'unit': None, 'readings': [], 'confidence': 0.0,
           'reasons': [], '_rank': -1.0,
           'geometry': {'dial': {'cx': circle['cx'], 'cy': circle['cy'], 'r': circle['r'],
                                 'rim_support': circle['support']}}}
    k = OCR_SIZE / float(NEEDLE_SIZE)
    R_ocr = dial_mod.RECT_RADIUS * OCR_SIZE
    canvas_center = (OCR_SIZE / 2.0, OCR_SIZE / 2.0)
    rect, M_needle = dial_mod.rectify(image, circle, NEEDLE_SIZE)
    # 1) graduation marks: scale centre and arc, independent of any text
    t = time.time()
    tk = ticks_mod.find_ticks(rect)
    timings['ticks_seconds'] += time.time() - t
    # 2) printed numbers and units
    numbers, units, tokens, words = [], [], [], []
    M_ocr = dial_mod.rectify_matrix(circle, OCR_SIZE)
    prior_arc = _prior_arc(prior, tk)
    if use_ocr and prior_arc is None:
        t = time.time()
        views, M_ocr = _ocr_views(image, circle, extra_views)
        batches = []
        for name, view in views:
            items = ocr_fn(view) if ocr_fn is not None else ocr_mod.read_text(view, threads=threads)
            batches.append((name, items))
        tokens = _merge_ocr(batches)
        numbers, units, words = scale_mod.extract(tokens)
        if prior is not None:
            # only numbers that belong to the approved scale may anchor it
            lo_p, hi_p = prior['range']
            pad = 0.02 * (hi_p - lo_p)
            allowed = prior.get('values')
            numbers = [n_ for n_ in numbers if lo_p - pad <= n_['value'] <= hi_p + pad and
                       (not allowed or any(abs(n_['value'] - v_) <= 1e-6 for v_ in allowed))]
        timings['ocr_seconds'] += time.time() - t
    out['ocr_tokens'] = [{'text': t_['text'], 'score': round(t_['score'], 3)} for t_ in tokens][:60]
    seen_units = []
    for u in units:
        if u['unit'] not in seen_units:
            seen_units.append(u['unit'])
    out['units_seen'] = seen_units
    ring = scale_mod.find_center(numbers, canvas_center, R_ocr) if numbers else None
    if tk is None and ring is not None:
        # the rim centre was too far off for the tick search: retry around the numbers' centre
        t = time.time()
        tk = ticks_mod.find_ticks(rect, center=(ring['center'][0] / k, ring['center'][1] / k))
        timings['ticks_seconds'] += time.time() - t
        prior_arc = _prior_arc(prior, tk)
    # 3) choose the scale centre
    if tk is not None and tk['n'] >= 12:
        centre_source = 'ticks'
        center = (tk['center'][0] * k, tk['center'][1] * k)
        ref_radius = tk['radius'] * k
        if ring is not None and math.hypot(ring['center'][0] - center[0], ring['center'][1] - center[1]) > 0.12 * R_ocr \
                and ring['n'] >= 6 and tk['n'] < 24:
            centre_source, center, ref_radius = 'numbers', ring['center'], ring['outer_radius']
    elif ring is not None:
        centre_source, center, ref_radius = 'numbers', ring['center'], ring['outer_radius']
    else:
        centre_source, center, ref_radius = 'rim', canvas_center, 0.80 * R_ocr
    arc = {'start': tk['start'], 'end': tk['end']} if _arc_reliable(tk) else None
    # dial frame: undoes the oblique-view distortion (only when the tick ring was measured)
    T = (np.array(tk['transform'], dtype=np.float64) / k) if centre_source == 'ticks' else None
    T_inv = np.linalg.inv(T) if T is not None else None
    # 4) pointer
    t = time.time()
    search = {'ticks': 0.05, 'numbers': 0.08, 'rim': 0.14}[centre_source]
    reach = 1.14 if centre_source == 'ticks' else 1.30
    needles = needle_mod.find_needle(rect, center=(center[0] / k, center[1] / k), ref_radius=ref_radius / k,
                                     search=search, reach=reach)
    timings['pointer_seconds'] += time.time() - t
    out['scale_centre'] = {'source': centre_source, 'ticks': None if tk is None else tk['n'],
                           'arc': arc, 'numbers_ring': None if ring is None else ring['n'],
                           'tick_arc': None if tk is None or tk['n'] < 16 or T is None else
                           {'start': tk['start'], 'end': tk['end'], 'gap_deg': tk['gap_deg'], 'n': tk['n']}}
    if prior_arc is not None and T is None:
        prior_arc = None
    out['_prior_mode'] = None if prior is None else ('arc' if prior_arc is not None else 'numbers')
    out['_dial_evidence'] = bool((tk is not None and tk['n'] >= 18) or ring is not None)
    if not needles:
        out['reasons'].append('Gauge face found but no pointer could be measured')
        out['_rank'] = 0.05 * cand['score']
        return out
    best = None
    for idx, nd in enumerate(needles[:3]):
        pivot = (nd['pivot'][0] * k, nd['pivot'][1] * k)
        phi = nd['phi']
        # the along-pointer position of the pivot comes from the scale centre
        vx, vy = dial_mod.clock_to_vec(phi)
        d = (center[0] - pivot[0]) * vx + (center[1] - pivot[1]) * vy
        pivot = (pivot[0] + d * vx, pivot[1] + d * vy)
        if T is not None:
            q = T.dot(np.array([vx, vy]))
            phi = dial_mod.vec_to_clock(q[0], q[1])
        if prior_arc is not None:
            commissioned = scale_mod.prior_scale(prior['arc']['table'], prior_arc, prior.get('unit'))
            scales, anchors = ([commissioned] if commissioned is not None else []), []
        else:
            scales, anchors = scale_mod.fit_scales(numbers, pivot, ref_radius / 0.85, arc=arc,
                                                   transform=None if T is None else T.tolist())
            scales = [s for s in scales if s['n'] >= 2]
        # sparse or missing numbers: let the first and last graduation mark carry the scale
        if prior_arc is None and arc is not None and (not scales or scales[0]['n'] <= 3):
            from_arc = scale_mod.fit_arc_scale(anchors, arc)
            if from_arc is not None and (not scales or from_arc['n'] >= scales[0]['n']):
                scales = [from_arc] + [s for s in scales if s['n'] >= 3 and
                                       abs(math.log(abs(s['deg_per_unit'] / from_arc['deg_per_unit']))) > 0.5]
        if not scales:
            continue
        flipped = False
        kind, dist = scale_mod.angle_position(scales[0], phi)
        # a pointer just below the start of the scale is resting on its stop pin
        resting = kind == 'below_start' and dist <= 34.0
        in_scale = kind == 'on_scale' or dist <= 14.0 or resting
        if not in_scale and nd['tail_frac'] > 0.45 * nd['length_frac'] and \
                scale_mod.angle_in_scale(scales[0], (phi + 180.0) % 360.0, 6.0):
            phi = (phi + 180.0) % 360.0
            flipped, in_scale = True, True
        thin_tip = None
        if not flipped and idx == 0:
            # a broad counterweight almost as long as the tip (bimetal thermometers): the thin line on the
            # other side of the hub is the pointer (1.4.0)
            try:
                thin_tip = needle_mod.thin_tip_opposite(rect, nd, ref_radius / k)
            except Exception:
                thin_tip = None
            if thin_tip is not None:
                dx, dy = thin_tip['end'][0] * k - pivot[0], thin_tip['end'][1] * k - pivot[1]
                norm = math.hypot(dx, dy)
                alt = None
                if norm > 0:
                    if T is not None:
                        q = T.dot(np.array([dx / norm, dy / norm]))
                        alt = dial_mod.vec_to_clock(q[0], q[1])
                    else:
                        alt = dial_mod.vec_to_clock(dx / norm, dy / norm)
                if alt is not None and scale_mod.angle_in_scale(scales[0], alt, 6.0):
                    phi, flipped, in_scale = alt, True, True
                else:
                    thin_tip = None
        reads = [scale_mod.read_scale(s, phi) for s in scales]
        if prior is not None:
            scales, reads = scales[:1], reads[:1]
            scales[0]['unit'] = prior.get('unit')
            notes = ['Scale from the calibration approved by %s (%s)' % (
                prior.get('approved_by') or 'an operator',
                'graduated arc measured in this image' if prior_arc is not None
                else 'printed numbers matched to the approved range')]
        else:
            notes = scale_mod.assign_units(scales, units, reads, words)
            for s in scales:
                if s.get('unit') is None and s.get('unit_candidates'):
                    s['unit'] = scale_mod.resolve_unit_from_leftovers(s, anchors)
        if reads[0]['value'] is None:
            continue
        runner = needles[idx + 1] if idx + 1 < len(needles) else None
        conf = _confidence(scales[0], reads[0], nd, runner, in_scale, centre_source, scales[0].get('arc_agreement'))
        # the pointer evidence decides; a weaker candidate only wins when the
        # stronger one does not lie on the scale at all
        rank = nd['score'] / max(needles[0]['score'], 1e-6) * (1.0 if in_scale else 0.45)
        if best is None or rank > best[0]:
            best = (rank, nd, scales, reads, notes, conf, pivot, phi, flipped, (vx, vy), thin_tip)
    if best is None:
        nd = needles[0]
        out['reasons'].append('Pointer measured but the printed scale could not be recovered' if use_ocr
                              else 'Pointer measured; no calibration and OCR disabled, so no scale')
        out['pointer'] = {'clock_angle_deg': nd['phi'], 'length_frac': nd['length_frac']}
        out['geometry'].update(_pointer_geometry(M_needle, nd['pivot'], nd['tip']))
        out['_rank'] = 0.1 * cand['score']
        return out
    rank, nd, scales, reads, notes, conf, pivot, phi, flipped, image_dir, thin_tip = best
    if thin_tip is not None:
        out['reasons'].append('The broad part of the pointer is a counterweight; the thin line on the other side '
                              'of the hub was read as the tip')
    readings = []
    for s, r in zip(scales, reads):
        if r['value'] is None:
            continue
        readings.append({'value': r['value'], 'unit': s.get('unit'), 'method': r['method'],
                         'scale': {'min_number': s['v_lo'], 'max_number': s['v_hi'], 'numbers_used': s['n'],
                                   'step': s['step'], 'fit_rms_deg': s['rms_deg'], 'sweep_deg': s['sweep_deg'],
                                   'clockwise': bool(s['clockwise']), 'ring_radius_frac': s['mean_r'],
                                   'arc_agreement': s.get('arc_agreement'),
                                   'end_marks_used': s.get('n_virtual', 0),
                                   'basis': s.get('source', 'printed_numbers')},
                         'beyond_steps': r['beyond'], 'at_rest_stop': bool(r.get('clamped')),
                         'source': 'approved_calibration' if prior is not None else 'printed_scale'})
    primary = readings[0]
    if prior is not None:
        seen_units = list(prior.get('secondary_units') or [])
    # a second printed unit read by the same pointer is a physical conversion of the first
    if primary['unit'] is not None:
        have = {r_['unit'] for r_ in readings}
        for other in seen_units:
            if other in have:
                continue
            conv = scale_mod.convert(primary['value'], primary['unit'], other)
            if conv is not None:
                readings.append({'value': conv, 'unit': other, 'method': 'converted_from_primary',
                                 'scale': None, 'beyond_steps': primary['beyond_steps'], 'source': 'unit_conversion'})
    reasons = list(notes)
    if flipped:
        reasons.append('Pointer direction taken from the end that lies on the scale')
    if primary['beyond_steps'] > 0.05:
        reasons.append('Pointer lies %.1f scale steps outside the recognised numbers' % primary['beyond_steps'])
    if primary['unit'] is None:
        reasons.append('Unit not established from the printed text')
    status = 'ok' if conf >= OK_CONFIDENCE else 'needs_review'
    printed = ' '.join(str(w.get('text', '')) for w in words).upper().replace(' ', '')
    if any(mark in printed for mark in ('HOTOHEL', 'PHOTOHE', 'AGNEHEL', 'MAGNEHE', 'INCHESOFWATER', 'DWYER')):
        # Differential-pressure gauges of this family have the pivot far below the dial centre,
        # set-point hands and decimals printed without a leading zero: this reader misreads them.
        status = 'needs_review'
        conf = min(conf, 0.3)
        out['unsupported_dial'] = 'photohelic_or_magnehelic'
        reasons.append('Photohelic / Magnehelic differential-pressure gauge: not supported by the dial reader; '
                       'the value is a candidate only')
    geometry = out['geometry']
    length = nd['length_frac'] * ref_radius
    vx, vy = image_dir if not flipped else (-image_dir[0], -image_dir[1])
    tip = (pivot[0] + vx * length, pivot[1] + vy * length)
    pts = dial_mod.to_source(M_ocr, [pivot, tip])
    geometry.update({'pivot': [float(pts[0][0]), float(pts[0][1])], 'tip': [float(pts[1][0]), float(pts[1][1])]})
    inv = lambda p: dial_mod.to_source(M_ocr, p).tolist()

    def on_ring(angle):
        # canvas point on the graduation ring at a clock angle given in the anchors' frame
        ux, uy = dial_mod.clock_to_vec(angle)
        if T_inv is not None:
            w = T_inv.dot(np.array([ux, uy]))
            return [pivot[0] + w[0], pivot[1] + w[1]]
        return [pivot[0] + ux * ref_radius, pivot[1] + uy * ref_radius]

    geometry['anchors'] = [{'value': a['value'], 'xy': inv([[a['x'], a['y']]])[0],
                            'box': inv(a['box']) if a.get('box') else None}
                           for a in scales[0]['anchors'] if a.get('x') is not None]
    geometry['scale_ends'] = [{'value': a['value'], 'kind': a['virtual'], 'xy': inv([on_ring(a['phi'])])[0]}
                              for a in scales[0]['anchors'] if a.get('virtual')]
    # dense value -> image position table of the recovered scale (used for commissioning proposals)
    lo_v, hi_v = scales[0]['v_lo'], scales[0]['v_hi']
    table = []
    for i in range(13):
        v = lo_v + (hi_v - lo_v) * i / 12.0
        at = scale_mod.angle_of(scales[0], v)
        table.append({'value': float(v), 'xy': inv([on_ring(at)])[0], 'dial_deg': float(at)})
    geometry['scale_table'] = table
    geometry['dial_frame'] = bool(T is not None)
    geometry['axis_ratio'] = None if tk is None else tk.get('axis_ratio')
    out.update(status=status, value=float(primary['value']), unit=primary['unit'], readings=readings,
               confidence=conf, reasons=reasons, geometry=geometry,
               pointer={'clock_angle_deg': phi, 'length_frac': nd['length_frac'], 'tail_frac': nd['tail_frac'],
                        'tip_width': nd.get('tip_width'), 'tail_width': nd.get('tail_width'),
                        'opposite': _opposite(scales[0], phi),
                        'polarity': nd['polarity'], 'redness': nd['redness'], 'flipped': flipped,
                        'scale_centre_from_numbers': centre_source != 'rim', 'centre_source': centre_source},
               _rank=1.0 + conf)
    return out


def _pointer_geometry(M_needle, pivot, tip):
    pts = dial_mod.to_source(M_needle, [pivot, tip])
    return {'pivot': [float(pts[0][0]), float(pts[0][1])], 'tip': [float(pts[1][0]), float(pts[1][1])]}
