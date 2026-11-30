"""Scale recovery from the numbers printed on the dial.

Each recognised number becomes an anchor (clock angle about the pointer pivot,
value). A robust monotone model angle = f(value) is fitted per printed scale;
a second-harmonic term absorbs the angular distortion of an obliquely viewed
dial. The pointer angle is converted to a value by interpolating between the
two neighbouring anchors when both exist, otherwise through the fitted model.

No reference readings are involved: everything comes from the current pixels.
"""
import math
import re

import numpy as np

from .dial import vec_to_clock

# --------------------------------------------------------------------------- units

_UNIT_PATTERNS = [
    (r'^(?:psi|psig|p\.s\.i\.?|lb/in2|lbf/in2|ps1|psl)$', 'psi'),
    (r'^(?:bar|bars)$', 'bar'),
    (r'^(?:mbar)$', 'mbar'),
    (r'^(?:kpa)$', 'kPa'),
    (r'^(?:mpa)$', 'MPa'),
    (r'^(?:100xkpa|x100kpa|kpax100|100kpa)$', 'bar'),
    (r'^(?:kgf?/cm2?|kgf?/cm²|kgf?cm2?|kgf?/c[mn]2?|kgf?/cm[23z]?|kg/cm|kgt/cm2?)$', 'kgf/cm²'),
    (r'^(?:°c|℃|degc|oc|ºc)$', '°C'),
    (r'^(?:°f|℉|degf|of|ºf)$', '°F'),
    (r'^(?:inhg|in\.?hg|"hg|inhgvac|in\.hg\.?)$', 'inHg'),
    (r'^(?:inh2o|in\.?h2o|inh20|in\.?w\.?c\.?|inchesofwater|"h2o|"wc|inwc)$', 'inH2O'),
    (r'^(?:mmhg)$', 'mmHg'),
    (r'^(?:mmh2o|mmh20|mmaq|mmwc)$', 'mmH2O'),
    (r'^(?:cmhg)$', 'cmHg'),
    (r'^(?:gpm|g\.p\.m\.?)$', 'GPM'),
    (r'^(?:lpm|l/min|l/m)$', 'L/min'),
    (r'^(?:m3/h|m³/h|cmh)$', 'm³/h'),
    (r'^(?:scfm|cfm|scfh)$', 'CFM'),
    (r'^(?:%|percent)$', '%'),
    (r'^(?:rpm)$', 'rpm'),
]
_UNIT_RE = [(re.compile(p, re.I), u) for p, u in _UNIT_PATTERNS]
_UNIT_INLINE = re.compile(r'(kgf?/cm2?|kgf?/cm²|100xkpa|psig?|mbar|bar|kpa|mpa|inhg|inh2o|mmhg|gpm|°c|°f|℃|℉)', re.I)

# conversion to a common base, per physical dimension
_PRESSURE_TO_PSI = {'psi': 1.0, 'bar': 14.5038, 'kgf/cm²': 14.2233, 'kPa': 0.145038, 'MPa': 145.038,
                    'mbar': 0.0145038, 'inHg': 0.491154, 'inH2O': 0.0361273, 'mmHg': 0.0193368,
                    'mmH2O': 0.00142233, 'Pa': 0.000145038, 'cmHg': 0.193368}


def canonical_unit(text):
    """Map a printed unit string to a canonical unit, or None."""
    if not isinstance(text, str):
        return None
    t = text.strip().replace(' ', '').replace('㎠', 'cm2').replace('／', '/')
    t = t.replace('²', '2') if 'cm' in t.lower() else t
    t = t.strip('.,;:()[]')
    if not t:
        return None
    for rx, unit in _UNIT_RE:
        if rx.match(t):
            return unit
    # OCR damage: 'kgf/cm?', 'kgf/m?', 'kgf/c', 'kg/cmz', 'Lkgt/em', 'kgiom' ...
    low = t.lower().replace('?', '').replace('\u00b2', '')
    letters = re.sub(r'[^a-z]', '', low)
    if 4 <= len(letters) <= 8 and 'kg' in letters[:3] and not letters.startswith('kgs'):
        return 'kgf/cm\u00b2'
    if 4 <= len(letters) <= 6 and letters[0] == 'k' and letters.endswith('cm'):
        return 'kgf/cm\u00b2'                 # 'kpf/cm²', 'kof/cm2': one letter of kgf misread
    if low in ('ps', 'psl', 'ps1', 'pst', 'pai', 'psi.', 'pei', 'p5i'):
        return 'psi'
    return None


def convert(value, unit_from, unit_to):
    """Convert between units of the same physical quantity; None if unknown."""
    if unit_from == unit_to:
        return value
    if unit_from in _PRESSURE_TO_PSI and unit_to in _PRESSURE_TO_PSI:
        return value * _PRESSURE_TO_PSI[unit_from] / _PRESSURE_TO_PSI[unit_to]
    if unit_from == '°C' and unit_to == '°F':
        return value * 1.8 + 32.0
    if unit_from == '°F' and unit_to == '°C':
        return (value - 32.0) / 1.8
    return None


# --------------------------------------------------------------------------- numbers

_NUM_RE = re.compile(r'^[-+]?(?:\d{1,5}(?:\.\d{1,3})?|\.\d{1,3})$')
_CONFUSION = {'O': '0', 'o': '0', 'D': '0', 'Q': '0', 'l': '1', 'I': '1', '|': '1', 'i': '1',
              'S': '5', 's': '5', 'B': '8', 'Z': '2', 'z': '2', 'g': '9', 'q': '9', 'b': '6', 'G': '6'}


