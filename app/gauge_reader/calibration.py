"""Commissioned gauges: a one-time approved scale replaces text recognition.

A calibration belongs to one inspection action (one physical gauge). It is
created once from a reference capture, shown to a person and approved; it is
never created or changed during an inspection. It can carry two descriptions of
the same scale:

  arc      the scale as (fraction of the graduated arc, value) pairs. At run
           time the reader measures the first and last graduation mark of the
           dial in the new image and lays the approved scale between them. This
           needs no text recognition and tolerates a changed viewpoint.
  anchors  the scale as (clock angle about the pivot, value) pairs in the
           reference image. Valid only while the robot photographs the gauge
           from the commissioned viewpoint (which Autowalk normally does).

The reader prefers the arc, then the anchors when the view is unchanged, then
printed numbers restricted to the approved range (see reader._read_commissioned).
"""
import math
import time

import cv2
import numpy as np

from . import dial as dial_mod
from . import needle as needle_mod
from . import ticks as ticks_mod

SCHEMA = 'project-gauge-ai/gauge-calibration/1'
NEEDLE_SIZE = 512


class CalibrationError(ValueError):
    pass


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def validate(cal):
    """Raise CalibrationError unless ``cal`` is a complete, usable calibration."""
    if not isinstance(cal, dict) or cal.get('schema') != SCHEMA:
        raise CalibrationError('Not a gauge calibration (schema %r)' % (cal.get('schema') if isinstance(cal, dict) else None))
    anchors = cal.get('anchors')
    arc = cal.get('arc')
    if anchors is None and arc is None:
        raise CalibrationError('A calibration needs a scale: an arc table, image anchors, or both')
    if anchors is not None:
        if not isinstance(anchors, list) or len(anchors) < 2:
            raise CalibrationError('A calibration needs at least two scale anchors')
        for a in anchors:
            if not isinstance(a, dict) or not _finite(a.get('clock_deg')) or not _finite(a.get('value')):
                raise CalibrationError('Each anchor needs a finite clock_deg and value')
        order = sorted(anchors, key=lambda a: a['clock_deg'])
        _steady([a['value'] for a in order], 'Anchor values must rise or fall steadily with the clock angle')
        span = order[-1]['clock_deg'] - order[0]['clock_deg']
        if not 20.0 <= span <= 350.0:
            raise CalibrationError('Anchors must span between 20 and 350 degrees')
    if arc is not None:
        table = arc.get('table') if isinstance(arc, dict) else None
        if not isinstance(table, list) or len(table) < 2:
            raise CalibrationError('The arc table needs at least two (f, value) rows')
        for row in table:
            if not isinstance(row, dict) or not _finite(row.get('f')) or not _finite(row.get('value')):
                raise CalibrationError('Each arc row needs a finite f and value')
            if not -0.25 <= row['f'] <= 1.25:
                raise CalibrationError('Arc fractions must lie between -0.25 and 1.25')
        order = sorted(table, key=lambda r: r['f'])
        _steady([r['value'] for r in order], 'Arc values must rise or fall steadily along the arc')
        if order[-1]['f'] - order[0]['f'] < 0.2:
            raise CalibrationError('The arc table must cover at least a fifth of the graduated arc')
        for key in ('gap_deg', 'start_deg'):
            if arc.get(key) is not None and not _finite(arc[key]):
                raise CalibrationError('arc.%s must be a number or null' % key)
    if cal.get('unit') is not None and (not isinstance(cal['unit'], str) or not 0 < len(cal['unit']) <= 16):
        raise CalibrationError('Unit must be a short string or null')
    ref = cal.get('reference') or {}
    d = ref.get('dial')
    size = ref.get('image_size')
    if d is not None:
        if not all(_finite(d.get(k)) for k in ('cx', 'cy', 'r')) or d['r'] <= 0:
            raise CalibrationError('Reference dial needs finite cx, cy and positive r')
        if not (isinstance(size, list) and len(size) == 2 and all(_finite(v) and v > 0 for v in size)):
            raise CalibrationError('Reference image_size [width, height] is required with a reference dial')
    return True


