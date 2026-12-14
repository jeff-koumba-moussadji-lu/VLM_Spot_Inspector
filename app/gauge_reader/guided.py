"""Dial reading guided by what the mission says about the inspection point.

A hint (see hints.py) can state the printed scale, the unit and how many gauges
share the photo. The pointer is always measured in the current photo; the hint
only fixes what the scale means and which dials are wanted.
"""
import difflib
import math
import re

import cv2

from . import calibration as cal_mod
from . import dial as dial_mod
from . import reader
from . import scale as scale_mod

PAD = 1.28          # crop half-width around a rim, in rim radii
PLATE = (2.15, 0.80)  # a nameplate sits between 2.15 and 0.80 radii above the centre


def _shift(geometry, dx, dy):
    if not geometry:
        return geometry
    out = dict(geometry)
    if out.get('dial'):
        out['dial'] = dict(out['dial'], cx=out['dial']['cx'] + dx, cy=out['dial']['cy'] + dy)
    for key in ('pivot', 'tip'):
        if out.get(key):
            out[key] = [out[key][0] + dx, out[key][1] + dy]
    for key in ('anchors', 'scale_ends', 'scale_table'):
        moved = []
        for item in out.get(key) or []:
            item = dict(item)
            if item.get('xy'):
                item['xy'] = [item['xy'][0] + dx, item['xy'][1] + dy]
            if item.get('box'):
                item['box'] = [[p[0] + dx, p[1] + dy] for p in item['box']]
            moved.append(item)
        if key in out:
            out[key] = moved
    return out


def pick_rims(gray, count):
    """The ``count`` separate, similar-sized rims with the best support, left to right.

    Sets are compared whole (1.6.7): the set that holds the most similar-sized, non-overlapping rims wins, then the
    one with the best summed rank. Before, the best single circle was taken first and every other rim had to be at
    least 0.55 x its radius and outside it, so a large faint arc (the dome of a dryer, OCPB1A-PI212-4-30RC, r 406 px)
    hid both real gauges (r 181-182 px, support 0.91-0.93) and only one or none was read.
    """
    h = gray.shape[0]
    rank = lambda c: c['support'] * min(1.0, c['r'] / (0.30 * h)) * (0.25 + 0.75 * c.get('visible', 1.0))
    circles = sorted(dial_mod.find_circles(gray), key=lambda c: -rank(c))

    def apart(c, chosen):
        return all(math.hypot(c['cx'] - k['cx'], c['cy'] - k['cy']) >= 0.9 * (c['r'] + k['r']) for k in chosen)

    best, best_key = [], None
    for anchor in circles[:12]:
        chosen = [anchor]
        for c in circles:
            if len(chosen) == count:
                break
            if c is anchor or not 0.75 <= c['r'] / anchor['r'] <= 1.0 / 0.75:
                continue
            if apart(c, chosen):
                chosen.append(c)
        key = (len(chosen), sum(rank(c) for c in chosen))
        if best_key is None or key > best_key:
            best, best_key = chosen, key
    return sorted(best, key=lambda c: c['cx'])


def _plate_text(image, circle, line_ocr_fn):
    """Words on the nameplate above a dial ('INLET PRESSURE'), or None."""
    if line_ocr_fn is None:
        return None
    h, w = image.shape[:2]
    cx, cy, r = circle['cx'], circle['cy'], circle['r']
    x0, x1 = int(max(0, cx - 1.45 * r)), int(min(w, cx + 1.45 * r))
    y0, y1 = int(max(0, cy - PLATE[0] * r)), int(max(0, cy - PLATE[1] * r))
    if x1 - x0 < 40 or y1 - y0 < 16:
        return None
    band = image[y0:y1, x0:x1]
    scale = 900.0 / max(band.shape[:2])
    if scale > 1.2:
        band = cv2.resize(band, None, fx=min(scale, 3.0), fy=min(scale, 3.0), interpolation=cv2.INTER_CUBIC)
    try:
        lines = line_ocr_fn(band) or []
    except Exception:
        return None
    words = []
    for line in lines:
        text = re.sub(r'[^A-Za-z0-9 /#&.-]', ' ', str(line.get('text', ''))).strip()
        letters = sum(ch.isalpha() for ch in text)
        if letters >= 3 and letters >= 0.6 * len(text.replace(' ', '')) and float(line.get('score', 1.0)) >= 0.6:
            words.append((sum(ch.isalpha() for ch in text), text))
    if not words:
        return None
    return tidy_label(max(words)[1])