def parse_number(text):
    """Return (value, penalty) for a printed scale number, else None.

    ``penalty`` in [0, 1] lowers the weight of tokens that needed character
    repair (for example the letter O read for a zero).
    """
    if not isinstance(text, str):
        return None
    t = text.strip().replace('−', '-').replace('–', '-').replace('—', '-')
    t = t.strip('.,;:\'"`()[]{}<>*~_=')
    if not t or len(t) > 7:
        return None
    if re.match(r'^\d{1,3},\d{1,2}$', t):
        t = t.replace(',', '.')
    if _NUM_RE.match(t):
        if len(t) > 1 and t.lstrip('+-').startswith('0') and not t.lstrip('+-').startswith('0.'):
            return None  # "00", "05": fragments of a larger number
        return float(t), 0.0
    digits = sum(ch.isdigit() for ch in t)
    if len(t) <= 4 and all((ch.isdigit() or ch in _CONFUSION or ch in '.-') for ch in t):
        if digits == 0 and t not in ('O', 'o'):
            return None
        fixed = ''.join(_CONFUSION.get(ch, ch) for ch in t)
        if _NUM_RE.match(fixed) and not (len(fixed) > 1 and fixed.startswith('0') and not fixed.startswith('0.')):
            return float(fixed), 0.45 if digits else 0.6
    return None


def extract(ocr_items):
    """Split OCR tokens into numeric anchors and unit mentions."""
    numbers, units, words = [], [], []
    for it in ocr_items:
        text = it['text']
        box = np.asarray(it['box'], dtype=np.float64)
        cx, cy = box[:, 0].mean(), box[:, 1].mean()
        side_a = np.linalg.norm(box[1] - box[0])
        side_b = np.linalg.norm(box[2] - box[1])
        height = float(min(side_a, side_b))
        unit = canonical_unit(text)
        if unit:
            units.append({'unit': unit, 'x': float(cx), 'y': float(cy), 'score': it['score'], 'text': text})
            continue
        parsed = parse_number(text)
        if parsed is not None:
            value, penalty = parsed
            numbers.append({'value': value, 'x': float(cx), 'y': float(cy), 'height': height,
                            'score': float(it['score']) * (1.0 - penalty), 'text': text, 'box': it['box']})
            continue
        # "100psi", "kgf/cm2x100": number glued to a unit
        m = re.match(r'^([-+]?\d{1,4}(?:\.\d{1,2})?)\s*([A-Za-z°/%"].{0,10})$', text.strip())
        if m and canonical_unit(m.group(2)):
            units.append({'unit': canonical_unit(m.group(2)), 'x': float(cx), 'y': float(cy),
                          'score': it['score'], 'text': text})
            continue
        m = _UNIT_INLINE.search(text.replace(' ', ''))
        if m and canonical_unit(m.group(1)):
            units.append({'unit': canonical_unit(m.group(1)), 'x': float(cx), 'y': float(cy),
                          'score': it['score'] * 0.8, 'text': text})
            continue
        words.append({'text': text, 'x': float(cx), 'y': float(cy), 'score': it['score']})
    return numbers, units, words


# --------------------------------------------------------------------------- model

def _wrap(d):
    return (d + 180.0) % 360.0 - 180.0


class ScaleModel(object):
    """angle(value) = c0 + c1*v + A*sin(2w) + B*cos(2w), w = radians(c0 + c1*v)."""

    def __init__(self, c0, c1, A=0.0, B=0.0):
        self.c0, self.c1, self.A, self.B = float(c0), float(c1), float(A), float(B)

    def angle(self, v):
        base = self.c0 + self.c1 * np.asarray(v, dtype=np.float64)
        w = np.radians(base)
        return base + self.A * np.sin(2 * w) + self.B * np.cos(2 * w)

    def value(self, phi, lo, hi):
        """Invert by bisection on [lo, hi] (the model is monotone there)."""
        a_lo, a_hi = float(self.angle(lo)), float(self.angle(hi))
        target = float(phi)
        if (a_lo - target) * (a_hi - target) > 0:
            return None
        for _ in range(60):
            mid = 0.5 * (lo + hi)
            a_mid = float(self.angle(mid))
            if (a_lo - target) * (a_mid - target) <= 0:
                hi, a_hi = mid, a_mid
            else:
                lo, a_lo = mid, a_mid
        return 0.5 * (lo + hi)

    def as_dict(self):
        return {'c0': self.c0, 'c1': self.c1, 'A': self.A, 'B': self.B}


def _fit_linear(phi, val, w):
    A = np.stack([np.ones_like(val), val], axis=1)
    sw = np.sqrt(w)
    sol, _, _, _ = np.linalg.lstsq(A * sw[:, None], phi * sw, rcond=None)
    return float(sol[0]), float(sol[1])


def _fit_harmonic(phi, val, w, c0, c1, rounds=3):
    A_, B_ = 0.0, 0.0
    for _ in range(rounds):
        wv = np.radians(c0 + c1 * val)
        M = np.stack([np.ones_like(val), val, np.sin(2 * wv), np.cos(2 * wv)], axis=1)
        sw = np.sqrt(w)
        # mild ridge on the harmonic terms keeps sparse fits stable
        reg = np.diag([0.0, 0.0, 0.05, 0.05])
        lhs = (M * sw[:, None]).T.dot(M * sw[:, None]) + reg
        rhs = (M * sw[:, None]).T.dot(phi * sw)
        try:
            sol = np.linalg.solve(lhs, rhs)
        except np.linalg.LinAlgError:
            break
        c0, c1, A_, B_ = [float(x) for x in sol]
    amp = math.hypot(A_, B_)
    if amp > 22.0:  # more than a 2:1 ellipse; not credible, keep linear
        return None
    return ScaleModel(c0, c1, A_, B_)


