"""Prototype of a keypad-LCD path for the display reader. Scores itself against display_truth.json.
    benchenv/bin/python lcd_proto.py <run folder with rows> [--sheet]"""
import glob
import json
import math
import re
import sys

import cv2
import numpy as np

sys.path.insert(0, '/home/claude/kit2/app')
from gauge_reader import ocr as ocr_mod          # noqa: E402
from gauge_reader import display as disp_mod     # noqa: E402

LCD_W = 960


def lcd_mask(img):
    b, g, r = [c.astype(np.int16) for c in cv2.split(img)]
    green = g - np.maximum(r, b)
    lit = cv2.GaussianBlur(green.astype(np.float32), (0, 0), 2)
    thr = max(10.0, float(np.percentile(lit, 99.3)) * 0.45)
    mask = ((lit > thr) & (g > 70)).astype(np.uint8) * 255
    return mask, green


def find_lcd(img):
    """Four corners (tl, tr, br, bl) of the most likely lit LCD, or None."""
    h, w = img.shape[:2]
    k = 960.0 / max(h, w)
    sm = cv2.resize(img, None, fx=k, fy=k, interpolation=cv2.INTER_AREA)
    mask, green = lcd_mask(sm)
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
        cnts, _ = cv2.findContours(comp, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        cnt = max(cnts, key=cv2.contourArea)
        rect = cv2.minAreaRect(cnt)
        (rw, rh) = rect[1]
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
    cnt = best[1]
    hull = cv2.convexHull(cnt)
    quad = None
    for eps in (0.02, 0.03, 0.05, 0.08):
        approx = cv2.approxPolyDP(hull, eps * cv2.arcLength(hull, True), True)
        if len(approx) == 4:
            quad = approx.reshape(4, 2).astype(np.float32)
            break
    if quad is None:
        quad = cv2.boxPoints(cv2.minAreaRect(cnt)).astype(np.float32)
    quad /= k
    s, d = quad.sum(1), np.diff(quad, axis=1).ravel()
    tl, br, tr, bl = quad[np.argmin(s)], quad[np.argmax(s)], quad[np.argmin(d)], quad[np.argmax(d)]
    return np.array([tl, tr, br, bl], np.float32)


def warp(img, quad, pad=0.04):
    tl, tr, br, bl = quad
    wq = 0.5 * (np.linalg.norm(tr - tl) + np.linalg.norm(br - bl))
    hq = 0.5 * (np.linalg.norm(bl - tl) + np.linalg.norm(br - tr))
    out_w = LCD_W
    out_h = int(round(LCD_W * hq / max(wq, 1.0)))
    px, py = pad * out_w, pad * out_h
    dst = np.array([[px, py], [out_w - px, py], [out_w - px, out_h - py], [px, out_h - py]], np.float32)
    m = cv2.getPerspectiveTransform(quad, dst)
    return cv2.warpPerspective(img, m, (out_w, out_h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE), wq


def flatten(lcd):
    """Dark text on a lit panel: background removed, contrast stretched, dot matrix joined."""
    g = cv2.split(lcd)[1].astype(np.float32)
    bg = cv2.morphologyEx(g, cv2.MORPH_CLOSE, np.ones((31, 31), np.uint8))
    bg = cv2.GaussianBlur(bg, (0, 0), 15)
    norm = np.clip(g / np.maximum(bg, 1.0), 0, 1.2)
    norm = cv2.GaussianBlur(norm, (0, 0), 1.6)
    lo, hi = np.percentile(norm, 2), np.percentile(norm, 98)
    out = np.clip((norm - lo) / max(hi - lo, 1e-3) * 255, 0, 255).astype(np.uint8)
    return cv2.cvtColor(out, cv2.COLOR_GRAY2BGR)


LINE_UNITS = [(r'^(?:rpm|r/min|rpn|rprn|fpm|ipm)$', 'rpm'), (r'^(?:hz|h2|hx|nz)$', 'Hz'), (r'^(?:a|amps?)$', 'A'),
              (r'^(?:ma)$', 'mA'), (r'^%', '%'), (r'^(?:v|vdc|volts?|vlts)$', 'V')]


def parse_lines(lines):
    """Rows of a keypad screen as (value, unit, row text)."""
    out = []
    for ln in lines:
        t = ln['text'].replace(',', '.').strip()
        m = re.search(r'(?<![\d.])(-?\d{1,5}(?:\.\d{1,3})?)\s*([A-Za-z%/]+)?', t)
        if not m:
            continue
        num, word = m.group(1), (m.group(2) or '')
        unit = None
        for pat, u in LINE_UNITS:
            if re.match(pat, word, re.I):
                unit = u
                break
        out.append({'value': float(num), 'digits': num, 'unit': unit, 'text': t, 'score': ln['score'],
                    'cy': sum(p[1] for p in ln['box']) / 4.0, 'h': abs(ln['box'][3][1] - ln['box'][0][1])})
    return out


def read_keypad(img):
    quad = find_lcd(img)
    if quad is None:
        return None, []
    lcd, width_px = warp(img, quad)
    passes = []
    for view in (lcd, flatten(lcd)):
        rows = parse_lines(ocr_mod.read_lines(view, threads=2))
        top = max([r['h'] for r in rows] or [0])
        rows = [r for r in rows if r['h'] >= 0.6 * top and r['unit']]     # the big value lines carry a unit
        passes.append(rows)
    return {'quad': quad.tolist(), 'lcd_width_px': width_px, 'lcd': lcd}, passes


if __name__ == '__main__':
    truth = json.load(open('/home/claude/m2/display_truth.json'))
    rows = {}
    for f in glob.glob(sys.argv[1] + '/rows/*.json'):
        r = json.load(open(f))
        rows[r['_item']['robot'] + '|' + r['_item']['mission'] + '|' + r['_item']['inspection']] = r
    stats = {'agree_right': 0, 'agree_wrong': 0, 'disagree': 0, 'no_lcd': 0}
    out = {}
    for key, want in truth['labels'].items():
        img = cv2.imread(rows[key]['_photo'])
        info, passes = read_keypad(img)
        if info is None:
            stats['no_lcd'] += 1
            out[key] = 'NO LCD'
            continue
        a = [(r['value'], r['unit']) for r in passes[0]]
        b = [(r['value'], r['unit']) for r in passes[1]]
        wanted = sorted((float(v), u) for v, u in want if u)
        pick = a if a == b else None
        if pick is None:
            stats['disagree'] += 1
        elif sorted(pick, key=lambda x: (x[0], x[1] or '')) == sorted(wanted, key=lambda x: (x[0], x[1] or '')):
            stats['agree_right'] += 1
        else:
            stats['agree_wrong'] += 1
        out[key] = {'raw': a, 'flat': b, 'want': want}
    print(stats)
    for k, v in sorted(out.items()):
        if v == 'NO LCD' or sorted(v['raw']) != sorted(v['flat']) or sorted(v['raw']) != sorted((float(x), u) for x, u in v['want'] if u):
            print(' ', k.split('|')[2], v if v == 'NO LCD' else 'raw=%s flat=%s want=%s' % (v['raw'], v['flat'], v['want']))


def row_bands(flat_gray):
    """Text rows of a flattened LCD: (y0, y1) of runs of rows holding dark ink, tallest first irrelevant."""
    g = flat_gray if flat_gray.ndim == 2 else cv2.cvtColor(flat_gray, cv2.COLOR_BGR2GRAY)
    h, w = g.shape
    ink = (g < min(110, np.percentile(g, 30))).astype(np.uint8)
    ink[:, :int(0.03 * w)] = 0
    ink[:, int(0.97 * w):] = 0
    prof = ink.sum(1).astype(np.float32)
    prof = cv2.GaussianBlur(prof.reshape(-1, 1), (1, 0), sigmaX=0, sigmaY=2).ravel()
    on = prof > max(0.04 * w, 0.25 * np.percentile(prof, 95))
    bands, start = [], None
    for y, v in enumerate(on):
        if v and start is None:
            start = y
        elif not v and start is not None:
            bands.append((start, y)); start = None
    if start is not None:
        bands.append((start, h))
    return [(a, b) for a, b in bands if b - a >= 0.04 * h]


def read_rows(lcd, target_h=40):
    """OCR each text row of the LCD on its own. Returns two passes (raw, flattened), each a list of rows."""
    flat = flatten(lcd)
    bands = row_bands(cv2.cvtColor(flat, cv2.COLOR_BGR2GRAY))
    passes = []
    for view in (lcd, flat):
        rows = []
        for a, b in bands:
            m = int(0.25 * (b - a))
            strip = view[max(0, a - m):min(view.shape[0], b + m)]
            k = target_h / float(b - a)
            strip = cv2.resize(strip, None, fx=k, fy=k, interpolation=cv2.INTER_AREA if k < 1 else cv2.INTER_CUBIC)
            strip = cv2.copyMakeBorder(strip, 12, 12, 12, 12, cv2.BORDER_REPLICATE)
            text = ' '.join(l['text'] for l in sorted(ocr_mod.read_lines(strip, threads=2), key=lambda l: l['box'][0][0]))
            rows.append({'band': (a, b), 'text': text})
        passes.append(rows)
    return bands, passes


def row_bands(flat_gray):   # noqa: F811  (second version: borders and glare stripes ignored)
    g = flat_gray if flat_gray.ndim == 2 else cv2.cvtColor(flat_gray, cv2.COLOR_BGR2GRAY)
    h, w = g.shape
    thr, ink = cv2.threshold(g, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    n, lab, st, _ = cv2.connectedComponentsWithStats(ink, 8)
    keep = np.zeros(n, bool)
    for i in range(1, n):
        x, y, ww, hh, a = st[i]
        if hh > 0.45 * h or ww > 0.5 * w or x <= 0.02 * w or x + ww >= 0.98 * w or a < 12:
            continue
        keep[i] = True
    clean = keep[lab].astype(np.uint8)
    prof = clean.sum(1).astype(np.float32)
    prof = np.convolve(prof, np.ones(5) / 5.0, mode='same')
    on = prof > max(0.01 * w, 0.18 * prof.max())
    bands, start = [], None
    for y, v in enumerate(on):
        if v and start is None:
            start = y
        elif not v and start is not None:
            bands.append((start, y)); start = None
    if start is not None:
        bands.append((start, h))
    return [(a, b) for a, b in bands if b - a >= 0.05 * h]


ROW = re.compile(r'(?<![\d.])(-?\d{1,5})(?:([.,])(\d{1,3})|\s(\d))?\s*([A-Za-z%][A-Za-z%/]*)?')


def parse_row(text):
    """(value, unit, digits) of one keypad row, e.g. '2930 rpm', '66 5 A' (dot lost), '70.0 % SP'."""
    t = text.replace('O', '0') if re.search(r'\d', text) else text
    for m in ROW.finditer(t):
        whole, sep, frac, lost, word = m.groups()
        unit = None
        for pat, u in LINE_UNITS:
            if word and re.match(pat, word, re.I):
                unit = u
                break
        if unit is None:
            continue
        frac = frac if frac is not None else lost
        digits = whole + ('.' + frac if frac else '')
        return float(digits), unit, digits
    return None


def solid(lcd, pitch_frac=0.0085):
    """Dot-matrix glyphs turned into solid black strokes on white (dots joined at the dot spacing)."""
    flat = cv2.cvtColor(flatten(lcd), cv2.COLOR_BGR2GRAY)
    h, w = flat.shape
    block = int(0.12 * h) | 1
    ink = cv2.adaptiveThreshold(flat, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, block, 12)
    k = max(3, int(round(pitch_frac * w)))
    ink = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
    ink = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))
    out = 255 - ink
    return cv2.cvtColor(cv2.GaussianBlur(out, (0, 0), 1.0), cv2.COLOR_GRAY2BGR)