def _steady(values, message):
    inc = all(b > a for a, b in zip(values[:-1], values[1:]))
    dec = all(b < a for a, b in zip(values[:-1], values[1:]))
    if not (inc or dec):
        raise CalibrationError(message)


def prior(cal):
    """What the reader may assume about a commissioned gauge (see reader._read_commissioned)."""
    values = [r['value'] for r in (cal.get('arc') or {}).get('table') or []] + \
             [a['value'] for a in cal.get('anchors') or []]
    if not values:
        return None
    return {'unit': cal.get('unit'), 'arc': cal.get('arc'), 'values': cal.get('printed_values') or None,
            'range': (float(min(values)), float(max(values))), 'approved_by': cal.get('approved_by'),
            'secondary_units': cal.get('secondary_units') or []}


def from_scale(minimum, maximum, unit, secondary_units=None):
    """Unapproved calibration from a typed scale card: the value at the first and at the
    last graduation mark, and the unit. The scale is taken as linear between them."""
    cal = {'schema': SCHEMA, 'unit': unit,
           'arc': {'table': [{'f': 0.0, 'value': float(minimum)}, {'f': 1.0, 'value': float(maximum)}],
                   'gap_deg': None, 'start_deg': None},
           'secondary_units': list(secondary_units or []), 'reference': {},
           'source': 'typed_scale', 'approved': False, 'approved_by': None, 'approved_at': None}
    validate(cal)
    return cal


def from_reading(result, image_shape, image_sha256=None, unit=None):
    """Build an UNAPPROVED calibration proposal from a reader result on a reference capture.

    The proposal is the scale the reader recovered there, stored both along the
    graduated arc (when the arc was measured) and as image-frame anchors. A
    person must look at the marked reference image and approve it before use.
    """
    if not result.get('readings') or not result.get('geometry'):
        raise CalibrationError('The reference capture has no recovered scale to propose')
    geo = result['geometry']
    pivot = geo.get('pivot')
    table = geo.get('scale_table') or []
    if not pivot or len(table) < 2:
        raise CalibrationError('The reference capture has no measured pivot and scale')
    anchors = _unwrap_sorted([{'clock_deg': dial_mod.vec_to_clock(t['xy'][0] - pivot[0], t['xy'][1] - pivot[1]),
                               'value': float(t['value']), 'source': 'recovered_scale'} for t in table])
    h, w = image_shape[:2]
    cal = {'schema': SCHEMA, 'unit': unit if unit is not None else result.get('unit'),
           'anchors': anchors,
           'printed_values': sorted({float(a['value']) for a in geo.get('anchors') or []}),
           'reference': {'image_sha256': image_sha256, 'image_size': [int(w), int(h)],
                         'dial': {k: float(geo['dial'][k]) for k in ('cx', 'cy', 'r')},
                         'pivot': [float(pivot[0]), float(pivot[1])],
                         'reading_at_commissioning': result.get('value')},
           'source': 'reader_proposal', 'approved': False, 'approved_by': None, 'approved_at': None}
    arc = (result.get('scale_centre') or {}).get('tick_arc')
    if arc and geo.get('dial_frame') and all(t.get('dial_deg') is not None for t in table):
        sweep = (arc['end'] - arc['start']) % 360.0
        rows = []
        for t in table:
            rel = (t['dial_deg'] - arc['start']) % 360.0
            if rel > sweep + (360.0 - sweep) / 2.0:
                rel -= 360.0
            rows.append({'f': rel / sweep, 'value': float(t['value'])})
        rows.sort(key=lambda r: r['f'])
        # continue the recovered scale to the first and the last graduation mark
        if rows[0]['f'] > 0.004:
            (f0, v0), (f1, v1) = (rows[0]['f'], rows[0]['value']), (rows[1]['f'], rows[1]['value'])
            rows.insert(0, {'f': 0.0, 'value': v0 + (v1 - v0) * (0.0 - f0) / (f1 - f0)})
        if rows[-1]['f'] < 0.996:
            (f0, v0), (f1, v1) = (rows[-2]['f'], rows[-2]['value']), (rows[-1]['f'], rows[-1]['value'])
            rows.append({'f': 1.0, 'value': v1 + (v1 - v0) * (1.0 - f1) / (f1 - f0)})
        cal['arc'] = {'table': rows, 'gap_deg': float(arc['gap_deg']), 'start_deg': float(arc['start'])}
    validate(cal)
    return cal