def _ransac(anchors, tol_deg=11.0):
    """Best linear angle(value) model over anchor pairs. Returns (model, inlier idx)."""
    n = len(anchors)
    phi = np.array([a['phi'] for a in anchors])
    val = np.array([a['value'] for a in anchors])
    wgt = np.array([max(0.05, a['score']) for a in anchors])
    best = None
    for i in range(n):
        for j in range(i + 1, n):
            dv = val[j] - val[i]
            dp = phi[j] - phi[i]
            if abs(dv) < 1e-9 or abs(dp) < 12.0:
                continue
            c1 = dp / dv
            c0 = phi[i] - c1 * val[i]
            res = np.abs(phi - (c0 + c1 * val))
            inl = res <= tol_deg
            vals_in = np.unique(val[inl])
            if len(vals_in) < 2:
                continue
            span = abs(c1) * (vals_in.max() - vals_in.min())
            if span > 348.0 or span < 25.0:
                continue
            # one physical position per value: duplicates at different angles do not add support
            score = 0.0
            seen = {}
            for k in np.where(inl)[0]:
                key = float(val[k])
                seen[key] = max(seen.get(key, 0.0), float(wgt[k]) * (1.0 - res[k] / (2.5 * tol_deg)))
            score = sum(seen.values())
            if c1 < 0:
                score *= 0.93  # counter-clockwise scales exist but are rare
            if best is None or score > best[0]:
                best = (score, c0, c1, inl.copy())
    if best is None:
        return None, []
    return (best[1], best[2]), list(np.where(best[3])[0])


def arc_agreement(model, v_lo, v_hi, step, arc):
    """How well a linear scale model agrees with the graduated arc found from the ticks.

    ``arc`` is dict(start, end) of clock angles. Returns a score in [0, 1]:
    1 when the model puts a natural scale start (zero or the lowest recognised
    number) at the arc start and a round multiple of the step at the arc end.
    """
    if arc is None or step <= 0 or abs(model.c1) < 1e-9:
        return None
    start, end = arc['start'], arc['end']
    if model.c1 < 0:
        start, end = end, start
    v_s = (start - model.c0) / model.c1
    v_e = (end - model.c0) / model.c1
    # start: zero or a recognised number; end: a multiple of the step at/after the top number
    d_s = min(abs(v_s - 0.0), abs(v_s - v_lo)) / step
    k = round(v_e / step)
    d_e = abs(v_e - k * step) / step
    if v_e < v_hi - 0.4 * step:
        d_e = max(d_e, (v_hi - v_e) / step)
    score = max(0.0, 1.0 - d_s / 0.5) * max(0.0, 1.0 - d_e / 0.5)
    return float(score)


def _arc_anchors(model, values, step, arc, used):
    """Anchors at the first and last graduation mark, valued from the fitted scale.

    The end marks are located from the ticks (no text involved). When the fitted
    scale says that the first mark is zero and/or the last mark is a round
    multiple of the step beyond the highest recognised number, those marks become
    anchors, so that a pointer near either end is interpolated, not extrapolated.
    """
    if arc is None or step <= 0 or abs(model.c1) < 1e-9 or len(values) < 2:
        return []
    start, end = (arc['start'], arc['end']) if model.c1 > 0 else (arc['end'], arc['start'])
    out = []
    v_lo, v_hi = values[0], values[-1]
    phis = sorted(a['phi'] for a in used)
    span_lo, span_hi = phis[0], phis[-1]

    def unwrap(phi):
        # choose the wrap nearest to the recognised numbers' span
        best = phi
        for alt in (phi - 360.0, phi + 360.0):
            if abs(alt - (span_lo + span_hi) / 2.0) < abs(best - (span_lo + span_hi) / 2.0):
                best = alt
        return best
    s_phi, e_phi = unwrap(start), unwrap(end)
    v_s = (s_phi - model.c0) / model.c1
    v_e = (e_phi - model.c0) / model.c1
    # the end mark must sit where the fitted scale expects a round value, within a few degrees
    tol_units = 6.0 / abs(model.c1)
    if v_lo > 0 and abs(v_s) <= min(0.35 * step, tol_units) and v_lo - 0.0 >= 0.6 * step:
        out.append({'value': 0.0, 'phi': float(s_phi), 'r': None, 'score': 0.8, 'virtual': 'arc_start', 'x': None, 'y': None})
    k = round(v_e / step) * step
    if abs(v_e - k) <= min(0.30 * step, tol_units) and k - v_hi >= 0.6 * step and k - v_hi <= 4.0 * step:
        out.append({'value': float(k), 'phi': float(e_phi), 'r': None, 'score': 0.8, 'virtual': 'arc_end', 'x': None, 'y': None})
    return out


def _drop_off_step(chosen):
    """Remove one stray number at either end of a regular scale.

    A small print mark read as a number (e.g. "10" beside the 50 of a 50-550 scale)
    can sit at an angle the scale tolerates and still bend the fit. With at least five
    other distinct values on a regular step, an end value whose gap to its neighbour is
    not a usual fraction of that step (1/2, 1, 3/2, 2, 3) is dropped."""
    values = sorted({a['value'] for a in chosen})
    if len(values) < 6:
        return chosen
    step = float(np.median(np.diff(values)))
    if step <= 0:
        return chosen
    drop = set()
    for end, near in ((values[0], values[1]), (values[-1], values[-2])):
        ratio = abs(near - end) / step
        if min(abs(ratio - r) for r in (0.5, 1.0, 1.5, 2.0, 3.0)) > 0.12:
            drop.add(end)
    if not drop or len(values) - len(drop) < 5:
        return chosen
    return [a for a in chosen if a['value'] not in drop]


