"""Numeric displays (LCD keypads, HMI panels, LED read-outs) from one photograph.

Whole-frame text recognition finds where numbers are; the numbered region is
then enlarged and read again in two renderings. A field is a number with the
unit and label printed next to it. A reading is accepted only when independent
passes agree on every digit; otherwise the fields are candidates for review.
No language model, GPU or network is used.
"""
import math
import re
import time

VERSION = '1.0.0'
FRAME_SIDE = 1280           # long side of the whole-frame pass
ZOOM_SIDE = 1100            # longest side of an enlarged region
ZOOM_TEXT_HEIGHT = 44.0     # target height of value digits in the enlarged pass
OK_SCORE = 0.75
_LABEL_UNITS = ((r'current|amps', 'A'), (r'freq', 'Hz'), (r'speed', 'rpm'), (r'volt', 'V'))
_ONE_NUMBER = re.compile(r'^([^\d]*?)([-+\u2212]?\d+(?:[.,]\d+)?)([^\d]*)$')

_UNITS = [
    (r'^(?:a|amps?|amp|arms)$', 'A'), (r'^(?:ma)$', 'mA'), (r'^(?:hz)$', 'Hz'), (r'^(?:rpm|r/min)$', 'rpm'),
    (r'^(?:v|volts?|vlts)$', 'V'), (r'^(?:vdc|busvdc|dcv)$', 'VDC'), (r'^(?:vac|acv)$', 'VAC'), (r'^(?:mv)$', 'mV'),
    (r'^(?:w|watts?)$', 'W'), (r'^(?:kw)$', 'kW'), (r'^(?:kwh)$', 'kWh'), (r'^(?:%|percent)$', '%'),
    (r'^(?:°c|℃|degc|ºc|oc|c)$', '°C'), (r'^(?:°f|℉|degf|ºf|of|f)$', '°F'),
    (r'^(?:l/min|lpm|l/m|lmin)$', 'L/min'), (r'^(?:l/h|lph)$', 'L/h'), (r'^(?:lfpm|fpm)$', 'LFPM'),
    (r'^(?:gpm|gal/min|usgal/min|usgpm)$', 'US gal/min'), (r'^(?:cfm|scfm)$', 'CFM'),
    (r'^(?:mpa)$', 'MPa'), (r'^(?:kpa)$', 'kPa'), (r'^(?:pa)$', 'Pa'), (r'^(?:psi|psig)$', 'psi'), (r'^(?:bar)$', 'bar'),
    (r'^(?:inh2o|inwc|"wc|inh20)$', 'inH2O'), (r'^(?:torr)$', 'Torr'), (r'^(?:mtorr)$', 'mTorr'),
    (r'^(?:[uµμ]s/cm)$', 'µS/cm'), (r'^(?:ms/cm)$', 'mS/cm'),
    (r'^(?:m[ωΩo0]\W{0,2}cm|mohm\W?cm)$', 'MΩ·cm'), (r'^(?:k[ωΩo0]\W{0,2}cm|kohm\W?cm)$', 'kΩ·cm'),
    (r'^(?:m[ωΩ]|mohm)$', 'MΩ'), (r'^(?:ppb)$', 'ppb'), (r'^(?:ppm)$', 'ppm'), (r'^(?:ph)$', 'pH'),
    (r'^(?:mm)$', 'mm'), (r'^(?:kg)$', 'kg'),
]
_UNIT_RE = [(re.compile(p, re.I), u) for p, u in _UNITS]
_AMBIGUOUS_ALONE = {'°C', '°F', 'A', 'V', 'W', 'Pa'}      # one letter: only a unit beside a number
_NUMBER = re.compile(r'^[=:~<>]?\s*([-+−]?\d{1,7}(?:[.,]\d{1,4})?)\s*(.*)$')
_CONFUSION = {'O': '0', 'o': '0', 'D': '0', 'Q': '0', 'l': '1', 'I': '1', '|': '1', 'i': '1', 'S': '5', 's': '5',
              'B': '8', 'Z': '2', 'z': '2', 'G': '6', 'g': '9', 'q': '9', 'b': '6', 'T': '7'}