def from_marks(pivot, marks, image_shape, unit, dial=None, image_sha256=None):
    """Build an unapproved calibration from clicked marks: [(x, y, value), ...] in image pixels."""
    anchors = [{'clock_deg': dial_mod.vec_to_clock(x - pivot[0], y - pivot[1]), 'value': float(v), 'source': 'clicked_mark'}
               for x, y, v in marks]
    anchors = _unwrap_sorted(anchors)
    h, w = image_shape[:2]
    if dial is None:
        r = float(np.median([math.hypot(x - pivot[0], y - pivot[1]) for x, y, _ in marks])) / 0.80
        dial = {'cx': float(pivot[0]), 'cy': float(pivot[1]), 'r': r}
    cal = {'schema': SCHEMA, 'unit': unit, 'anchors': anchors,
           'reference': {'image_sha256': image_sha256, 'image_size': [int(w), int(h)], 'dial': dial,
                         'pivot': [float(pivot[0]), float(pivot[1])]},
           'source': 'clicked_marks', 'approved': False, 'approved_by': None, 'approved_at': None}
    validate(cal)
    return cal


def _unwrap_sorted(anchors):
    """Order anchors along the scale; unwrap a scale that crosses the 6 o'clock line."""
    if len(anchors) < 2:
        return anchors
    by_value = sorted(anchors, key=lambda a: a['value'])
    out = [dict(by_value[0])]
    for a in by_value[1:]:
        prev = out[-1]['clock_deg']
        cur = a['clock_deg']
        # keep steps between neighbours below half a turn
        while cur - prev > 180.0:
            cur -= 360.0
        while cur - prev < -180.0:
            cur += 360.0
        out.append(dict(a, clock_deg=cur))
    return sorted(out, key=lambda a: a['clock_deg'])


def value_at(cal, phi):
    """Value for a pointer clock angle. Returns (value, position, margin_deg).

    position: 'on_scale', 'below_start' (pointer on its rest stop: reads the
    first value) or 'above_end'. Outside the scale the reading is held at the
    nearest end within a small margin and None beyond it.
    """
    pts = sorted(((a['clock_deg'], a['value']) for a in cal['anchors']), key=lambda p: p[0])
    lo, hi = pts[0][0], pts[-1][0]
    best, dist = phi, None
    for alt in (phi, phi + 360.0, phi - 360.0):
        d = 0.0 if lo <= alt <= hi else min(abs(alt - lo), abs(alt - hi))
        if dist is None or d < dist:
            best, dist = alt, d
    phi = best
    if lo <= phi <= hi:
        for (p0, v0), (p1, v1) in zip(pts[:-1], pts[1:]):
            if p0 <= phi <= p1:
                return v0 + (v1 - v0) * (phi - p0) / max(p1 - p0, 1e-9), 'on_scale', 0.0
    rising = pts[-1][1] > pts[0][1]
    below = (phi < lo) == rising
    start_value = min(pts[0][1], pts[-1][1])
    end_value = max(pts[0][1], pts[-1][1])
    if below:
        return (start_value, 'below_start', dist) if dist <= 40.0 else (None, 'below_start', dist)
    # slightly past the last mark: continue the last segment up to 5% of the span
    if dist <= 12.0:
        (p0, v0), (p1, v1) = (pts[-2], pts[-1]) if phi > hi else (pts[1], pts[0])
        return v1 + (v1 - v0) * (phi - p1) / (p1 - p0), 'above_end', dist
    return None, 'above_end', dist