def fit_scales(numbers, pivot, radius, max_scales=3, arc=None, transform=None):
    """Group anchors into printed scales and fit one model per scale.

    ``numbers`` come from :func:`extract`; ``pivot`` and ``radius`` are in the
    same pixel frame as the OCR boxes. Returns a list of scale dicts, strongest
    first.
    """
    anchors = []
    for it in numbers:
        dx, dy = it['x'] - pivot[0], it['y'] - pivot[1]
        if transform is not None:
            # dial frame: the tick ring is the unit circle and angles are undistorted
            qx = transform[0][0] * dx + transform[0][1] * dy
            qy = transform[1][0] * dx + transform[1][1] * dy
            r = math.hypot(qx, qy)
            if r < 0.30 or r > 1.45:
                continue
            dx, dy = qx, qy
        else:
            r = math.hypot(dx, dy) / max(radius, 1e-6)
            if r < 0.22 or r > 1.30:
                continue
        a = dict(it)
        a['phi'] = vec_to_clock(dx, dy)
        a['r'] = r
        anchors.append(a)
    scales = []
    remaining = list(range(len(anchors)))
    for _ in range(max_scales):
        subset = [anchors[k] for k in remaining]
        if len(subset) < 2:
            break
        lin, inl = _ransac(subset)
        if lin is None:
            break
        chosen = [subset[k] for k in inl]
        kept = _drop_off_step(chosen)
        dropped = [a for a in chosen if a not in kept]
        chosen = kept
        phi = np.array([a['phi'] for a in chosen])
        val = np.array([a['value'] for a in chosen])
        wgt = np.array([max(0.05, a['score']) for a in chosen])
        if len(np.unique(val)) < 2:
            break
        c0, c1 = _fit_linear(phi, val, wgt)
        model = ScaleModel(c0, c1)
        if len(np.unique(val)) >= 6:
            harmonic = _fit_harmonic(phi, val, wgt, c0, c1)
            if harmonic is not None:
                model = harmonic
        res = np.abs(phi - model.angle(val))
        tight = 6.5 if len(np.unique(val)) >= 5 else 9.0
        keep = res <= tight
        if keep.sum() >= 2 and len(np.unique(val[keep])) >= 2 and keep.sum() < len(chosen):
            chosen = [a for a, k in zip(chosen, keep) if k]
            phi, val, wgt = phi[keep], val[keep], wgt[keep]
            c0, c1 = _fit_linear(phi, val, wgt)
            model = ScaleModel(c0, c1)
            if len(np.unique(val)) >= 6:
                harmonic = _fit_harmonic(phi, val, wgt, c0, c1)
                if harmonic is not None:
                    model = harmonic
            res = np.abs(phi - model.angle(val))
        # merge duplicates of one value (keep the best supported)
        by_value = {}
        for a, rs in zip(chosen, res):
            key = a['value']
            if key not in by_value or rs < by_value[key][1]:
                by_value[key] = (a, float(rs))
        used = sorted((v[0] for v in by_value.values()), key=lambda a: a['phi'])
        values = sorted(by_value)
        if len(values) < 2:
            break
        diffs = np.diff(values)
        step = float(np.median(diffs)) if len(diffs) else 0.0
        radii = [a['r'] for a in used if a.get('r') is not None]
        agreement = arc_agreement(model, float(values[0]), float(values[-1]), step, arc)
        virtual = _arc_anchors(model, values, step, arc, used)
        if virtual:
            used = sorted(used + virtual, key=lambda a: a['phi'])
            values = sorted(set(values) | {a['value'] for a in virtual})
        scales.append({'model': model, 'anchors': used, 'n': len(values) - len(virtual), 'arc_agreement': agreement,
                       'n_virtual': len(virtual),
                       'v_lo': float(values[0]), 'v_hi': float(values[-1]), 'step': step,
                       'rms_deg': float(np.sqrt(np.mean([by_value[v][1] ** 2 for v in values if v in by_value]))),
                       'deg_per_unit': float(model.c1), 'mean_r': float(np.mean(radii)),
                       'sweep_deg': float(abs(model.c1) * (max(by_value) - min(by_value))),
                       'clockwise': model.c1 > 0, 'unit': None})
        used_ids = {id(a) for a in chosen} | {id(a) for a in dropped}
        remaining = [k for k in remaining if id(anchors[k]) not in used_ids]
    scales.sort(key=lambda s: (-(s['n'] >= 3), -s['n'], s['rms_deg']))
    return scales, anchors


NICE_FULL_SCALES = (1, 1.6, 2, 2.5, 3, 3.5, 4, 5, 6, 7, 10, 11, 14, 15, 16, 20, 21, 25, 30, 35, 40, 50, 60, 70,
                    75, 80, 100, 110, 120, 140, 150, 160, 200, 230, 250, 300, 350, 400, 500, 600, 700, 800,
                    1000, 1100, 1500, 1600, 2000, 2500, 3000, 4000, 5000, 6000, 10000)


def _snap_nice(value, rel=0.04):
    best = None
    for n in NICE_FULL_SCALES:
        err = abs(value - n) / n
        if err <= rel and (best is None or err < best[0]):
            best = (err, float(n))
    return None if best is None else best[1]