PLATE_WORDS = ('TEMPERATURE', 'DIFFERENTIAL', 'DISCHARGE', 'PRESSURE', 'SUCTION', 'OUTLET', 'SUPPLY', 'RETURN', 'FILTER',
               'INLET', 'LEVEL', 'WATER', 'STEAM', 'FLOW', 'PUMP', 'TANK', 'LINE', 'AIR', 'GAS', 'OIL', 'N2', 'CDA')


GENERIC_PLATES = ('PRESSURE', 'TEMPERATURE', 'FLOW', 'LEVEL')


def tidy_label(text):
    """'COUTLET PRESSURE' / 'INLETPRESSURE' -> 'OUTLET PRESSURE' / 'INLET PRESSURE'.

    Nameplate words are re-spaced, and a stray character OCR made of a screw head is dropped.
    Text that is not made of known plate words is returned as read.
    """
    raw = re.sub(r'\s+', ' ', str(text)).strip().upper()[:40]
    packed, found, stray, pos = raw.replace(' ', ''), [], '', 0
    while pos < len(packed):
        word = next((w for w in PLATE_WORDS if packed.startswith(w, pos)), None)
        if word:
            found.append(word)
            pos += len(word)
        else:
            stray += packed[pos]
            pos += 1
    if found and len(stray) <= 1 and not stray.isdigit():
        return ' '.join(found)
    # one garbled word ('OPESSURE'): take the plate word it is one or two letters away from
    words = raw.split()
    fixed = []
    for word in words:
        if word in PLATE_WORDS or len(word) < 5 or any(ch.isdigit() for ch in word):
            fixed.append(word)
            continue
        close = [w for w in PLATE_WORDS if abs(len(w) - len(word)) <= 2 and difflib.SequenceMatcher(None, word, w).ratio() >= 0.8]
        fixed.append(close[0] if len(close) == 1 else word)
    return ' '.join(fixed)


def _calibration(hint):
    lo, hi, unit = hint['lo'], hint['hi'], hint.get('unit')
    cal = cal_mod.from_scale(lo, hi, unit or 'scale units')
    cal.update(source='orbit_metadata', approved=True, approved_by='the Orbit asset record')
    if not unit:
        cal['unit'] = None
    return cal


SMALL_SCALE = 0.35   # numbers read up to less than 35 % of the record's top: another scale