def unit_of(text, attached=False):
    """Canonical unit of a token, or None. One-letter units count only when ``attached`` to a number."""
    t = text.strip().strip('.,;:()[]').replace(' ', '')
    if not t or len(t) > 10:
        return None
    for rx, unit in _UNIT_RE:
        if rx.match(t):
            if unit in _AMBIGUOUS_ALONE and not attached and len(t) <= 1:
                return None
            return unit
    return None


def parse_number(text):
    """(value, digit string, unit or None) for a token that is a number, else None."""
    t = text.strip().replace(' ', '')
    if not t or len(t) > 16:
        return None
    m = _NUMBER.match(t)
    if not m:
        # a token of digit look-alikes ("O.OO", "1O.5") is a number written with confusable glyphs
        if len(t) <= 8 and sum(c.isdigit() for c in t) >= max(1, len(t) // 2) and all(
                c.isdigit() or c in _CONFUSION or c in '.,-' for c in t):
            fixed = ''.join(_CONFUSION.get(c, c) for c in t)
            m = _NUMBER.match(fixed)
            if not m or m.group(2):
                return None
        else:
            return None
    digits, rest = m.group(1).replace(',', '.').replace('−', '-'), m.group(2)
    unit = None
    if rest:
        unit = unit_of(rest, attached=True)
        if unit is None:
            return None                      # clock times, tag names, dates, part numbers
    try:
        value = float(digits)
    except ValueError:
        return None
    return value, digits, unit


def _span_box(line, a, b):
    """Quad of characters a..b-1 of a line (from character boxes, else by proportion)."""
    cb = line.get('char_boxes') or []
    if len(cb) == len(line['text']) and b > a:
        first, last = cb[a], cb[b - 1]
        return [list(first[0]), list(last[1]), list(last[2]), list(first[3])]
    box = line['box']
    n = max(1, len(line['text']))
    f0, f1 = a / float(n), b / float(n)
    lerp = lambda p, q, f: [p[0] + (q[0] - p[0]) * f, p[1] + (q[1] - p[1]) * f]
    return [lerp(box[0], box[1], f0), lerp(box[0], box[1], f1), lerp(box[3], box[2], f1), lerp(box[3], box[2], f0)]


def tokens_from_lines(lines):
    """Word tokens of recognised lines. A number is never split at its decimal point, and a
    number glued to a label or unit ("PV10.0C", "=0.010PPB") becomes its own token."""
    tokens = []
    for line in lines:
        text = line['text']
        scores = line.get('char_scores') or []
        for m in re.finditer(r'\S+', text):
            word, a = m.group(), m.start()
            pieces = [(0, len(word))]
            if parse_number(word) is None:
                one = _ONE_NUMBER.match(word)
                if one and one.group(1) and not any(c.isdigit() for c in one.group(1)):
                    number, rest = one.group(2), one.group(3)
                    unit_ok = bool(rest) and unit_of(rest, attached=True) is not None
                    if (not rest or unit_ok) and ('.' in number or ',' in number or unit_ok) \
                            and any(c.isalpha() or c in '=:' for c in one.group(1)):
                        cut = len(one.group(1))
                        pieces = [(0, cut), (cut, len(word))]
            for s0, s1 in pieces:
                piece = word[s0:s1].strip('=:')
                if not piece:
                    continue
                sc = scores[a + s0:a + s1] if len(scores) == len(text) else []
                tokens.append({'text': piece, 'score': float(min(sc)) if sc else float(line['score']),
                               'box': _span_box(line, a + s0, a + s1), 'line_score': float(line['score'])})
    return tokens


def _geometry(token):
    b = token['box']
    cx = sum(p[0] for p in b) / 4.0
    cy = sum(p[1] for p in b) / 4.0
    h = 0.5 * (math.hypot(b[3][0] - b[0][0], b[3][1] - b[0][1]) + math.hypot(b[2][0] - b[1][0], b[2][1] - b[1][1]))
    w = 0.5 * (math.hypot(b[1][0] - b[0][0], b[1][1] - b[0][1]) + math.hypot(b[2][0] - b[3][0], b[2][1] - b[3][1]))
    xs = [p[0] for p in b]
    ys = [p[1] for p in b]
    return dict(token, cx=cx, cy=cy, h=max(h, 1.0), w=max(w, 1.0), x0=min(xs), x1=max(xs), y0=min(ys), y1=max(ys))