def fit_arc_scale(anchors, arc):
    """Scale from the graduated arc plus whatever numbers were read.

    The first and last graduation marks (found from the ticks) pin the two ends
    of the scale. The scale is taken to start at zero unless a number is printed
    at its start. Each recognised number proposes a full-scale value; the
    proposal that the most numbers agree with is kept, and a full-scale value
    within 4 % of a customary one is snapped to it. Works with a single number.
    Returns a scale dict (same shape as fit_scales) or None.
    """
    if arc is None or not anchors:
        return None
    start, end = arc['start'], arc['end']
    sweep = (end - start) % 360.0
    if not 150.0 <= sweep <= 330.0:
        return None
    usable = []
    for a in anchors:
        rel = (a['phi'] - start) % 360.0
        if rel > 360.0 - 12.0:
            rel -= 360.0
        if -12.0 <= rel <= sweep + 12.0 and a['value'] >= 0:
            usable.append((a, rel))
    if not usable:
        return None
    v_min = 0.0
    for a, rel in usable:
        if abs(rel) <= 9.0 and a['value'] != 0 and a['value'] < min(x['value'] for x, _ in usable if x is not a) \
                if len(usable) > 1 else False:
            v_min = float(a['value'])
    best = None
    for a, rel in usable:
        if a['value'] <= v_min or rel < 20.0:
            continue
        full = v_min + (a['value'] - v_min) * sweep / rel
        nice = _snap_nice(full)
        target = nice if nice is not None else full
        per_unit = sweep / (target - v_min)
        matched, sq = [], 0.0
        for b, rb in usable:
            pred = (b['value'] - v_min) * per_unit
            if abs(pred - rb) <= 7.0:
                matched.append(b)
                sq += (pred - rb) ** 2
        values = {m['value'] for m in matched if m['value'] != v_min}
        if not values:
            continue
        score = len(values) + (0.5 if nice is not None else 0.0) - math.sqrt(sq / len(matched)) / 14.0
        if best is None or score > best[0]:
            best = (score, target, nice is not None, matched, math.sqrt(sq / len(matched)))
    if best is None:
        return None
    score, full, snapped, matched, rms = best
    n = len({m['value'] for m in matched})
    if n == 1 and not snapped:
        return None  # one number and an unusual full scale: not enough evidence
    c1 = sweep / (full - v_min)
    c0 = start - c1 * v_min
    model = ScaleModel(c0, c1)
    by_value = {}
    for m in matched:
        by_value.setdefault(m['value'], m)
    used = []
    for v, m in by_value.items():
        rel = (m['phi'] - start) % 360.0
        if rel > 348.0:
            rel -= 360.0
        used.append(dict(m, phi=start + rel))
    ends = []
    if v_min not in by_value:
        ends.append({'value': v_min, 'phi': float(start), 'r': None, 'score': 0.8, 'virtual': 'arc_start', 'x': None, 'y': None})
    if full not in by_value:
        ends.append({'value': float(full), 'phi': float(start + sweep), 'r': None, 'score': 0.8, 'virtual': 'arc_end', 'x': None, 'y': None})
    used = sorted(used + ends, key=lambda z: z['phi'])
    values = sorted({u['value'] for u in used})
    real = sorted(by_value)
    step = float(np.median(np.diff(real))) if len(real) >= 2 else float(full - v_min) / 4.0
    radii = [u['r'] for u in used if u.get('r') is not None]
    return {'model': model, 'anchors': used, 'n': n, 'n_virtual': len(ends), 'arc_agreement': 1.0,
            'v_lo': float(values[0]), 'v_hi': float(values[-1]), 'step': step, 'rms_deg': float(rms),
            'deg_per_unit': float(c1), 'mean_r': float(np.mean(radii)) if radii else 0.0, 'sweep_deg': float(sweep),
            'clockwise': True, 'unit': None, 'source': 'tick_arc', 'full_scale_snapped': bool(snapped)}


def prior_scale(table, arc, unit=None):
    """Scale of a commissioned gauge laid onto the graduated arc measured in this image.

    ``table`` is the approved scale as (fraction of the arc from its first to its
    last graduation mark, value) pairs. Only the arc is measured at run time, so
    the result does not depend on text recognition or on the exact viewpoint.
    """
    start = float(arc['start'])
    sweep = (float(arc['end']) - start) % 360.0
    pts = sorted((float(t['f']), float(t['value'])) for t in table)
    if len(pts) < 2 or sweep < 60.0 or pts[-1][0] - pts[0][0] < 0.2 or pts[-1][1] == pts[0][1]:
        return None
    anchors = [{'value': v, 'phi': float(start + f * sweep), 'r': None, 'score': 1.0, 'virtual': 'commissioned',
                'x': None, 'y': None} for f, v in pts]
    values = [v for _, v in pts]
    c1 = (anchors[-1]['phi'] - anchors[0]['phi']) / (pts[-1][1] - pts[0][1])
    c0 = anchors[0]['phi'] - c1 * pts[0][1]
    return {'model': ScaleModel(c0, c1), 'anchors': anchors, 'n': len(anchors), 'n_virtual': len(anchors),
            'arc_agreement': None, 'v_lo': float(min(values)), 'v_hi': float(max(values)),
            'step': float(max(values) - min(values)) / max(1, len(anchors) - 1), 'rms_deg': 0.0,
            'deg_per_unit': float(c1), 'mean_r': 0.0, 'sweep_deg': float(abs(anchors[-1]['phi'] - anchors[0]['phi'])),
            'clockwise': bool(c1 > 0), 'unit': unit, 'source': 'commissioned_arc'}