def _apply_hint(result, hint):
    """Check an automatic reading against the scale and unit the Orbit asset record states.

    The pointer and the printed numbers of this photo give the value. The record
    settles the unit, and a reading taken on a scale the record does not describe
    (the second scale of a dual dial, a neighbouring instrument) goes to review.
    """
    lo, hi, unit = hint.get('lo'), hint.get('hi'), hint.get('unit')
    readings = result.get('readings') or []
    value = result.get('value')
    if value is None or not readings:
        return result
    scale = readings[0].get('scale') or {}
    top, bottom = scale.get('max_number'), scale.get('min_number')
    notes = result.setdefault('reasons', [])
    span = (hi - lo) if (hi is not None and lo is not None) else (abs(hi) if hi is not None else None)
    other = _second_scale(result, hint, top)
    if other is not None:
        return other
    fits = True
    if hi is not None and top is not None and top > hi + 0.03 * abs(hi) + 1e-9:
        fits = False
    if lo is not None and bottom is not None and span and bottom < lo - 0.03 * span - 1e-9:
        fits = False
    if span and hi is not None and (value > hi + 0.05 * span or (lo is not None and value < lo - 0.05 * span)):
        fits = False
    if hi is not None and top is not None and hi > 0 and top < SMALL_SCALE * hi:
        # the numbers read stop far below the record's top: the pointer was read on another, smaller scale
        # (press_200_01, 9 Dec: the inner 0-14 bar ring of a 0-200 psi gauge cut off at the bottom gave 7.13 'psi')
        fits = False
    if not fits:
        notes.append('This reading was taken on a scale %s-%s; the Orbit asset record describes %s-%s%s'
                     % (_g(bottom), _g(top), _g(lo), _g(hi), (' ' + unit) if unit else ''))
        if result['status'] == 'ok':
            result['status'] = 'needs_review'
        result['hint_agrees'] = False
        return result
    result['hint_agrees'] = True
    confirmed = hi is not None and top is not None and abs(top - hi) <= 0.03 * abs(hi) + 1e-9
    if unit and result.get('unit') != unit:
        if result.get('unit') is not None:
            notes.append('Unit %s from the Orbit asset record (the reader had picked %s)' % (unit, result['unit']))
            if not confirmed and result['status'] == 'ok':
                # the printed scale does not confirm the record and the reader saw another unit: the value may
                # belong to that unit's scale, so it is not relabelled silently
                result['status'] = 'needs_review'
        notes[:] = [n for n in notes if 'Unit not established' not in n and 'unit unverified' not in n.lower()]
        result['unit'] = unit
        readings[0]['unit'] = unit
        readings[0]['unit_source'] = 'orbit_asset_record'
        if result['status'] == 'needs_review' and confirmed and result.get('confidence', 0) >= reader.OK_CONFIDENCE \
                and not any('not supported' in n for n in notes) and hint.get('family') != 'photohelic':
            result['status'] = 'ok'
    if confirmed:
        notes.append('Printed scale matches the Orbit asset record (%s-%s%s)' % (_g(lo if lo is not None else bottom), _g(hi), (' ' + unit) if unit else ''))
    return result


def _convert(value, source, target):
    table = scale_mod._PRESSURE_TO_PSI
    if source in table and target in table:
        return value * table[source] / table[target]
    if source == '°C' and target == '°F':
        return value * 9.0 / 5.0 + 32.0
    if source == '°F' and target == '°C':
        return (value - 32.0) * 5.0 / 9.0
    return None


def _second_scale(result, hint, top):
    """The pointer was read on the dial's other printed scale (bar on a psi gauge).

    Both scales show the same pointer, so the reading is converted to the unit
    of the Orbit asset record when the two scale tops describe the same range.
    Returns the updated result, or None when this is not that situation.
    """
    hi, unit, own = hint.get('hi'), hint.get('unit'), result.get('unit')
    if hi is None or top is None or not unit or own in (None, unit):
        return None
    top_converted = _convert(top, own, unit)
    if top_converted is None or abs(top - hi) <= 0.03 * abs(hi) or abs(top_converted - hi) > 0.12 * abs(hi):
        return None
    readings = result['readings']
    original = dict(readings[0])
    value = _convert(result['value'], own, unit)
    readings[0] = dict(original, value=value, unit=unit, method='converted_from_printed_scale',
                       source='printed_scale', converted_from={'value': original.get('value'), 'unit': own})
    readings.insert(1, original)
    result['value'], result['unit'] = value, unit
    result['hint_agrees'] = True
    result.setdefault('reasons', []).append(
        'Pointer read on the %s scale and converted to %s, the unit of the Orbit asset record' % (own, unit))
    return result


def _g(v):
    return '?' if v is None else ('%g' % v)