def _locate_dial(gray, cal):
    """Dial circle in the new capture nearest to where it was at commissioning."""
    h, w = gray.shape
    ref = cal.get('reference') or {}
    d = ref.get('dial')
    circles = dial_mod.find_circles(gray)
    if not d:
        return (circles[0], 'rim_only') if circles else (None, 'none')
    rw, rh = ref['image_size']
    sx, sy = w / float(rw), h / float(rh)
    ex, ey, er = d['cx'] * sx, d['cy'] * sy, d['r'] * (sx + sy) / 2.0
    best = None
    for c in circles:
        shift = math.hypot(c['cx'] - ex, c['cy'] - ey) / max(er, 1.0)
        ratio = c['r'] / max(er, 1.0)
        if shift > 1.2 or not 0.6 < ratio < 1.6:
            continue
        cost = shift + 1.5 * abs(math.log(ratio)) - 0.3 * c['support']
        if best is None or cost < best[0]:
            best = (cost, c)
    if best is not None:
        return best[1], 'matched_rim'
    # Autowalk returns to the recorded view: fall back to the commissioned position
    return {'cx': ex, 'cy': ey, 'r': er, 'support': 0.0, 'visible': 1.0}, 'commissioned_position'


def _same_view(shape, circle, cal, shift_tol=0.15, size_tol=0.14):
    """True when the dial sits where it sat in the commissioning capture."""
    ref = cal.get('reference') or {}
    d = ref.get('dial')
    if not d or not ref.get('image_size'):
        return False
    h, w = shape[:2]
    sx, sy = w / float(ref['image_size'][0]), h / float(ref['image_size'][1])
    er = d['r'] * (sx + sy) / 2.0
    shift = math.hypot(circle['cx'] - d['cx'] * sx, circle['cy'] - d['cy'] * sy) / max(er, 1.0)
    return shift <= shift_tol and abs(math.log(circle['r'] / max(er, 1.0))) <= size_tol