def read_scale(scale, phi):
    """Convert a pointer clock angle into a value on one scale.

    Between two recognised numbers the value is interpolated between them.
    Outside the recognised numbers the nearest segment is continued linearly
    (the fitted model is not trusted beyond its support). A pointer resting
    below a scale that starts at zero reads zero.
    Returns dict(value, method, beyond, clamped).
    """
    model = scale['model']
    pts = sorted(((a['phi'], a['value']) for a in scale['anchors']), key=lambda p: p[0])
    lo, hi = scale['v_lo'], scale['v_hi']
    step = scale['step'] or (hi - lo)
    if len(pts) < 2:
        return {'value': None, 'method': 'outside_scale', 'beyond': None, 'clamped': False}
    # choose the wrap of phi that is closest to the anchor span
    a_min, a_max = pts[0][0], pts[-1][0]
    best_phi, best_dist = phi, None
    for alt in (phi, phi + 360.0, phi - 360.0):
        dist = 0.0 if a_min <= alt <= a_max else min(abs(alt - a_min), abs(alt - a_max))
        if best_dist is None or dist < best_dist:
            best_phi, best_dist = alt, dist
    phi = best_phi
    value, method = None, None
    for (p0, v0), (p1, v1) in zip(pts[:-1], pts[1:]):
        if p0 <= phi <= p1 and p1 - p0 > 1e-6:
            value, method = v0 + (v1 - v0) * (phi - p0) / (p1 - p0), 'interpolated'
            if abs(v1 - v0) > 2.5 * step > 0:
                modelled = model.value(phi, min(v0, v1), max(v0, v1))
                if modelled is not None:
                    value, method = modelled, 'modelled'
            break
    if value is None:
        if best_dist > 150.0:
            return {'value': None, 'method': 'outside_scale', 'beyond': None, 'clamped': False}
        # continue the nearest end segment; use up to three anchors for its slope
        end = pts[:3] if phi < a_min else pts[-3:]
        ps = np.array([p for p, _ in end])
        vs = np.array([v for _, v in end])
        slope = np.polyfit(ps, vs, 1)[0] if len(end) >= 2 and np.ptp(ps) > 1e-6 else 0.0
        anchor = pts[0] if phi < a_min else pts[-1]
        value, method = anchor[1] + slope * (phi - anchor[0]), 'extrapolated'
        # between zero and the first recognised number of a scale that plainly starts at zero
        if -0.5 * step <= value <= lo and lo > 0 and model.c1 * (phi - anchor[0]) < 0:
            # below the first recognised number of a scale that runs down to zero
            method = 'extended_to_zero'
        elif best_dist > 75.0:
            return {'value': None, 'method': 'outside_scale', 'beyond': None, 'clamped': False}
    clamped = False
    beyond = 0.0
    if value < lo:
        beyond = 0.0 if method == 'extended_to_zero' else (lo - value) / max(step, 1e-9)
        # scale that starts at zero (or whose continuation would cross zero): pointer on its rest stop
        if lo <= 0 or (lo - step <= 0 and value < 0):
            floor = lo if lo <= 0 else 0.0
            if value < floor:
                value, clamped = floor, True
                beyond = min(beyond, 0.0)
    elif value > hi:
        beyond = (value - hi) / max(step, 1e-9)
    return {'value': float(value), 'method': method, 'beyond': float(beyond), 'clamped': clamped}


def temperature_legend(words):
    """'°C' / '°F' for a dial that carries the word THERMOMETER, else None.

    The degree sign and letter are printed small and are rarely read cleanly;
    the legend plus a C- or F-like token is taken as the unit.
    """
    texts = [w['text'] for w in words]
    joined = ' '.join(texts).upper()
    if not any(k in joined for k in ('THERM', 'RMOM', 'MOMET', 'OMETER')):
        return None
    f_like = any(re.match(r'^[\u00b0o\u00ba]?F[a-z]{0,2}$', t.strip()) for t in texts)
    c_like = any(re.match(r'^[\u00b0o\u00ba]?C[a-zA-Z/]{0,2}$', t.strip()) for t in texts)
    if f_like and not c_like:
        return '\u00b0F'
    return '\u00b0C'


def assign_units(scales, units, readings, words=()):
    """Attach units to scales using printed unit text and scale-to-scale ratios.

    ``readings`` is the list of per-scale values at the pointer (same order).
    Two scales that are read by one pointer must be related by a physical
    conversion; the ratio of their slopes identifies pairs such as psi/bar.
    """
    found = []
    for u in units:
        if u['unit'] not in found:
            found.append(u['unit'])
    pressure = [u for u in found if u in _PRESSURE_TO_PSI]
    notes = []
    if len(scales) >= 2 and scales[0]['n'] >= 3 and scales[1]['n'] >= 2:
        s0, s1 = scales[0], scales[1]
        ratio = abs(s1['deg_per_unit'] / s0['deg_per_unit'])  # units of s0 per unit of s1
        big, small = (s0, s1) if ratio > 1 else (s1, s0)
        ratio = max(ratio, 1.0 / max(ratio, 1e-9))
        pair = None
        candidates = [('psi', 'bar', 14.5038), ('psi', 'kgf/cm²', 14.2233), ('kPa', 'bar', 100.0),
                      ('kPa', 'kgf/cm²', 98.0665), ('kPa', 'psi', 6.89476), ('psi', 'MPa', 145.038),
                      ('bar', 'MPa', 10.0), ('kgf/cm²', 'MPa', 10.1972), ('inH2O', 'kPa', 4.01463),
                      ('mmHg', 'inHg', 25.4), ('inHg', 'psi', 2.03602), ('kPa', 'inHg', 3.38639)]
        for hi_unit, lo_unit, k in candidates:
            if abs(math.log(ratio / k)) < 0.10:
                if hi_unit in found or lo_unit in found or not pressure:
                    score = (hi_unit in found) + (lo_unit in found)
                    if pair is None or score > pair[0]:
                        pair = (score, hi_unit, lo_unit)
        if pair is not None:
            big['unit'], small['unit'] = pair[1], pair[2]
            notes.append('units from scale ratio %.2f' % ratio)
            return notes
        # temperature pair: F = 1.8 C + 32
        if ('°C' in found or '°F' in found) and abs(math.log(ratio / 1.8)) < 0.12:
            big['unit'], small['unit'] = '°F', '°C'
            notes.append('temperature dual scale')
            return notes
    if scales and not found:
        legend = temperature_legend(words)
        if legend:
            scales[0]['unit'] = legend
            notes.append('unit from the THERMOMETER legend')
    if scales and len(found) == 1:
        scales[0]['unit'] = found[0]
        notes.append('single printed unit')
    elif scales and len(found) >= 2:
        # one recovered scale, several printed units: choose by plausibility of range
        s = scales[0]
        if 'psi' in found and any(u in found for u in ('bar', 'kgf/cm²', 'MPa', 'kPa')):
            other = [u for u in found if u in ('bar', 'kgf/cm²', 'MPa', 'kPa')][0]
            # the psi scale carries the larger numbers except against kPa
            k = _PRESSURE_TO_PSI[other]
            psi_is_bigger = k > 1.0
            # use printed number sizes: decide from the leftover numbers when possible
            s['unit_candidates'] = ['psi', other]
            s['unit'] = None
            s['unit_rule'] = 'psi_has_larger_numbers' if psi_is_bigger else 'psi_has_smaller_numbers'
            notes.append('two pressure units printed; resolved by leftover numbers')
        else:
            s['unit'] = None
            s['unit_candidates'] = found[:3]
            notes.append('several printed units; unit left open')
    return notes