def find_fields(tokens):
    """Fields (number + unit + label) from the word tokens of one rendering."""
    toks = [_geometry(t) for t in tokens if t.get('text', '').strip()]
    parsed = {i: parse_number(t['text']) for i, t in enumerate(toks)}
    numbers = [(i, p) for i, p in parsed.items() if p is not None]
    used_as_unit = set()
    fields = []
    for i, (value, digits, unit) in numbers:
        n = toks[i]
        unit_from = 'attached' if unit else None
        best = None
        if unit is None:
            for j, t in enumerate(toks):
                if j == i or parsed[j] is not None:
                    continue
                u = unit_of(t['text'], attached=True)
                if u is None:
                    continue
                overlap = min(n['y1'], t['y1']) - max(n['y0'], t['y0'])
                gap_right = t['x0'] - n['x1']
                gap_left = n['x0'] - t['x1']
                if overlap > 0.35 * min(n['h'], t['h']) and -0.3 * n['h'] <= gap_right <= 2.2 * n['h']:
                    rank = (0, gap_right)                          # "45.00 Hz"
                elif n['y0'] + 0.05 * n['h'] <= t['cy'] <= n['y1'] + 0.15 * n['h'] and 0 <= gap_left <= 14 * n['h'] \
                        and t['h'] <= 0.8 * n['h']:
                    rank = (1, abs(t['cy'] - n['cy']) + 0.05 * gap_left)   # unit printed small at the left of the row
                elif abs(t['cx'] - n['cx']) <= 0.8 * n['w'] and 0 <= t['y0'] - n['y1'] <= 0.9 * n['h'] \
                        and t['h'] <= 0.8 * n['h']:
                    rank = (2, t['y0'] - n['y1'])                  # unit under the number
                else:
                    continue
                if best is None or rank < best[0]:
                    best = (rank, j, u)
            if best is not None:
                unit, unit_from = best[2], ('right', 'row_left', 'below')[best[0][0]]
                used_as_unit.add(best[1])
        fields.append({'value': value, 'digits': digits, 'unit': unit, 'unit_from': unit_from,
                       'score': float(n['score']), 'box': n['box'], 'h': n['h'], 'w': n['w'], 'cx': n['cx'], 'cy': n['cy'],
                       'x0': n['x0'], 'x1': n['x1'], 'y0': n['y0'], 'y1': n['y1'], '_token': i})
    for f in fields:
        # label: other words at the left of the number within its row band, else directly above it
        free = [t for j, t in enumerate(toks) if parsed[j] is None and j not in used_as_unit
                and any(c.isalpha() for c in t['text'])]
        left = [t for t in free if f['y0'] - 0.1 * f['h'] <= t['cy'] <= f['y1'] + 0.1 * f['h']
                and t['x1'] <= f['x0'] + 0.2 * f['h'] and f['x0'] - t['x1'] <= 16 * f['h']]
        if not left:
            left = [t for t in free if 0 <= f['y0'] - t['y1'] <= 1.0 * f['h'] and t['x0'] <= f['x1']
                    and t['x1'] >= f['x0'] - 6 * f['h']]
        left.sort(key=lambda t: (round(t['cy'] / max(f['h'] * 0.5, 1.0)), t['x0']))
        label = ' '.join(t['text'].strip() for t in left)
        label = re.sub(r'\s+', ' ', re.sub(r'[^A-Za-z0-9 %/._()#+-]', ' ', label)).strip()[:60]
        f['label'] = label or None
        if f['label']:
            for pattern, unit in _LABEL_UNITS:
                if re.search(pattern, f['label'], re.I):
                    # the printed name of the quantity outranks a unit borrowed from a neighbouring row
                    if f['unit'] is None or (f['unit_from'] in ('row_left', 'below') and f['unit'] != unit
                                             and not (unit == 'V' and f['unit'] in ('VDC', 'VAC'))):
                        f['unit'], f['unit_from'] = unit, 'label'
                    break
        f.pop('_token', None)
    orphans = sum(1 for j, t in enumerate(toks) if parsed[j] is None and j not in used_as_unit
                  and unit_of(t['text'], attached=False) is not None)
    for f in fields:
        f['orphan_units'] = orphans
    return fields