def read_calibrated(image, gray, cal, timings=None):
    """Read a commissioned gauge from its image-frame anchors (unchanged viewpoint).

    Returns the reader's standard result fields plus ``same_view``.
    """
    validate(cal)
    if not cal.get('anchors'):
        raise CalibrationError('This calibration has no image-frame anchors')
    timings = timings if timings is not None else {}
    out = {'status': 'unreadable', 'value': None, 'unit': cal.get('unit'), 'readings': [], 'confidence': 0.0,
           'reasons': [], 'geometry': None, 'calibration': {'source': cal.get('source'),
                                                           'approved_by': cal.get('approved_by'),
                                                           'approved_at': cal.get('approved_at')}}
    t = time.time()
    circle, how = _locate_dial(gray, cal)
    timings['dial_seconds'] = time.time() - t
    if circle is None:
        out['reasons'].append('Commissioned gauge not found in this capture')
        return out
    out['geometry'] = {'dial': {'cx': circle['cx'], 'cy': circle['cy'], 'r': circle['r'],
                                'rim_support': circle.get('support', 0.0), 'located_by': how}}
    out['same_view'] = _same_view(gray.shape, circle, cal) if how == 'matched_rim' else False
    rect, M = dial_mod.rectify(image, circle, NEEDLE_SIZE)
    R0 = dial_mod.RECT_RADIUS * NEEDLE_SIZE
    canvas = (NEEDLE_SIZE / 2.0, NEEDLE_SIZE / 2.0)
    t = time.time()
    tk = ticks_mod.find_ticks(rect)
    timings['ticks_seconds'] = timings.get('ticks_seconds', 0.0) + time.time() - t
    ref = cal.get('reference') or {}
    if tk is not None and tk['n'] >= 12:
        center, ref_radius, source, search, reach = tk['center'], tk['radius'], 'ticks', 0.05, 1.14
    elif ref.get('pivot') and ref.get('dial'):
        # pivot relative to the rim, as commissioned
        d = ref['dial']
        ox = (ref['pivot'][0] - d['cx']) / d['r']
        oy = (ref['pivot'][1] - d['cy']) / d['r']
        center = (canvas[0] + ox * R0, canvas[1] + oy * R0)
        ref_radius, source, search, reach = 0.80 * R0, 'commissioned_offset', 0.12, 1.25
    else:
        center, ref_radius, source, search, reach = canvas, 0.80 * R0, 'rim', 0.14, 1.25
    t = time.time()
    needles = needle_mod.find_needle(rect, center=center, ref_radius=ref_radius, search=search, reach=reach)
    timings['pointer_seconds'] = timings.get('pointer_seconds', 0.0) + time.time() - t
    if not needles:
        out['reasons'].append('Commissioned gauge located but no pointer could be measured')
        return out
    chosen = None
    for idx, nd in enumerate(needles[:3]):
        phi = nd['phi']
        value, position, margin = value_at(cal, phi)
        flipped = False
        if value is None and nd['tail_frac'] > 0.45 * nd['length_frac']:
            alt_value, alt_position, alt_margin = value_at(cal, (phi + 180.0) % 360.0)
            if alt_value is not None and alt_position == 'on_scale':
                phi, value, position, margin, flipped = (phi + 180.0) % 360.0, alt_value, alt_position, alt_margin, True
        if value is None:
            continue
        rank = nd['score'] / max(needles[0]['score'], 1e-6)
        if chosen is None or rank > chosen[0]:
            chosen = (rank, nd, phi, value, position, margin, flipped, idx)
    if chosen is None:
        nd = needles[0]
        out['reasons'].append('Pointer direction %.0f deg is outside the commissioned scale' % nd['phi'])
        out['pointer'] = {'clock_angle_deg': nd['phi'], 'length_frac': nd['length_frac']}
        return out
    _, nd, phi, value, position, margin, flipped, idx = chosen
    runner = needles[idx + 1] if idx + 1 < len(needles) else None
    conf = min(1.0, 0.45 + nd['length_frac'])
    if runner is not None:
        conf *= min(1.0, 0.55 + 0.3 * nd['score'] / max(runner['score'], 1e-6))
    conf *= {'ticks': 1.0, 'commissioned_offset': 0.85, 'rim': 0.75}[source]
    if how == 'commissioned_position':
        conf *= 0.8
    if flipped or nd.get('ambiguous'):
        conf *= 0.8
    if position == 'above_end':
        conf *= 0.7
    vx, vy = dial_mod.clock_to_vec(phi)
    d = (center[0] - nd['pivot'][0]) * vx + (center[1] - nd['pivot'][1]) * vy
    pivot = (nd['pivot'][0] + d * vx, nd['pivot'][1] + d * vy)
    tip = (pivot[0] + vx * nd['length_frac'] * ref_radius, pivot[1] + vy * nd['length_frac'] * ref_radius)
    src = dial_mod.to_source(M, [pivot, tip])
    anchors = []
    for a in cal['anchors']:
        ax, ay = dial_mod.clock_to_vec(a['clock_deg'])
        p = dial_mod.to_source(M, [[pivot[0] + ax * ref_radius, pivot[1] + ay * ref_radius]])[0]
        anchors.append({'value': a['value'], 'xy': [float(p[0]), float(p[1])], 'commissioned': True})
    out['geometry'].update({'pivot': [float(src[0][0]), float(src[0][1])], 'tip': [float(src[1][0]), float(src[1][1])],
                            'anchors': anchors})
    readings = [{'value': float(value), 'unit': cal.get('unit'), 'method': 'commissioned_scale',
                 'source': 'approved_calibration', 'at_rest_stop': position == 'below_start', 'beyond_steps': 0.0,
                 'scale': None}]
    from . import scale as scale_mod
    for other in cal.get('secondary_units') or []:
        conv = scale_mod.convert(value, cal.get('unit'), other)
        if conv is not None:
            readings.append({'value': float(conv), 'unit': other, 'method': 'converted_from_primary',
                             'source': 'unit_conversion', 'scale': None, 'beyond_steps': 0.0})
    reasons = ['Scale from the calibration approved by %s' % (cal.get('approved_by') or 'an operator')]
    if position == 'below_start':
        reasons.append('Pointer rests below the first mark; reported as the scale start')
    if flipped:
        reasons.append('Pointer direction taken from the end that lies on the scale')
    out.update(status='ok' if conf >= 0.60 else 'needs_review', value=float(value), readings=readings,
               confidence=float(conf), reasons=reasons,
               pointer={'clock_angle_deg': phi, 'length_frac': nd['length_frac'], 'tail_frac': nd['tail_frac'],
                        'polarity': nd['polarity'], 'redness': nd['redness'], 'flipped': flipped,
                        'centre_source': source})
    return out