def resolve_unit_from_leftovers(scale, anchors):
    """Decide which of two printed pressure units belongs to a recovered scale.

    The numbers that did NOT fit the recovered scale belong to the other scale;
    whether they are larger or smaller at the same angle tells which is which.
    """
    cand = scale.get('unit_candidates')
    if not cand or len(cand) != 2 or cand[0] != 'psi':
        return None
    other = cand[1]
    if other not in _PRESSURE_TO_PSI:
        # psi printed beside a non-pressure unit (a thermometer legend, a display): nothing to resolve
        return None
    k = _PRESSURE_TO_PSI[other]  # psi per unit of `other`
    used = {id(a) for a in scale['anchors']}
    model = scale['model']
    votes_psi, votes_other = 0.0, 0.0
    # customary ranges: a pressure scale ending at 25 or less is not psi on a dual dial;
    # one ending at 100 or more is not bar / kgf/cm2
    top = max(abs(scale['v_hi']), abs(scale['v_lo']))
    if other in ('bar', 'kgf/cm\u00b2'):
        if top <= 25:
            votes_other += 0.6
        elif top >= 100:
            votes_psi += 0.6
    for a in anchors:
        if id(a) in used or a['value'] == 0:
            continue
        here = model.value(a['phi'], scale['v_lo'] - 2 * (scale['step'] or 1), scale['v_hi'] + 2 * (scale['step'] or 1))
        if here is None or here <= 0:
            continue
        ratio = a['value'] / here
        # leftover reads `ratio` times the recovered scale at the same place
        if abs(math.log(max(ratio, 1e-9) * k)) < 0.25:
            votes_psi += a['score']       # leftover = recovered / k  -> recovered is psi
        elif abs(math.log(max(ratio, 1e-9) / k)) < 0.25:
            votes_other += a['score']     # leftover = recovered * k  -> recovered is `other`
    if votes_psi > votes_other and votes_psi > 0.5:
        return 'psi'
    if votes_other > votes_psi and votes_other > 0.5:
        return other
    return None


def _circle_from_3(p1, p2, p3):
    ax, ay = p1
    bx, by = p2
    cx, cy = p3
    d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-6:
        return None
    ux = ((ax * ax + ay * ay) * (by - cy) + (bx * bx + by * by) * (cy - ay) + (cx * cx + cy * cy) * (ay - by)) / d
    uy = ((ax * ax + ay * ay) * (cx - bx) + (bx * bx + by * by) * (ax - cx) + (cx * cx + cy * cy) * (bx - ax)) / d
    return ux, uy, math.hypot(ax - ux, ay - uy)


def _fit_circle(xs, ys):
    """Algebraic least-squares circle (Kasa)."""
    A = np.stack([2 * xs, 2 * ys, np.ones_like(xs)], axis=1)
    b = xs * xs + ys * ys
    try:
        sol, _, _, _ = np.linalg.lstsq(A, b, rcond=None)
    except np.linalg.LinAlgError:
        return None
    cx, cy = float(sol[0]), float(sol[1])
    r2 = sol[2] + cx * cx + cy * cy
    if r2 <= 0:
        return None
    return cx, cy, float(math.sqrt(r2))


def _ring_support(xs, ys, val, wgt, cx, cy, r, tol=0.14):
    """Numbers on the ring (radius r about cx,cy) whose values advance linearly with angle."""
    d = np.hypot(xs - cx, ys - cy)
    on = np.abs(d - r) < tol * r
    if len(np.unique(val[on])) < 4:
        return None
    idx = np.where(on)[0]
    phi = np.degrees(np.arctan2(-(xs[idx] - cx), ys[idx] - cy)) % 360.0
    v = val[idx]
    best = None
    n = len(idx)
    for i in range(n):
        for j in range(i + 1, n):
            dv = v[j] - v[i]
            dp = phi[j] - phi[i]
            if abs(dv) < 1e-9 or abs(dp) < 12.0:
                continue
            c1 = dp / dv
            c0 = phi[i] - c1 * v[i]
            res = np.abs(phi - (c0 + c1 * v))
            inl = res <= 8.0
            distinct = len(np.unique(v[inl]))
            if distinct < 4:
                continue
            span = abs(c1) * (v[inl].max() - v[inl].min())
            if span > 348.0 or span < 70.0:
                continue
            rms = float(np.sqrt(np.mean(res[inl] ** 2)))
            ragged = float(d[idx][inl].std() / r)
            score = distinct - rms / 4.0 - 10.0 * ragged
            if best is None or score > best[0]:
                best = (score, idx[inl], distinct, rms)
    return best


def _grid_center(xs, ys, val, wgt, center0, radius, search=0.24):
    """Fallback: centre that makes value advance most linearly with angle on one ring."""
    best = None
    for span, steps in ((search, 7), (search / 3.0, 5), (search / 9.0, 5)):
        base = best[1] if best is not None else center0
        for dy in np.linspace(-span, span, steps):
            for dx in np.linspace(-span, span, steps):
                cx, cy = base[0] + dx * radius, base[1] + dy * radius
                d = np.hypot(xs - cx, ys - cy)
                r = float(np.median(d))
                sup = _ring_support(xs, ys, val, wgt, cx, cy, r, tol=0.20)
                if sup is None:
                    continue
                if best is None or sup[0] > best[0][0]:
                    best = (sup, (cx, cy), r)
    if best is None:
        return None
    sup, (cx, cy), r = best
    d_all = np.hypot(xs - cx, ys - cy)
    ring = float(np.median(d_all[sup[1]]))
    near = d_all[(d_all > 0.5 * ring) & (d_all < 1.9 * ring)]
    outer = float(max(ring, np.percentile(near, 90))) if near.size else ring
    return {'center': (float(cx), float(cy)), 'ring_radius': ring, 'outer_radius': outer,
            'n': int(sup[2]), 'rms_deg': float(sup[3]), 'method': 'grid'}


