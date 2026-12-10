"""Drive keypad screens (1.6.2): the lit LCD of a variable-speed drive panel (ABB ACS assistant panel style) shows
big rows "value unit", e.g. "2757 rpm / 46.1 Hz / 48.2 A". The generic display reader loses rows on these screens
(its text finder drops the lower rows). This reader:

* finds the lit LCD and straightens it;
* finds the big-font rows from the ink profile and splits each row at the units column shared by all rows
  (numbers right-aligned, units left-aligned);
* reads each number with the digit-only recogniser on three views of the screen, two crops each (6 votes), and
  each unit with the full recogniser;
* accepts a value (READ) only when it is checked:
    - speed (rpm) and frequency (Hz) must agree with an AC motor: rpm / Hz = 120 / poles (60, 30, 20, 15) less at
      most 3.5 % slip, or both zero (stopped drive);
    - current (A) only on a screen confirmed that way, read the same way at least 5 times of 6 with a recogniser
      probability of at least 0.7, with the decimals the asset table lists, and 0 on a stopped drive;
    - every value inside the range the asset table lists.
  Everything else is sent for REVIEW with the value as candidate. A frequency read without its decimal point is
  restored to the listed decimals only when the motor check then holds.

Used only when the asset table lists the screen's values with units rpm and Hz (hybrid._classical).
Reference: 53 screens read by eye (developer/mission_review_2026-12-05/display_truth.json).
"""
import collections
import re
import time

import cv2
import numpy as np

LCD_W = 960
POLES = (60.0, 30.0, 20.0, 15.0)
SLIP_MIN = 0.965          # at most 3.5 % slip (the 45 reference screens: 0.3 to 1.4 %)
UNITS = [(r'^(?:rpm|rpn|rprn|r/min|cpm|rpu|rp|rpw)$', 'rpm'), (r'^(?:hz|h2|hx|nz|he)$', 'Hz'), (r'^(?:a|4)$', 'A'),
         (r'^(?:ma|m4)$', 'mA'), (r'^%', '%'), (r'^(?:vdc)$', 'VDC'), (r'^(?:v|vlts|volts?)$', 'V')]
NUMBER = re.compile(r'-?\d{1,5}(?:\.\d{1,3})?')


def applies(specs):
    """True for a drive screen: the asset table lists a speed in rpm and a frequency in Hz."""
    units = {str((s or {}).get('unit') or '').lower() for s in specs or []}
    return 'rpm' in units and 'hz' in units


# ---------------------------------------------------------------- the LCD
def _lcd_mask(img):
    b, g, r = [c.astype(np.int16) for c in cv2.split(img)]
    green = g - np.maximum(r, b)
    lit = cv2.GaussianBlur(green.astype(np.float32), (0, 0), 2)
    thr = max(10.0, float(np.percentile(lit, 99.3)) * 0.45)
    return ((lit > thr) & (g > 70)).astype(np.uint8) * 255, green