def read_one(image, hint=None, ocr_fn=None, threads=2):
    hint = hint or {}
    result = reader.read_gauge(image, ocr_fn=ocr_fn, threads=threads)
    result['hint_mode'] = None
    if hint.get('hi') is None and not hint.get('unit'):
        return result
    if result.get('value') is not None:
        result['hint_mode'] = 'checked'
        return _apply_hint(result, hint)
    if hint.get('lo') is not None and hint.get('hi') is not None and hint['hi'] > hint['lo']:
        # No printed number could be read. The stated scale laid on the graduated arc gives a
        # candidate only: measured on the reviewed photos it runs low, so it is never accepted.
        typed = reader.read_gauge(image, calibration=_calibration(hint), ocr_fn=ocr_fn, threads=threads)
        if typed.get('value') is not None:
            typed['status'] = 'needs_review'
            typed.setdefault('reasons', []).append('No printed number was readable; value estimated from the scale in the Orbit asset record')
            typed['hint_mode'] = 'stated_scale_estimate'
            return typed
    return result


def read(image, hint=None, ocr_fn=None, line_ocr_fn=None, threads=2):
    """One result for the photo. With ``count`` > 1 the result carries one entry per dial in ``dials``."""
    hint = hint or {}
    count = int(hint.get('count') or 1)
    if count <= 1:
        result = read_one(image, hint, ocr_fn, threads)
        result['dials'] = None
        return result
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
    rims = pick_rims(gray, count)
    h, w = gray.shape[:2]
    dials, timings = [], {}
    for index, c in enumerate(rims):
        x0, y0 = int(max(0, c['cx'] - PAD * c['r'])), int(max(0, c['cy'] - PAD * c['r']))
        x1, y1 = int(min(w, c['cx'] + PAD * c['r'])), int(min(h, c['cy'] + PAD * c['r']))
        one = read_one(image[y0:y1, x0:x1], hint, ocr_fn, threads)
        one['geometry'] = _shift(one.get('geometry'), x0, y0)
        one['crop'] = [x0, y0, x1, y1]
        one['label'] = _plate_text(image, c, line_ocr_fn)
        one['position'] = index
        for key, value in (one.get('timings') or {}).items():
            timings[key] = timings.get(key, 0.0) + float(value or 0.0)
        dials.append(one)
    names = ['Left gauge', 'Right gauge'] if count == 2 else ['Gauge %d' % (i + 1) for i in range(count)]
    seen = set()
    for i, one in enumerate(dials):
        name = names[i] if i < len(names) else 'Gauge %d' % (i + 1)
        if not one['label'] or one['label'] in seen:
            one['label'] = name
        elif one['label'] in GENERIC_PLATES:
            # a plate that only names the quantity does not say which gauge this is
            one['label'] = '%s (%s)' % (name, one['label'].title())
        seen.add(one['label'])
    readable = [d for d in dials if d.get('value') is not None]
    reasons = []
    if len(rims) < count:
        reasons.append('The Orbit asset record says %d gauges; %d found in this photo' % (count, len(rims)))
    if len(readable) < len(dials):
        reasons.append('%d of %d gauges could not be read' % (len(dials) - len(readable), len(dials)))
    if len(readable) == count and all(d['status'] == 'ok' for d in dials):
        status = 'ok'
    elif readable:
        status = 'needs_review'
    else:
        status = 'unreadable'
    first = readable[0] if readable else None
    return {'reader': 'gauge_geometry', 'version': reader.VERSION, 'status': status,
            'value': None if first is None else first['value'], 'unit': None if first is None else first.get('unit'),
            'readings': [], 'confidence': min([d.get('confidence', 0.0) for d in dials] or [0.0]),
            'geometry': None if first is None else first.get('geometry'), 'timings': timings, 'reasons': reasons,
            'calibrated': bool(dials and dials[0].get('calibrated')), 'dials': dials, 'hint_mode': 'multiple'}