def find_center(numbers, center0, radius):
    """Estimate the scale centre from the printed numbers alone.

    The numbers of one scale sit on a ring around the pointer pivot, and their
    values advance linearly with the angle about that pivot. Circles through
    triples of numbers propose centres; the centre whose ring holds the most
    numbers in a consistent angular order wins and is refined by a
    least-squares circle fit. Returns dict(center, ring_radius, outer_radius,
    n, rms_deg) or None when fewer than four usable numbers exist.
    """
    usable = [n for n in numbers if math.hypot(n['x'] - center0[0], n['y'] - center0[1]) < 1.35 * radius]
    if len({n['value'] for n in usable}) < 4:
        return None
    usable = sorted(usable, key=lambda n: -n['score'])[:18]
    xs = np.array([n['x'] for n in usable])
    ys = np.array([n['y'] for n in usable])
    val = np.array([n['value'] for n in usable])
    wgt = np.array([max(0.05, n['score']) for n in usable])
    m = len(usable)
    proposals = []
    for i in range(m):
        for j in range(i + 1, m):
            for k in range(j + 1, m):
                c = _circle_from_3((xs[i], ys[i]), (xs[j], ys[j]), (xs[k], ys[k]))
                if c is None:
                    continue
                cx, cy, r = c
                if not (0.28 * radius < r < 1.15 * radius):
                    continue
                if math.hypot(cx - center0[0], cy - center0[1]) > 0.40 * radius:
                    continue
                d = np.hypot(xs - cx, ys - cy)
                count = int((np.abs(d - r) < 0.14 * r).sum())
                if count >= 4:
                    proposals.append((count, cx, cy, r))
    if not proposals:
        return _grid_center(xs, ys, val, wgt, center0, radius)
    proposals.sort(key=lambda z: -z[0])
    best = None
    seen = []
    for count, cx, cy, r in proposals[:400]:
        if any(abs(cx - s[0]) < 0.02 * radius and abs(cy - s[1]) < 0.02 * radius and abs(r - s[2]) < 0.03 * radius
               for s in seen):
            continue
        seen.append((cx, cy, r))
        if len(seen) > 60:
            break
        sup = _ring_support(xs, ys, val, wgt, cx, cy, r)
        if sup is None:
            continue
        if best is None or sup[0] > best[0][0]:
            best = (sup, cx, cy, r)
    if best is None:
        return _grid_center(xs, ys, val, wgt, center0, radius)
    sup, cx, cy, r = best
    for _ in range(2):
        fit = _fit_circle(xs[sup[1]], ys[sup[1]])
        if fit is None:
            break
        again = _ring_support(xs, ys, val, wgt, fit[0], fit[1], fit[2])
        if again is None or again[0] < sup[0] - 0.25:
            break
        sup, cx, cy, r = again, fit[0], fit[1], fit[2]
    d_all = np.hypot(xs - cx, ys - cy)
    near = d_all[(d_all > 0.5 * r) & (d_all < 1.9 * r)]
    outer = float(max(r, np.percentile(near, 90))) if near.size else r
    return {'center': (float(cx), float(cy)), 'ring_radius': float(r), 'outer_radius': outer,
            'n': int(sup[2]), 'rms_deg': float(sup[3])}


def scale_span(scale):
    """Clock-angle interval (lo, hi) covered by the scale, including its natural start.

    When the lowest recognised number is not zero but zero is at most a few steps
    away, the scale is taken to start at zero (that number was simply not read).
    """
    step = scale['step'] or (scale['v_hi'] - scale['v_lo'])
    v0, v1 = scale['v_lo'], scale['v_hi']
    if v0 > 0 and v0 <= 3.0 * step:
        v0 = 0.0
    a0 = float(scale['model'].c0 + scale['model'].c1 * v0)
    a1 = float(scale['model'].c0 + scale['model'].c1 * (v1 + 0.5 * step))
    return (min(a0, a1), max(a0, a1))


def angle_position(scale, phi):
    """Where a clock angle lies relative to the scale.

    Returns (kind, degrees): 'on_scale'; 'below_start' / 'above_end' with the
    distance in degrees to that end of the scale.
    """
    lo, hi = scale_span(scale)
    best = None
    for alt in (phi, phi + 360.0, phi - 360.0):
        if lo <= alt <= hi:
            return 'on_scale', 0.0
        d_lo, d_hi = lo - alt, alt - hi
        for kind, dist in (('below_start', d_lo), ('above_end', d_hi)):
            if dist > 0 and (best is None or dist < best[1]):
                best = (kind, dist)
    if scale['model'].c1 < 0 and best is not None:
        best = ('above_end' if best[0] == 'below_start' else 'below_start', best[1])
    return best if best is not None else ('on_scale', 0.0)


def angle_of(scale, value):
    """Clock angle (frame of the anchors) at which ``value`` sits on the scale."""
    pts = sorted(((a['value'], a['phi']) for a in scale['anchors']), key=lambda p: p[0])
    if len(pts) < 2:
        return float(scale['model'].c0 + scale['model'].c1 * value)
    for (v0, p0), (v1, p1) in zip(pts[:-1], pts[1:]):
        if v0 <= value <= v1 and v1 > v0:
            return float(p0 + (p1 - p0) * (value - v0) / (v1 - v0))
    (v0, p0), (v1, p1) = (pts[0], pts[1]) if value < pts[0][0] else (pts[-2], pts[-1])
    return float(p0 + (p1 - p0) * (value - v0) / (v1 - v0))


def angle_in_scale(scale, phi, margin_deg=14.0):
    """True when a clock angle lies on the printed scale (with a small margin)."""
    kind, dist = angle_position(scale, phi)
    return kind == 'on_scale' or dist <= margin_deg