def _strong(f):
    return f['unit'] is not None or '.' in f['digits'] or len(f['digits'].lstrip('-+')) >= 2


def _select(fields):
    """Keep the values a display shows prominently; drop keypad digits and small print."""
    if not fields:
        return []
    pool = [f for f in fields if _strong(f)] or list(fields)
    top = max(f['h'] for f in pool)
    kept = [f for f in pool if f['h'] >= 0.6 * top]
    kept.sort(key=lambda f: (round(f['cy'] / max(top * 0.6, 1.0)), f['cx']))
    return kept


def _enhance(crop, zoom=1.0):
    """Second rendering of a display crop: strongest colour channel, local contrast, dots joined."""
    import cv2
    import numpy as np
    b, g, r = cv2.split(crop)
    spans = [float(np.percentile(c, 95) - np.percentile(c, 5)) for c in (b, g, r)]
    gray = (b, g, r)[int(np.argmax(spans))]
    gray = cv2.GaussianBlur(gray, (0, 0), max(0.8, 0.35 * zoom))
    gray = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(4, 4)).apply(gray)
    return cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)


def _roi(kept, shape):
    """Bounding region of the prominent numbers with room for labels and units."""
    h, w = shape[:2]
    if not kept:
        return None
    top = max(f['h'] for f in kept)
    x0 = min(f['x0'] for f in kept) - 9.0 * top
    x1 = max(f['x1'] for f in kept) + 5.0 * top
    y0 = min(f['y0'] for f in kept) - 2.0 * top
    y1 = max(f['y1'] for f in kept) + 2.0 * top
    x0, y0, x1, y1 = max(0, int(x0)), max(0, int(y0)), min(w, int(x1)), min(h, int(y1))
    if x1 - x0 < 16 or y1 - y0 < 12:
        return None
    return [x0, y0, x1, y1, top]


def _lit_regions(image, limit=2):
    """Lit, coloured rectangles (LCD backlight, LED window), largest first."""
    import cv2
    import numpy as np
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    s, v = hsv[..., 1], hsv[..., 2]
    mask = ((s > 90) & (v > max(120.0, float(np.percentile(v, 80))))).astype(np.uint8) * 255
    k = max(3, int(0.006 * max(image.shape[:2])) | 1)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((k * 3, k * 3), np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((k, k), np.uint8))
    count, _, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
    area = float(image.shape[0] * image.shape[1])
    found = []
    for i in range(1, count):
        x, y, w, h, a = [int(q) for q in stats[i]]
        if not 0.0015 * area <= a <= 0.45 * area or a < 0.5 * w * h or not 0.4 <= w / float(h) <= 5.0:
            continue
        m = int(0.08 * max(w, h))
        found.append((a, [max(0, x - m), max(0, y - m), min(image.shape[1], x + w + m), min(image.shape[0], y + h + m), None]))
    found.sort(key=lambda q: -q[0])
    return [r for _, r in found[:limit]]


def _overlap(a, b):
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    return ix * iy / float(max(1, min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1]))))


def _same_place(a, b):
    return abs(a['cx'] - b['cx']) <= 0.5 * max(a['w'], b['w']) and abs(a['cy'] - b['cy']) <= 0.5 * max(a['h'], b['h'])