def find_lcd(img):
    """Four corners (tl, tr, br, bl) of the most likely lit LCD in the photo, or None."""
    h, w = img.shape[:2]
    k = 960.0 / max(h, w)
    sm = cv2.resize(img, None, fx=k, fy=k, interpolation=cv2.INTER_AREA)
    mask, green = _lcd_mask(sm)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((13, 13), np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    n, lab, st, _ = cv2.connectedComponentsWithStats(mask, 8)
    area_all = float(sm.shape[0] * sm.shape[1])
    best = None
    for i in range(1, n):
        x, y, ww, hh, a = [int(v) for v in st[i]]
        if a < 0.0005 * area_all or a > 0.4 * area_all:
            continue
        comp = (lab == i).astype(np.uint8)
        cnts = cv2.findContours(comp, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[-2]
        cnt = max(cnts, key=cv2.contourArea)
        (rw, rh) = cv2.minAreaRect(cnt)[1]
        if min(rw, rh) < 8:
            continue
        aspect = max(rw, rh) / min(rw, rh)
        fill = a / float(rw * rh)
        if not 1.15 <= aspect <= 3.2 or fill < 0.6:
            continue
        score = float(green[lab == i].mean()) * fill * min(1.0, a / (0.003 * area_all))
        if best is None or score > best[0]:
            best = (score, cnt)
    if best is None:
        return None
    hull = cv2.convexHull(best[1])
    quad = None
    for eps in (0.02, 0.03, 0.05, 0.08):
        approx = cv2.approxPolyDP(hull, eps * cv2.arcLength(hull, True), True)
        if len(approx) == 4:
            quad = approx.reshape(4, 2).astype(np.float32)
            break
    if quad is None:
        quad = cv2.boxPoints(cv2.minAreaRect(best[1])).astype(np.float32)
    quad /= k
    s, d = quad.sum(1), np.diff(quad, axis=1).ravel()
    return np.array([quad[np.argmin(s)], quad[np.argmin(d)], quad[np.argmax(s)], quad[np.argmax(d)]], np.float32)


def warp(img, quad, pad=0.04):
    tl, tr, br, bl = quad
    wq = 0.5 * (np.linalg.norm(tr - tl) + np.linalg.norm(br - bl))
    hq = 0.5 * (np.linalg.norm(bl - tl) + np.linalg.norm(br - tr))
    out_h = int(round(LCD_W * hq / max(wq, 1.0)))
    px, py = pad * LCD_W, pad * out_h
    dst = np.array([[px, py], [LCD_W - px, py], [LCD_W - px, out_h - py], [px, out_h - py]], np.float32)
    m = cv2.getPerspectiveTransform(quad, dst)
    return cv2.warpPerspective(img, m, (LCD_W, out_h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE), wq, m


def flatten(lcd):
    """Dark text on a lit panel: background removed, contrast stretched."""
    g = cv2.split(lcd)[1].astype(np.float32)
    bg = cv2.morphologyEx(g, cv2.MORPH_CLOSE, np.ones((31, 31), np.uint8))
    bg = cv2.GaussianBlur(bg, (0, 0), 15)
    norm = np.clip(g / np.maximum(bg, 1.0), 0, 1.2)
    norm = cv2.GaussianBlur(norm, (0, 0), 1.6)
    lo, hi = np.percentile(norm, 2), np.percentile(norm, 98)
    out = np.clip((norm - lo) / max(hi - lo, 1e-3) * 255, 0, 255).astype(np.uint8)
    return cv2.cvtColor(out, cv2.COLOR_GRAY2BGR)


# ---------------------------------------------------------------- rows
def _runs(on):
    out, start = [], None
    for i, v in enumerate(on):
        if v and start is None:
            start = i
        elif not v and start is not None:
            out.append((start, i))
            start = None
    if start is not None:
        out.append((start, len(on)))
    return out


def _char_height(ink):
    H, W = ink.shape
    n, lab, st, _ = cv2.connectedComponentsWithStats(ink, 8)
    hs = []
    for i in range(1, n):
        x, y, w, h, a = [int(v) for v in st[i]]
        if 0.06 * H <= h <= 0.3 * H and 0.15 * h <= w <= 1.2 * h and a >= 0.15 * w * h and 0.01 * W < x and x + w < 0.99 * W:
            hs.append(h)
    if len(hs) < 3:
        return None
    hs.sort()
    return float(np.median(hs[len(hs) // 2:]))


def big_rows(flat_bgr):
    """Rows of the big font: horizontal ink profile (frame lines removed), too-tall bands cut at their valleys,
    each row as character runs (specks and scratches left out, decimal points kept)."""
    gray = cv2.cvtColor(flat_bgr, cv2.COLOR_BGR2GRAY)
    _, ink = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    H, W = ink.shape
    vert = cv2.morphologyEx(ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, int(0.3 * H))))
    ink[vert > 0] = 0
    horiz = cv2.morphologyEx(ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (int(0.3 * W), 1)))
    ink[horiz > 0] = 0
    hb = _char_height(ink)
    if not hb:
        return []
    x0, x1 = int(0.03 * W), int(0.97 * W)
    prof = (ink[:, x0:x1] > 0).sum(1).astype(np.float32)
    prof = np.convolve(prof, np.ones(3) / 3.0, mode='same')
    active = prof[prof > 0]
    level = float(np.median(active)) if active.size else 0.0
    cut = []
    for a, b in _runs(prof > max(2.0, 0.25 * level)):
        h = b - a
        parts = int(round(h / (1.12 * hb)))
        if parts >= 2:
            edges = [a]
            for j in range(1, parts):
                mid = a + j * h / float(parts)
                lo, hi = int(mid - 0.3 * hb), int(mid + 0.3 * hb)
                edges.append(lo + int(np.argmin(prof[lo:hi])))
            edges.append(b)
            cut += list(zip(edges[:-1], edges[1:]))
        else:
            cut.append((a, b))
    rows = []
    for a, b in cut:
        if not 0.75 * hb <= b - a <= 1.6 * hb:
            continue
        band = ink[a:b, x0:x1]
        glyphs = []
        for g0, g1 in _runs((band > 0).sum(0) > 0):
            ys = np.where(band[:, g0:g1].any(1))[0]
            ext = (ys[-1] - ys[0] + 1) if ys.size else 0
            inkn = int((band[:, g0:g1] > 0).sum())
            low = bool(ys.size) and ys[0] >= 0.55 * (b - a)
            is_char = ext >= 0.45 * (b - a) and (g1 - g0) >= 0.14 * hb and inkn >= 0.12 * (g1 - g0) * (b - a)
            is_point = low and 0.06 * hb <= (g1 - g0) <= 0.45 * hb and inkn >= 0.25 * (g1 - g0) * max(ext, 1)
            if is_char or is_point:
                if glyphs and g0 - glyphs[-1][1] <= max(1, int(0.08 * hb)):
                    glyphs[-1] = (glyphs[-1][0], g1)
                else:
                    glyphs.append((g0, g1))
        glyphs = [(g0 + x0, g1 + x0) for g0, g1 in glyphs]
        if len(glyphs) >= 2:
            rows.append({'band': (a, b), 'g': glyphs, 'th': hb})
    return rows


def split_rows(rows):
    """(number box, unit box, glyph height) per row, split at the units column shared by the rows."""
    if not rows:
        return []
    h = rows[0]['th']
    cands = []
    for r in rows:
        g = r['g']
        r['gapw'] = {g[i + 1][0]: g[i + 1][0] - g[i][1] for i in range(len(g) - 1)}
        r['cands'] = [x for x, w in r['gapw'].items() if 0.3 * h <= w <= 1.6 * h]
        cands += r['cands']
    if not cands:
        return []

    def score(x):
        hits = [min(r['cands'], key=lambda c: abs(c - x)) for r in rows if any(abs(c - x) <= 0.35 * h for c in r['cands'])]
        widths = [r['gapw'][c] for r in rows for c in r['cands'] if c in hits]
        return (len(hits), float(np.mean(widths)) if widths else 0.0)
    best = max(cands, key=score)
    out = []
    for r in rows:
        near = [c for c in r['cands'] if abs(c - best) <= 0.35 * h]
        if not near:
            continue
        x, g, (a, b) = near[0], r['g'], r['band']
        left = [t for t in g if t[1] <= x]
        right = [t for t in g if t[0] >= x]
        k = len(left) - 1
        while k > 0 and left[k][0] - left[k - 1][1] <= 1.25 * h:
            k -= 1
        left = left[k:]
        m = 0
        while m < len(right) - 1 and right[m + 1][0] - right[m][1] <= 0.55 * h:
            m += 1
        right = right[:m + 1]
        if left and right:
            out.append(((left[0][0], a, left[-1][1], b), (right[0][0], a, right[-1][1], b), h))
    return out


def _quad(box, px, py):
    x0, y0, x1, y1 = box
    return np.array([[x0 - px, y0 - py], [x1 + px, y0 - py], [x1 + px, y1 + py], [x0 - px, y1 + py]], np.float32)


# ---------------------------------------------------------------- reading
def read_screen(image_bgr, ocr, threads=2):
    """Rows of the screen as {'text', 'votes', 'unit'}; None when no lit LCD or no rows."""
    quad = find_lcd(image_bgr)
    if quad is None:
        return None
    lcd, width, matrix = warp(image_bgr, quad)
    flat = flatten(lcd)
    parts = split_rows(big_rows(flat))[:4]
    if not parts:
        return {'rows': [], 'width': width, 'quad': quad}
    g = cv2.split(lcd)[1]
    views = [lcd, cv2.cvtColor(cv2.createCLAHE(3.0, (8, 8)).apply(g), cv2.COLOR_GRAY2BGR), flat]
    eng = ocr.engine(threads)
    votes = [collections.Counter() for _ in parts]
    probs = [collections.defaultdict(list) for _ in parts]
    for view in views:
        boxes = []
        for vb, _, h in parts:
            boxes += [_quad(vb, 0.25 * h, 0.18 * h), _quad(vb, 0.45 * h, 0.3 * h)]
        got = ocr.numeric_reread(eng, view, boxes)
        for i, r in enumerate(got):
            if r and NUMBER.fullmatch(r[0]):
                votes[i // 2][r[0]] += 1
                probs[i // 2][r[0]].append(float(r[1]))
    rows = []
    for i, (vb, ub, h) in enumerate(parts):
        words = collections.Counter()
        x0, y0, x1, y1 = [int(round(v)) for v in (ub[0] - 0.4 * h, ub[1] - 0.3 * h, ub[2] + 0.4 * h, ub[3] + 0.3 * h)]
        for view in views[:2]:
            crop = view[max(0, y0):y1, max(0, x0):x1]
            if crop.size == 0:
                continue
            try:
                res, _ = eng(crop, use_det=False, use_cls=False)
            except Exception:
                continue
            for item in res or []:
                t = str(item[0] if isinstance(item, (list, tuple)) else item).replace(' ', '')
                for pat, unit in UNITS:
                    if re.match(pat, t, re.I):
                        words[unit] += 1
                        break
        text, n = votes[i].most_common(1)[0] if votes[i] else (None, 0)
        prob = min(probs[i][text]) if text else 0.0
        rows.append({'text': text, 'votes': n, 'of': 6, 'prob': round(prob, 3),
                     'unit': words.most_common(1)[0][0] if words else None, 'box': vb})
    return {'rows': rows, 'width': width, 'quad': quad}


def _motor_ok(rpm, hz):
    if rpm == 0 and hz == 0:
        return True
    if rpm <= 0 or hz <= 0:
        return False
    return any(SLIP_MIN * p <= rpm / hz <= 1.003 * p for p in POLES)


def _inside(value, spec):
    lo, hi = spec.get('lo'), spec.get('hi')
    return (lo is None or value >= lo) and (hi is None or value <= hi)


def _decimals_ok(text, spec):
    places = spec.get('decimals')
    if places is None:
        return True
    frac = text.split('.')[1] if '.' in text else ''
    return len(frac) == int(places) or float(text) == 0


def decide(screen, specs):
    """Fields with their own status (ok / needs_review), named and ordered as listed; reasons for review."""
    by_unit = {str(s.get('unit') or '').lower(): s for s in specs}
    rows = [r for r in screen.get('rows') or [] if r.get('text')]
    # units not read: the listed order (speed, frequency, current) when the read ones agree with it
    order = [str(s.get('unit') or '') for s in specs]
    if rows and len(rows) == len(order) and all(r['unit'] in (None, order[i]) for i, r in enumerate(rows)):
        for i, r in enumerate(rows):
            if r['unit'] is None:
                r['unit'], r['unit_from'] = order[i], 'listed order'
    found = {}
    for r in rows:
        unit = r.get('unit')
        if unit and unit.lower() in by_unit and unit not in found:
            found[unit] = r
    rpm, hz, amp = found.get('rpm'), found.get('Hz'), found.get('A')
    reasons, notes = [], []
    motor = None
    if rpm and hz:
        v_rpm, v_hz = float(rpm['text']), float(hz['text'])
        motor = _motor_ok(v_rpm, v_hz)
        spec_hz = by_unit.get('hz') or {}
        if not motor and '.' not in hz['text'] and spec_hz.get('decimals') and len(hz['text']) >= 2:
            restored = int(hz['text']) / (10.0 ** int(spec_hz['decimals']))
            if _motor_ok(v_rpm, restored):
                notes.append('Frequency: digits %s with %d decimal as listed = %g (speed and frequency then agree)'
                             % (hz['text'], int(spec_hz['decimals']), restored))
                hz['text'] = ('%.' + str(int(spec_hz['decimals'])) + 'f') % restored
                motor = True
        if not motor:
            reasons.append('Speed and frequency do not agree with a motor (%s rpm at %s Hz): not confirmed'
                           % (rpm['text'], hz['text']))
    elif rpm or hz:
        reasons.append('Speed and frequency were not both read: values not confirmed')
    fields = []
    for spec in specs:
        r = found.get(spec.get('unit'))
        if r is None:
            reasons.append('Listed but not read on the screen: %s' % spec.get('name'))
            continue
        value = float(r['text'])
        unit = spec.get('unit')
        ok = False
        if unit in ('rpm', 'Hz'):
            ok = bool(motor) and r['votes'] >= 4 and _inside(value, spec) and _decimals_ok(r['text'], spec)
        elif unit == 'A':
            stopped = rpm is not None and hz is not None and float(rpm['text']) == 0 and float(hz['text']) == 0
            ok = (bool(motor) and r['votes'] >= 5 and (r.get('prob') or 0) >= 0.7 and _inside(value, spec)
                  and _decimals_ok(r['text'], spec) and (value == 0 or not stopped))
        if not ok and motor:
            reasons.append('%s not confirmed (%s %s, read %d of 6 times)' % (spec.get('name'), r['text'], unit, r['votes']))
        places = spec.get('decimals')
        text = ('%.' + str(int(places)) + 'f') % value if places is not None and _decimals_ok(r['text'], spec) else r['text']
        fields.append({'label': spec.get('name'), 'value': float(text), 'text': text, 'unit': unit,
                       'status': 'ok' if ok else 'needs_review', 'votes': r['votes'], 'prob': r.get('prob'),
                       'unit_from': r.get('unit_from', 'screen'), 'box': r.get('box')})
    return fields, reasons + notes, motor


def read(image_bgr, specs, ocr, threads=2):
    """A display result for the generic pipeline (instrument 'display', fields with their own status), or None."""
    started = time.time()
    try:
        screen = read_screen(image_bgr, ocr, threads)
    except Exception as exc:          # never let this reader break a reading: the generic one stays
        return {'error': '%s: %s' % (type(exc).__name__, exc)}
    if screen is None or not screen.get('rows'):
        return None
    fields, reasons, motor = decide(screen, specs)
    if not fields:
        return None
    status = 'ok' if all(f['status'] == 'ok' for f in fields) and len(fields) == len(specs) else 'needs_review'
    seconds = time.time() - started
    result = {'instrument': 'display', 'status': status, 'value': fields[0]['value'], 'unit': fields[0]['unit'],
              'fields': [], 'readings': [], 'confidence': 0.9 if status == 'ok' else 0.5,
              'reasons': reasons, 'timings': {'keypad_seconds': round(seconds, 2), 'total_seconds': round(seconds, 2)},
              'geometry': None, 'version': 'keypad-1', 'keypad': {'motor_check': motor, 'lcd_width_px': round(float(screen['width']), 1),
                                                                    'rows': [{k: r.get(k) for k in ('text', 'votes', 'unit')} for r in screen['rows']]}}
    quad = screen['quad']
    xs, ys = quad[:, 0], quad[:, 1]
    result['geometry'] = {'display': {'x0': int(xs.min()), 'y0': int(ys.min()), 'x1': int(xs.max()), 'y1': int(ys.max())}}
    for f in fields:
        result['fields'].append({'label': f['label'], 'value': f['value'], 'text': f['text'], 'unit': f['unit'],
                                 'unit_from': f['unit_from'], 'status': f['status'], 'box': None,
                                 'confidence': 0.9 if f['status'] == 'ok' else 0.5, 'agreement': f['votes'],
                                 'prob': f.get('prob')})
        result['readings'].append({'value': f['value'], 'unit': f['unit'], 'label': f['label'], 'method': 'keypad_rows',
                                   'source': 'display', 'text': f['text']})
    return result