def _merge(sources):
    """Union of the fields of several renderings; digits by majority, agreement counted."""
    groups = []
    for index, fields in enumerate(sources):
        for f in fields:
            for g in groups:
                if _same_place(g[0][1], f) and all(i != index for i, _ in g):
                    g.append((index, f))
                    break
            else:
                groups.append([(index, f)])
    merged = []
    for g in groups:
        votes = {}
        for _, f in g:
            votes.setdefault(f['digits'], []).append(f)
        digits, backers = max(votes.items(), key=lambda kv: (len(kv[1]), max(x['score'] for x in kv[1])))
        best = max(backers, key=lambda x: x['score'])
        field = dict(best)
        for _, f in g:
            if field['unit'] is None and f['unit'] is not None and f['digits'] == digits:
                field['unit'], field['unit_from'] = f['unit'], f['unit_from']
            if not field.get('label') and f.get('label'):
                field['label'] = f['label']
        field['agreement'] = [len(backers) - 1, len(g) - 1]
        field['orphan_units'] = min(f.get('orphan_units', 0) for _, f in g)
        seen = len(g)
        factor = 1.0 if len(backers) >= 2 else (0.6 if seen == 1 else 0.4)
        field['confidence'] = float(min(1.0, field['score']) * factor)
        merged.append(field)
    return _select(merged)


def read_display(image, ocr_fn=None, threads=2, template=None):
    """Read the numeric fields of a display. Returns the reader's standard result fields."""
    import cv2
    from . import ocr as ocr_mod
    started = time.time()
    timings = {'ocr_seconds': 0.0, 'passes': 0}
    result = {'version': VERSION, 'instrument': 'display', 'status': 'unreadable', 'value': None, 'unit': None,
              'readings': [], 'fields': [], 'confidence': 0.0, 'reasons': [], 'timings': timings, 'geometry': None}
    if ocr_fn is None:
        ocr_fn = lambda view: ocr_mod.read_lines(view, threads=threads)

    def run(view, scale, dx=0.0, dy=0.0):
        t = time.time()
        lines = ocr_fn(view)
        timings['ocr_seconds'] += time.time() - t
        timings['passes'] += 1
        tokens = tokens_from_lines(lines)
        for token in tokens:
            token['box'] = [[p[0] / scale + dx, p[1] / scale + dy] for p in token['box']]
        return find_fields(tokens)

    h, w = image.shape[:2]
    k = min(2.0, FRAME_SIDE / float(max(h, w)))
    frame = cv2.resize(image, None, fx=k, fy=k, interpolation=cv2.INTER_CUBIC if k > 1 else cv2.INTER_AREA)
    whole = run(frame, k)
    regions = []
    first = _roi(_select(whole), image.shape)
    if first is not None:
        regions.append(first)
    for lit in _lit_regions(image):
        if all(_overlap(lit, r) < 0.5 for r in regions):
            regions.append(lit)
    if not regions:
        whole = run(_enhance(frame, 1.0), k)
        first = _roi(_select(whole), image.shape)
        if first is not None:
            regions.append(first)
    best = None
    for x0, y0, x1, y1, top in regions[:2]:
        crop = image[y0:y1, x0:x1]
        zoom = min(5.0, max(1.0, ZOOM_TEXT_HEIGHT / top)) if top else 3.0
        zoom = max(0.5, min(zoom, ZOOM_SIDE / float(max(crop.shape[:2]))))
        big = cv2.resize(crop, None, fx=zoom, fy=zoom, interpolation=cv2.INTER_CUBIC if zoom > 1 else cv2.INTER_AREA)
        inside = [f for f in whole if x0 <= f['cx'] <= x1 and y0 <= f['cy'] <= y1]
        fields = _merge([run(big, zoom, x0, y0), run(_enhance(big, zoom), zoom, x0, y0), inside])
        if not fields:
            continue
        agreed = sum(1 for f in fields if f['agreement'][0] >= 1)
        rank = (agreed, sum(1 for f in fields if f['unit']), -len(fields))
        if best is None or rank > best[0]:
            best = (rank, fields, (x0, y0, x1, y1))
        if agreed == len(fields):
            break                       # every digit confirmed: no need to look elsewhere
    if best is None:
        result['reasons'].append('No number was read from a display in this photograph')
        timings['total_seconds'] = time.time() - started
        return result
    _, fields, (x0, y0, x1, y1) = best
    if template is not None and template.get('fields'):
        fields, missing = apply_template(fields, template['fields'])
        result['template'] = {'expected': len(template['fields']), 'missing': missing}
        if not fields:
            result['reasons'].append('None of the commissioned fields was read: %s' % ', '.join(missing))
            timings['total_seconds'] = time.time() - started
            return result
        certain = all(f['confidence'] >= OK_SCORE for f in fields)
        result['status'] = 'ok' if certain and not missing else 'needs_review'
        result['confidence'] = float(min(f['confidence'] for f in fields)) * (1.0 if not missing else 0.5)
        if missing:
            result['reasons'].append('Commissioned field not read: %s' % ', '.join(missing))
        if not certain:
            result['reasons'].append('Independent readings of the display do not agree on every digit, or a digit is uncertain')
        return _finish(result, fields, (x0, y0, x1, y1), timings, started)
    if not any(_strong(f) for f in fields):
        # bare single digits are keypad keys or scale marks, not a displayed value
        result['reasons'].append('Only single digits without a unit were found; no displayed value was read')
        timings['total_seconds'] = time.time() - started
        return result
    certain = all(f['confidence'] >= OK_SCORE for f in fields) and len(fields) <= 12
    with_units = all(f['unit'] is not None for f in fields)
    orphans = max(f.get('orphan_units', 0) for f in fields)
    accepted = certain and with_units and orphans == 0
    result['status'] = 'ok' if accepted else 'needs_review'
    result['confidence'] = float(min(f['confidence'] for f in fields)) * (1.0 if with_units and orphans == 0 else 0.7)
    if not certain:
        result['reasons'].append('Independent readings of the display do not agree on every digit, or a digit is uncertain')
    if not with_units:
        result['reasons'].append('A number was read without its unit')
    if orphans:
        result['reasons'].append('A unit was seen without its number: the display was probably not read completely')
    return _finish(result, fields, (x0, y0, x1, y1), timings, started)


def _finish(result, fields, region, timings, started):
    for f in fields:
        result['fields'].append({'label': f.get('label'), 'value': f['value'], 'text': f['digits'], 'unit': f['unit'],
                                 'unit_from': f.get('unit_from'), 'box': [[float(p[0]), float(p[1])] for p in f['box']],
                                 'confidence': f['confidence'], 'agreement': f['agreement']})
        result['readings'].append({'value': f['value'], 'unit': f['unit'], 'label': f.get('label'),
                                   'method': 'display_text', 'source': 'display', 'text': f['digits']})
    result['value'], result['unit'] = fields[0]['value'], fields[0]['unit']
    x0, y0, x1, y1 = region
    result['geometry'] = {'display': {'x0': int(x0), 'y0': int(y0), 'x1': int(x1), 'y1': int(y1)}}
    timings['total_seconds'] = time.time() - started
    return result


def _letters(text):
    return re.sub(r'[^a-z0-9]', '', (text or '').lower())


def apply_template(fields, expected):
    """Keep the commissioned fields, in commissioned order. Returns (fields, names of missing ones).

    An expected field is {'label': text or None, 'unit': unit or None}. A read field
    matches by unit, and by label when both have one (similar spelling: recognition
    noise in a label must not lose the field). The approved unit and label replace
    whatever was recognised for them; the digits are never taken from the template.
    """
    import difflib
    free = list(fields)
    kept, missing = [], []
    for want in expected:
        name = _letters(want.get('label'))
        best = None
        for f in free:
            if want.get('unit') and f['unit'] not in (None, want['unit']):
                continue
            got = _letters(f.get('label'))
            likeness = difflib.SequenceMatcher(None, name, got).ratio() if name and got else None
            if name and got and likeness < 0.6 and name not in got and got not in name:
                continue
            if f['unit'] is None and not (name and got):
                continue                      # neither the unit nor the label ties this number to the field
            rank = (likeness if likeness is not None else 0.5, 1 if f['unit'] == want.get('unit') else 0)
            if best is None or rank > best[0]:
                best = (rank, f)
        if best is None:
            missing.append(str(want.get('label') or want.get('unit') or 'field'))
            continue
        f = dict(best[1])
        free.remove(best[1])
        if want.get('unit'):
            f['unit'], f['unit_from'] = want['unit'], 'commissioned'
        if want.get('label'):
            f['label'] = want['label']
        kept.append(f)
    return kept, missing


def template_from(result):
    """Expected fields of a display, from a reading a person has checked."""
    return {'fields': [{'label': f.get('label'), 'unit': f.get('unit')} for f in result.get('fields') or []]}
