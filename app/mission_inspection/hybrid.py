"""Hybrid reading of one inspection photo.

    mission metadata  ->  what to look for (instrument, scale, unit, how many)
    classical vision  ->  needle geometry, OCR of scales and screens
    local model       ->  reads screens, names fields, cross-checks (Qwen3-VL on the Core I/O)
    fusion            ->  one result: a value is accepted when independent evidence agrees
    card              ->  one image for Orbit with the reading, marks, time and details

A reader fault or a missing model never loses the photo: the capture is still
published with whatever was established and a plain reason.
"""
import difflib
import hashlib
import math
import re
import time
import traceback
from pathlib import Path

from .gauge_adapter import MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS, _number, build_row, plain
from .util import atomic_bytes, atomic_json, clean_error, confined, read_json

VERSION = '1.6.6'
SCHEMA = 'project-gauge-ai/hybrid-reading/1'
CLASSICAL_BUDGET = 90.0
MODEL_ONLY = ('level', 'tote', 'rotameter', 'lamp', 'scene')
FAMILY_NAMES = {'dial': 'Analog gauge', 'photohelic': 'Differential-pressure gauge', 'display': 'Digital display',
                'level': 'Tank / tote level', 'tote': 'Tote presence', 'rotameter': 'Flow meter (float)',
                'lamp': 'Indicator lamps', 'scene': 'General inspection', 'none': 'No instrument', None: 'Instrument'}

PROMPTS = {
    'display': ('You are reading the screen of an industrial instrument in this photo.\n'
                'List every live measured value shown on the screen. Copy each number exactly as displayed '
                '(sign, digits, decimal point) and the unit printed next to it.\n'
                'Do not list setpoints, limits, menu items, dates, times, model names or button labels.\n'
                '%s'
                'Return JSON only: {"readings":[{"label":"short name","value":"number as shown","unit":"unit or empty"}]}'),
    'dial': ('This photo shows an analog gauge with a pointer. Read the printed scale and the pointer carefully.\n'
             'Some pointers have a wide counterweight on the other side of the centre: read where the thin, '
             'pointed end points, not the wide end.\n'
             'Return JSON only: {"min": lowest printed scale number, "max": highest printed scale number, '
             '"unit": "printed unit", "value": the number the pointer indicates}'),
    'level': ('This photo shows a tank, tote or sight glass. Estimate how full it is from the visible liquid surface.\n'
              'Return JSON only: {"visible": true or false, "level_percent": number from 0 to 100 or null, '
              '"scale_value": number printed at the liquid surface or null, "unit": "unit or empty"}'),
    'tote': ('This photo shows a bay where a chemical tote or drum may stand.\n'
             'Return JSON only: {"present": true or false, "count": number of totes or drums visible, "note": "a few words"}'),
    'rotameter': ('This photo shows a flow meter with a float inside a graduated tube. Read the scale at the float.\n'
                  'Return JSON only: {"value": number at the float or null, "unit": "printed unit or empty", '
                  '"min": lowest scale number, "max": highest scale number}'),
    'lamp': ('This photo shows indicator lamps on a panel. List each lamp.\n'
             'Return JSON only: {"lamps":[{"label":"text near the lamp","color":"colour","on":true or false}]}'),
    'scene': ('Read the instruments in this photo.\n'
              'Return JSON only: {"instrument":"gauge, display, level or none",'
              '"readings":[{"label":"short name","value":"number as shown","unit":"unit or empty"}]}'),
}


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _digits(text):
    """Digits of a number as written, for comparing two readers: '-143.10' -> '-143.1'."""
    m = re.search(r'[-+−]?\d[\d,]*(?:\.\d+)?', str(text).replace(' ', ''))
    if not m:
        return None
    t = m.group(0).replace('−', '-').replace('+', '').replace(',', '')
    if '.' in t:
        t = t.rstrip('0').rstrip('.')
    return t or '0'


def _to_float(text):
    d = _digits(text)
    try:
        return None if d is None else float(d)
    except ValueError:
        return None


_NOT_UNITS = ('none', 'null', 'empty', 'n/a', 'na', 'unknown', '-', '?', '', 'nil', 'no', 'value')
_QUANTITY_UNITS = {
    'temperature': ('°f', '°c', 'f', 'c', 'degf', 'degc', 'deg f', 'deg c'),
    'dew': ('°f', '°c', 'f', 'c', 'degf', 'degc'),
    'pressure': ('psi', 'psig', 'psia', 'bar', 'barg', 'mbar', 'kpa', 'mpa', 'pa', 'inhg', 'inh2o', 'torr'),
    'humidity': ('%', '%rh', 'rh'),
    # drive keypads (ABB ACS/ACH): speed, output frequency, motor current
    'speed': ('rpm', 'r/min', '1/min'),
    'frequency': ('hz',),
    'current': ('a', 'amp', 'amps'),
    'voltage': ('v', 'vac', 'vdc', 'volt', 'volts'),
    'power': ('kw', 'w', 'hp'),
    'flow': ('gpm', 'lpm', 'l/min', 'lfpm', 'cfm', 'scfm', 'm3/h', 'm³/h'),
}
_LABEL_STARTS = ('dew', 'temp', 'press', 'flow', 'hum', 'speed', 'freq', 'curr', 'ph', 'rh', 'set', 'sp', 'pv',
                 'level', 'volt', 'amp', 'power', 'display value')
_QUANTITY_WORDS = {'temperature': ('temp',), 'pressure': ('press',), 'dew': ('dew',), 'humidity': ('hum', 'rh'),
                   'flow': ('flow',), 'speed': ('speed', 'motor speed'), 'frequency': ('freq', 'output freq'),
                   'current': ('curr', 'amp', 'motor curr'), 'voltage': ('volt',), 'power': ('power',), 'level': ('level',),
                   'ph': ('ph',)}


_QUANTITY_NAMES = ('Temperature', 'Pressure', 'Dew Point', 'Humidity', 'Flow', 'Speed', 'Frequency', 'Current',
                   'Voltage', 'Power', 'Level', 'Setpoint')


_SIGN_WORDS = re.compile(r'danger|shock|hazard|warning|caution|isolate|energi[sz]ed|arc ?flash|before ?opening|wait ?\d', re.I)


_MAINS_VOLTS = (110, 115, 120, 208, 220, 230, 240, 277, 380, 400, 415, 440, 460, 480, 575, 600, 690)


def _mains_only(fields):
    """True when every number left on a 'display' is a mains voltage (480 V ...): on drive cabinets that is the
    danger sign next to the keypad, not the screen (5 Dec missions: 3 photos read '480 V' as the display)."""
    seen = []
    for f in fields:
        value = f.get('value') if f.get('value') is not None else f.get('candidate_value')
        try:
            value = float(value)
        except (TypeError, ValueError):
            return False
        if str(f.get('unit') or '').upper() not in ('V', 'VAC') or round(value) not in _MAINS_VOLTS:
            return False
        seen.append(value)
    return bool(seen)


def _sign_text(label):
    """True for warning-sign text next to a keypad ('LIVE 480 VOLTS - ISOLATE SUPPLY', 'ShockHazard')."""
    return isinstance(label, str) and bool(_SIGN_WORDS.search(label))


def _junk_label(label):
    """OCR debris used as a field name: '-165.8-8F', 'pew', 'bew'. Names such as 'CO2' or 'Zone 2' are kept."""
    if not isinstance(label, str) or not label.strip():
        return True
    text = label.strip().lower()
    packed = text.replace(' ', '')
    digits = sum(ch.isdigit() for ch in packed)
    if digits and (digits > 0.34 * len(packed) or re.search(r'\d[.,]\d', packed) or packed[0] in '-+'):
        return True
    return len(packed) <= 4 and not digits and not text.startswith(_LABEL_STARTS)


def _spell(label):
    """'Pressurg' -> 'Pressure': a label one or two letters away from a quantity name takes that name."""
    if not isinstance(label, str) or len(label.strip()) < 5:
        return label
    text = label.strip()
    for name in _QUANTITY_NAMES:
        if text.lower() == name.lower():
            return text
        if abs(len(text) - len(name)) <= 2 and difflib.SequenceMatcher(None, text.lower(), name.lower()).ratio() >= 0.8:
            return name
    return text


def _fragment_of(field, others):
    """True when a number read without a unit is only the head or tail of another field's number
    ('4.3' beside '104.3'): OCR split one value in two."""
    if field.get('unit') or field.get('method') == 'ocr_and_model':
        return False
    mine = _digits(field.get('text') if field.get('text') not in (None, '') else field.get('value') or field.get('candidate_value'))
    if not mine or len(mine.replace('-', '')) < 2:
        return False
    for other in others:
        if other is field:
            continue
        theirs = _digits(other.get('text') if other.get('text') not in (None, '') else other.get('value') or other.get('candidate_value'))
        if theirs and theirs != mine and len(theirs) > len(mine) and (theirs.endswith(mine) or theirs.lstrip('-').startswith(mine)):
            return True
    return False


def check_display_fields(row, hint):
    """Tidy a display result against the Orbit asset record. Returns the list of missing quantities.

    * junk labels are dropped, and a number without a unit that repeats another field is removed;
    * each quantity the asset ID names (TEMPERATURE, PRESSURE ...) is matched to a field by its
      label or, for an unnamed field, by its unit, and the field takes that name;
    * a named quantity with no field makes the photo REVIEW: a READ must not hide a missing value.
    """
    if row.get('instrument') != 'display' and row.get('reader') not in ('display_text', 'hybrid_display'):
        return []
    fields = [f for f in row.get('readings') or [] if f.get('display', True)]
    signs = [f for f in fields if _sign_text(f.get('label'))]
    if signs:
        fields = [f for f in fields if f not in signs]
        row['readings'] = fields + [f for f in row.get('readings') or [] if not f.get('display', True)]
        row.setdefault('reasons', []).insert(0, 'Numbers on a warning sign were left out (%s)' % ', '.join(
            ('%s %s' % (f.get('text') or f.get('value') or f.get('candidate_value'), f.get('unit') or '')).strip() for f in signs))
        if not fields:
            row.update(status='unreadable', value=None, candidate_value=None, unit=None, readings_complete=False)
            return []
        first = fields[0]
        row['value'] = first.get('value') if row.get('status') == 'ok' else None
        row['candidate_value'] = first.get('candidate_value') if first.get('value') is None else first.get('value')
        row['unit'] = first.get('unit')
    if not fields:
        return []
    for f in fields:
        f['label'] = None if _junk_label(f.get('label')) else _spell(f.get('label'))
    whole = [f for f in fields if not _fragment_of(f, fields)]
    if whole and len(whole) < len(fields):
        alone = [str(f.get('label') or 'A value') for f in whole if f.get('method') == 'model_only']
        row.setdefault('reasons', []).insert(0, (
            '%s: read by the local model; OCR saw only part of the number' % ', '.join(alone)) if alone else
            'A number fragment that repeats part of another value was left out')
        fields = whole
        if all(f.get('method') in ('ocr_and_model', 'model_only') for f in fields):
            row['reasons'] = [r for r in row['reasons'] if 'do not agree on every digit' not in r
                              and 'read by the model only' not in r]
    seen, kept = {}, []
    for f in fields:
        key = str(f.get('text') if f.get('text') not in (None, '') else f.get('value') or f.get('candidate_value'))
        if key in seen and not f.get('unit'):
            continue                         # the same number read twice, once without its unit
        seen[key] = f
        kept.append(f)
    fields = kept
    if _mains_only(fields):
        # every value, not only the photo: an accepted 480 V inside a REVIEW photo still went to Orbit as READ (1.6.2)
        demote(row, 'Only a mains voltage was read (%s): usually the danger sign next to the keypad, not the screen'
               % ', '.join('%g V' % float(f.get('value') or f.get('candidate_value')) for f in fields))
    missing = []
    taken = set()
    # Fields a person listed (asset table, Orbit tags) are matched by check_expected, by name and unit; this older
    # check matches quantity words in recognised labels and would call a value missing when OCR garbled its label
    # ("AUTOR 2930 rpm" on drive keypads, 5 Dec missions).
    for quantity in (hint.get('quantities') or []) if not hint.get('fields') else []:
        words = _QUANTITY_WORDS.get(quantity, (quantity[:4],))
        match = next((i for i, f in enumerate(fields) if i not in taken and f.get('label')
                      and str(f['label']).lower().startswith(words)), None)
        if match is None:
            units = _QUANTITY_UNITS.get(quantity)
            match = next((i for i, f in enumerate(fields) if i not in taken and units and
                          (not f.get('label') or str(f['label']).lower().startswith('display value')) and
                          str(f.get('unit') or '').strip().lower() in units), None)
            if match is not None:
                fields[match]['label'] = quantity.title()
        if match is None:
            missing.append(quantity)
        else:
            taken.add(match)
    for index, f in enumerate(fields):
        f['field_id'] = 'field-%d' % (index + 1)
        f['role'] = 'primary' if index == 0 else 'secondary'
        if not f.get('label'):
            f['label'] = 'Display value %d' % (index + 1)
    row['readings'] = fields + [f for f in row.get('readings') or [] if not f.get('display', True)]
    reasons = row.setdefault('reasons', [])
    if not any(f.get('method') == 'ocr_only' for f in fields):
        reasons[:] = [r for r in reasons if 'found by OCR but not listed by the model' not in r]
    if row.get('status') == 'ok':
        reasons[:] = [r for r in reasons if 'do not agree on every digit' not in r]
    if missing:
        reasons.insert(0, 'The asset record lists %s; %s not read' % (
            ' and '.join(m for m in missing), 'it was' if len(missing) == 1 else 'they were'))
        if row.get('status') == 'ok':
            row['status'] = 'needs_review'
            row['readings_complete'] = False
            first = fields[0]
            row['candidate_value'] = first.get('value') if first.get('value') is not None else first.get('candidate_value')
            row['value'] = None
    return missing


def _value(field):
    for key in ('value', 'candidate_value'):
        if _number(field.get(key)):
            return float(field[key])
    return None


def drop_stray_numbers(row):
    """A lone number of one digit, without a unit, next to values that have units, is OCR debris (a stray '4'
    between two display lines, a 'CKT 8' plate number). It stays in the JSON but is not reported (1.4.0)."""
    if row.get('instrument') != 'display':
        return []
    shown = [f for f in row.get('readings') or [] if f.get('display', True)]
    with_units = [f for f in shown if f.get('unit')]
    stray = []
    for f in shown:
        value = _value(f)
        if value is None:
            continue
        text = str(f.get('text') if f.get('text') not in (None, '') else '')
        label = re.sub(r'[^a-z]', '', str(f.get('label') or '').lower())
        if f.get('status') != 'ok' and label and any(
                o is not f and o.get('status') == 'ok' and re.sub(r'[^a-z]', '', str(o.get('label') or '').lower()) == label
                for o in shown):
            stray.append(f)                  # 'Temperature 4' (REVIEW) beside 'Temperature 65.4 °F' (READ)
        elif not f.get('unit') and with_units and abs(value) < 10 and float(value).is_integer() and '.' not in text:
            stray.append(f)
    for f in stray:
        f['display'] = False
        f['left_out'] = 'stray number'
    if stray:
        row.setdefault('reasons', []).insert(0, 'Stray number(s) left out: %s' % ', '.join(
            '%g' % _value(f) for f in stray))
        rest = [f for f in shown if f not in stray]
        if rest and row.get('status') == 'needs_review' and all(f.get('status') == 'ok' for f in rest):
            # the stray number was the only doubt: the confirmed values stand
            for f in rest:
                if f.get('value') is None and _number(f.get('candidate_value')):
                    f['value'], f['candidate_value'] = f['candidate_value'], None
            row['status'] = 'ok'
            row['readings_complete'] = True
            row['value'], row['candidate_value'] = rest[0].get('value'), None
            row['reasons'] = [r for r in row['reasons'] if 'do not agree on every digit' not in r
                              and 'found by OCR but not listed by the model' not in r]
    return stray


def _base_unit(text):
    t = str(text or '').strip().lower().replace('°', '').replace('deg', '').replace(' ', '')
    for base in ('psi', 'bar', 'kpa', 'mpa', 'inh2o', 'inhg', 'rpm', 'hz', 'gpm', 'scfm', 'scfh', 'cfm'):
        if t.startswith(base):
            return base
    return t


_TO_PSI = {'psi': 1.0, 'bar': 14.5037738, 'kpa': 0.145037738, 'mpa': 145.037738, 'kgf/cm2': 14.2233433,
           'kgf/cm²': 14.2233433, 'inh2o': 0.0361273, 'inhg': 0.491154}


def _pressure_factor(unit_from, unit_to):
    """Multiplier from one pressure unit to another, or None (psid/psig/psia count as psi)."""
    def base(u):
        t = str(u or '').strip().lower().replace(' ', '')
        for b in ('kgf/cm2', 'kgf/cm²', 'inh2o', 'inhg', 'kpa', 'mpa', 'psi', 'bar'):
            if t.startswith(b):
                return b
        return None
    a, b = base(unit_from), base(unit_to)
    if a is None or b is None or a == b:
        return None
    return _TO_PSI[a] / _TO_PSI[b]


def _match_spec(fields, spec, used):
    name = spec['name'].strip().lower()
    for f in fields:
        label = str(f.get('label') or '').strip().lower()
        if id(f) not in used and label and (label.startswith(name[:5]) or name.startswith(label[:5]) and len(label) >= 4 or
                                            difflib.SequenceMatcher(None, label, name).ratio() >= 0.75):
            return f
    if spec.get('unit'):
        same = [f for f in fields if id(f) not in used and _base_unit(f.get('unit')) == _base_unit(spec['unit'])]
        if len(same) == 1:
            return same[0]
    return None


def check_expected(row, hint):
    """Hold the reading against what a person wrote (metadata tags or asset table) (1.4.0).

    * displays with listed fields: each listed value takes the listed name and unit; other numbers on the
      screen are kept in the JSON but not reported; a listed value that was not found makes the photo REVIEW;
    * a value outside the listed range is never READ. On a display, a lost minus sign or decimal point that
      brings it inside the range is restored, as REVIEW.
    """
    specs = hint.get('fields') or []
    shown = [f for f in row.get('readings') or [] if f.get('display', True)]
    notes, changed = [], False
    if specs and row.get('instrument') == 'display' and shown:
        used = {}
        for spec in specs:
            f = _match_spec(shown, spec, used)
            if f is not None:
                used[id(f)] = spec
                f['label'] = spec['name']
                if spec.get('unit'):
                    f['unit'] = spec['unit']
                f['expected'] = spec
        if used:
            extra = [f for f in shown if id(f) not in used]
            for f in extra:
                f['display'] = False
                f['left_out'] = 'not listed'
            if extra:
                notes.append('Other numbers on the screen were left out (not listed): %s' % ', '.join(
                    ('%g %s' % (_value(f), f.get('unit') or '')).strip() for f in extra if _value(f) is not None))
            missing = [s['name'] for s in specs if not any(v is s for v in used.values())]
            if missing:
                notes.append('Listed but not found on the screen: %s' % ', '.join(missing))
                changed = True
            shown = [f for f in shown if id(f) in used]
            for i, f in enumerate(shown):
                f['role'] = 'primary' if i == 0 else 'secondary'
        else:
            notes.append('None of the listed values (%s) was recognised on the screen' % ', '.join(s['name'] for s in specs))
            changed = True
    elif specs and row.get('instrument') == 'dial' and len(specs) == 1:
        primary = [f for f in shown if f.get('role', 'primary') == 'primary'][:1]
        for f in primary:
            f['label'] = specs[0]['name']
            if specs[0].get('lo') is not None:
                f['expected'] = specs[0]
            factor = _pressure_factor(f.get('unit'), specs[0].get('unit'))
            value = _value(f)
            if factor and value is not None:
                # the scale read is in another pressure unit than listed (bar ring of a psi gauge): convert (1.4.2)
                new = round(value * factor, 3)
                notes.append('%s: %g %s converted to %g %s as listed' % (f['label'], value, f.get('unit'), new, specs[0]['unit']))
                key = 'value' if f.get('value') is not None else 'candidate_value'
                f[key], f['unit'], f['text'] = new, specs[0]['unit'], '%g' % new
    elif specs and row.get('instrument') in MODEL_ONLY and len(specs) == 1 and shown:
        # model-only readers (flow tubes, levels): the listed name and unit are the person's choice of scale (1.4.1)
        f = shown[0]
        f['label'] = specs[0]['name']
        if specs[0].get('unit'):
            f['unit'] = specs[0]['unit']
        if specs[0].get('lo') is not None:
            f['expected'] = specs[0]
    every = row.get('readings') or []
    for f in list(shown):
        spec = f.get('expected') or {}
        places = spec.get('decimals')
        digits = re.sub(r'\D', '', str(f.get('text') or ''))
        if places is None or row.get('instrument') != 'display' or not digits:
            continue
        value = int(digits) / (10.0 ** int(places))
        if str(f.get('text') or '').strip().startswith('-'):
            value = -value
        twin = [o for o in every if o is not f and re.sub(r'\D', '', str(o.get('text') or '')) == digits]
        if value != _value(f) or twin:
            notes.append('%s: digits %s with %d decimal(s) as listed = %g%s' % (
                f.get('label') or 'Value', digits, int(places), value, ' (OCR and model agree on the digits)' if twin else ''))
        if twin and f.get('status') != 'ok' and not any(o.get('status') == 'needs_review' and o.get('display', True)
                                                         and o is not f for o in shown):
            f['value'], f['candidate_value'], f['status'] = value, None, 'ok'
            row['reasons'] = [r for r in row.get('reasons') or [] if 'read by the model only' not in r
                              and 'found by OCR but not listed by the model' not in r]
            if row.get('status') == 'needs_review' and all(o.get('status') == 'ok' for o in shown):
                row['status'], row['readings_complete'] = 'ok', True
        elif f.get('value') is not None:
            f['value'] = value
        else:
            f['candidate_value'] = value
        f['text'] = ('%.' + str(int(places)) + 'f') % value
    lo_row, hi_row, unit_row = hint.get('lo'), hint.get('hi'), hint.get('unit')
    for f in shown:
        spec = f.get('expected') or {}
        lo, hi = spec.get('lo'), spec.get('hi')
        if lo is None or hi is None:
            if lo_row is None or hi_row is None:
                continue
            if len(shown) > 1 and f.get('unit') and unit_row and _base_unit(f['unit']) != _base_unit(unit_row):
                continue
            lo, hi = float(lo_row), float(hi_row)
        value = _value(f)
        if value is None:
            continue
        margin = 0.03 * (hi - lo)
        if lo - margin <= value <= hi + margin:
            continue
        if value < lo and spec.get('below') is not None and row.get('instrument') != 'display':
            # unmarked zone below the printed scale (purge flow '< 200 SCFM' = inactive): a fixed value (1.4.1)
            notes.append('%s: pointer below the printed start %g, reported as %g' % (f.get('label') or 'Value', lo, spec['below']))
            if spec.get('unit'):
                f['unit'] = spec['unit']
            if f.get('value') is not None:
                f['value'] = spec['below']
            else:
                f['candidate_value'] = spec['below']
            f['text'] = '%g' % spec['below']
            continue
        fixed, why = None, None
        if spec.get('other') and lo - margin <= value * spec['other'] <= hi + margin:
            fixed, why = round(value * spec['other'], 3), 'read on the tube\'s other scale, converted'
        elif row.get('instrument') == 'display':
            if value > 0 and lo - margin <= -value <= hi + margin:
                fixed, why = -value, 'minus sign restored'
            else:
                for d in (10.0, 100.0, 1000.0):
                    if lo - margin <= value / d <= hi + margin:
                        fixed, why = round(value / d, 6), 'decimal point restored'
                        break
        if fixed is not None:
            notes.append('%s: %g read, %g reported (%s; expected %g to %g)' % (f.get('label') or 'Value', value, fixed, why, lo, hi))
            f['candidate_value'], f['value'] = fixed, None
            f['text'] = '%g' % fixed
        else:
            notes.append('%s: %g is outside the expected %g to %g' % (f.get('label') or 'Value', value, lo, hi))
            if f.get('value') is not None:
                f['candidate_value'], f['value'] = f['value'], None
        f['status'] = 'needs_review'
        changed = True
    if notes:
        row.setdefault('reasons', [])[0:0] = notes
    if shown:
        first = shown[0]
        row['unit'] = first.get('unit') if first.get('unit') else row.get('unit')
    if changed and row.get('status') == 'ok':
        row['status'] = 'needs_review'
        row['readings_complete'] = False
    if row.get('status') != 'ok' and shown:
        row['value'] = None
        row['candidate_value'] = _value(shown[0])
    elif shown and shown[0].get('value') is not None:
        row['value'] = shown[0]['value']
    return notes


# values of a drive keypad when the asset table only names its quantities (e.g. VFD*, HVAC*: speed;frequency;current)
KEYPAD_DEFAULTS = {'speed': {'name': 'Speed', 'unit': 'rpm', 'lo': 0, 'hi': 3600},
                   'frequency': {'name': 'Frequency', 'unit': 'Hz', 'lo': 0, 'hi': 60, 'decimals': 1},
                   'current': {'name': 'Current', 'unit': 'A', 'lo': 0, 'hi': 400, 'decimals': 1}}


def keypad_specs(hint):
    """The values the keypad reader checks: the fields the asset table lists, or, for a row that only lists the
    quantities speed and frequency (and current), the usual drive screen (1.6.4)."""
    if hint.get('fields'):
        return hint['fields']
    quantities = [q for q in (hint.get('quantities') or []) if q in KEYPAD_DEFAULTS]
    if 'speed' in quantities and 'frequency' in quantities:
        return [dict(KEYPAD_DEFAULTS[q]) for q in ('speed', 'frequency', 'current') if q in quantities]
    return []


def withhold(row, reason):
    """REVIEW, and none of its numbers is reported to the data platform: the photo shows another kind of
    instrument than the record says (a sign beside the gauge), so its numbers are not readings of it (1.4.0)."""
    demote(row, reason)
    row['report_values'] = False
    return row


def demote(row, reason):
    """Turn a READ into REVIEW everywhere it shows: the photo, every value, and so Orbit's Key Results."""
    changed = False
    for f in row.get('readings') or []:
        if f.get('status') == 'ok':
            f['status'] = 'needs_review'
            if f.get('value') is not None:
                f['candidate_value'], f['value'] = f['value'], None
            changed = True
    if row.get('status') == 'ok':
        row['status'] = 'needs_review'
        row['readings_complete'] = False
        if row.get('value') is not None:
            row['candidate_value'], row['value'] = row['value'], None
        changed = True
    if changed:
        row.setdefault('reasons', []).insert(0, reason)
    return changed


def _drive(context, capture):
    """True when the Asset ID or inspection name names a variable-frequency drive (AFD / VFD)."""
    text = ' '.join(str(t or '') for t in (context.get('asset_id'), capture.get('action_name'))).upper()
    return bool(re.search(r'(?<![A-Z])[AV]FD(?![A-Z])', text))


def family_mismatch(hint, row):
    """A plain sentence when a person-made record names one instrument type and the photo was read as another.
    Seen in the field: a PTZ aimed at a sign beside a gauge, the sign text read as a display ('30 bar')."""
    if hint.get('source') not in ('asset_id', 'asset_table', 'action_code', 'metadata_tags'):
        return None
    expected = {'photohelic': 'dial'}.get(hint.get('family'), hint.get('family'))
    found = row.get('instrument')
    if expected in ('dial', 'display') and found in ('dial', 'display') and expected != found:
        names = {'dial': 'an analog gauge', 'display': 'a digital display'}
        return 'The asset record expects %s but %s was read: check the camera framing' % (names[expected], names[found])
    return None


class Hybrid(object):
    def __init__(self, root, settings=None, vlm_client=None):
        self.root = Path(root)
        path = self.root / 'config/gauge.json'
        self.settings = settings if settings is not None else (read_json(path) if path.is_file() else {})
        import cv2
        import numpy
        import gauge_reader
        from gauge_reader import card, display, guided, hints, keypad, ocr, reader, router, scale
        self.cv2, self.np = cv2, numpy
        self.keypad = keypad
        self.card, self.display, self.guided, self.hints = card, display, guided, hints
        self.ocr, self.reader, self.router, self.scale = ocr, reader, router, scale
        cv2.setNumThreads(2)
        package = Path(gauge_reader.__file__).resolve().parent
        self.identity = {'reader': 'hybrid', 'version': VERSION, 'dial_reader': reader.VERSION,
                         'display_reader': display.VERSION, 'router': router.VERSION,
                         'opencv': cv2.__version__, 'numpy': numpy.__version__, 'ocr': ocr.state(),
                         'code_sha256': {p.name: _sha(p.read_bytes()) for p in sorted(package.glob('*.py'))}}
        from .asset_table import AssetTable
        self.assets = AssetTable(self.settings.get('asset_table') or (self.root / 'config/assets.csv'))
        self.vlm = vlm_client
        if self.vlm is None and (self.settings.get('vlm') or {}).get('enabled'):
            from . import vlm as vlm_mod
            cfg = self.settings['vlm']
            self.vlm = vlm_mod.Client(cfg['dir'], cfg.get('model_root') or vlm_mod.MODEL_ROOT)
        self.deadline = None

    def _hint(self, context, capture):
        """What to look for, strongest first: Orbit metadata tags (type=, range=, unit=, count=, field=), the asset
        table, the Asset ID text, the inspection name. With none of them the photo alone decides. Anything that
        cannot be understood is ignored, never fatal (1.4.0)."""
        from .asset_table import tags_hint
        custom = context.get('custom_metadata') or []
        try:
            tags = tags_hint(custom)
        except Exception:
            tags = None
        hint = None
        try:
            hint = self.assets.hint(context.get('asset_id'), capture.get('action_name'))
        except Exception:                 # a damaged table must never stop the reading
            hint = None
        if hint is None:
            words = [c for c in custom if not (isinstance(c, str) and '=' in c)]
            hint = self.hints.parse(context.get('asset_id'), capture.get('action_name'), words)
        hint = dict(hint)
        if tags:
            problems = tags.pop('tag_problems', None)
            if tags.get('source'):
                if tags.get('family') and tags['family'] != hint.get('family'):
                    # another instrument type: what the weaker source said about scale and fields no longer applies
                    for name in ('lo', 'hi', 'unit', 'code', 'make', 'model'):
                        hint[name] = None
                    hint.pop('quantities', None)
                    hint.pop('fields', None)
                    hint['count'] = 1
                hint.update(tags)
            if problems:
                hint['tag_problems'] = problems
        companions = [c for c in (context.get('companions') or []) if isinstance(c, str)]
        if companions and not (tags and tags.get('family')):
            # a thermal or acoustic inspection: the PTZ photo is its context picture (1.6.6). Only an explicit
            # Orbit tag (type=...) on the inspection can still ask for a reading.
            hint = dict(hint, family='none', source='companion', companions=companions[:3])
        if hint.get('unit'):
            hint['unit'] = self._unit(hint['unit'])
        return hint

    # ------------------------------------------------------------------ classical stage
    def _classical(self, image, hint):
        family = self.settings.get('instrument') or hint.get('family')
        calibration, template = self.settings.get('calibration'), self.settings.get('display')
        line_ocr = lambda view: self.ocr.read_lines(view, 2)
        if calibration is not None:
            result = self.router.read_instrument(image, instrument='dial', calibration=calibration, threads=2)
        elif family in ('dial', 'photohelic'):
            result = self.guided.read(image, hint, line_ocr_fn=line_ocr, threads=2)
            result['instrument'] = 'dial'
            if result.get('value') is None and not result.get('dials') and hint.get('source') not in ('asset_id', 'asset_table', 'action_code', 'metadata_tags'):
                # an action name is a weaker statement than an asset record: let the photo decide
                other = self.router.read_instrument(image, template=template, threads=2, budget_seconds=CLASSICAL_BUDGET)
                if other.get('instrument') == 'display' and other.get('fields'):
                    result = other
        elif family == 'display':
            result = self.router.read_instrument(image, instrument='display', template=template, threads=2)
            result = self._keypad(image, hint, result)
        elif family in MODEL_ONLY:
            result = {'instrument': family, 'status': 'unreadable', 'value': None, 'unit': None, 'readings': [],
                      'confidence': 0.0, 'reasons': [], 'timings': {}}
        else:
            result = self.router.read_instrument(image, template=template, threads=2, budget_seconds=CLASSICAL_BUDGET)
        return result

    def _keypad(self, image, hint, result):
        """Drive keypad screens listed with speed (rpm) and frequency (Hz): the row-by-row keypad reader, whose
        values are confirmed by motor physics (1.6.2). Its result replaces the generic one when it is confirmed, or
        when the generic one is not accepted and the keypad reader found at least as many of the listed values."""
        specs = keypad_specs(hint)
        if not self.keypad.applies(specs):
            return result
        kp = self.keypad.read(image, specs, self.ocr, threads=2)
        if not kp or kp.get('error'):
            if kp:
                result.setdefault('reasons', []).append('Keypad reader skipped (%s)' % kp['error'][:80])
            return result
        listed = {str(s.get('unit') or '').lower() for s in specs}
        generic = [f for f in result.get('fields') or [] if str(f.get('unit') or '').lower() in listed]
        if kp['status'] == 'ok' or (result.get('status') != 'ok' and len(kp['fields']) >= len(generic)):
            kp['generic'] = {'status': result.get('status'),
                             'fields': [{k: f.get(k) for k in ('text', 'unit')} for f in result.get('fields') or []]}
            return kp
        result['keypad'] = {'status': kp['status'], 'fields': [{k: f.get(k) for k in ('text', 'unit', 'status')}
                                                               for f in kp['fields']]}
        return result

    def _row(self, result, hint, commissioned):
        if result.get('instrument') == 'none':
            return plain({'schema': SCHEMA, 'reader': 'asset_table', 'instrument': 'none',
                          'status': 'unreadable', 'value': None, 'candidate_value': None, 'unit': None,
                          'confidence': None, 'readings': [], 'readings_complete': False, 'reading_marks': [],
                          'marks_status': 'unavailable', 'marks_evidence': 'unavailable',
                          'annotation_status': 'unavailable', 'vlm_called': False,
                          'reasons': list(result.get('reasons') or []), 'timings': {},
                          'calibrated': False, 'calibration': None, 'physical_asset_id': None,
                          'identity_scope': 'capture',
                          'confidence_basis': 'heuristic_evidence_score_not_a_probability'})
        if result.get('dials'):
            return self._dials_row(result, commissioned)
        if result.get('instrument') in MODEL_ONLY:
            return plain({'schema': SCHEMA, 'reader': 'local_model', 'instrument': result['instrument'],
                          'status': 'unreadable', 'value': None, 'candidate_value': None, 'unit': None,
                          'confidence': None, 'readings': [], 'readings_complete': False, 'reading_marks': [],
                          'marks_status': 'unavailable', 'marks_evidence': 'unavailable',
                          'annotation_status': 'unavailable', 'vlm_called': False, 'reasons': [], 'timings': {},
                          'calibrated': False, 'calibration': None, 'physical_asset_id': None,
                          'identity_scope': 'capture',
                          'confidence_basis': 'heuristic_evidence_score_not_a_probability'})
        row = build_row(result, commissioned)
        if result.get('instrument') == 'dial' and row.get('readings'):
            # one pointer, one reading: a second printed scale is kept in the JSON, not shown as a second gauge
            for field in row['readings']:
                if field['role'] != 'primary':
                    field['display'] = False
        return row

    def _dials_row(self, result, commissioned):
        fields, marks = [], []
        for index, dial in enumerate(result['dials']):
            ok = dial.get('status') == 'ok' and _number(dial.get('value'))
            value = float(dial['value']) if _number(dial.get('value')) else None
            scale = ((dial.get('readings') or [{}])[0] or {}).get('scale') or {}
            fields.append({'field_id': 'gauge-%d' % (index + 1), 'label': dial.get('label') or 'Gauge %d' % (index + 1),
                           'role': 'primary' if index == 0 else 'secondary',
                           'value': value if ok else None, 'candidate_value': None if ok else value,
                           'unit': dial.get('unit'), 'status': dial.get('status') if value is not None else 'unreadable',
                           'method': 'interpolated', 'source': 'printed_scale', 'marks_evidence': 'measured_geometry',
                           'scale_span': (scale.get('max_number') - scale.get('min_number'))
                           if _number(scale.get('max_number')) and _number(scale.get('min_number')) else None,
                           'reasons': [str(r) for r in dial.get('reasons') or []], 'geometry': dial.get('geometry')})
        status = result.get('status', 'unreadable')
        first = fields[0] if fields else {}
        return plain({'schema': SCHEMA, 'reader': 'gauge_geometry', 'instrument': 'dial', 'status': status,
                      'value': first.get('value'), 'candidate_value': first.get('candidate_value'),
                      'unit': first.get('unit'), 'confidence': result.get('confidence'),
                      'confidence_basis': 'heuristic_evidence_score_not_a_probability', 'physical_asset_id': None,
                      'identity_scope': 'commissioned_action' if commissioned else 'capture',
                      'readings': fields, 'readings_complete': bool(fields) and all(f['status'] != 'unreadable' for f in fields),
                      'reading_marks': marks, 'marks_status': 'available' if fields else 'unavailable',
                      'marks_evidence': 'measured_geometry' if fields else 'unavailable',
                      'annotation_status': 'unavailable', 'vlm_called': False,
                      'reasons': [str(r) for r in result.get('reasons') or []], 'timings': dict(result.get('timings') or {}),
                      'calibrated': False, 'calibration': None, 'instruments_in_photo': len(fields)})

    # ------------------------------------------------------------------ model stage
    def _model_kind(self, row, result, hint):
        instrument = row.get('instrument')
        if instrument == 'none':
            return None
        if instrument == 'display':
            if row.get('status') == 'ok' and result.get('version') == 'keypad-1':
                return None             # speed and frequency confirmed by motor physics: nothing for the model to add
            return 'display'
        if instrument in MODEL_ONLY:
            return instrument
        if instrument == 'dial':
            if result.get('dials') or hint.get('family') == 'photohelic':
                return None
            return 'dial' if row.get('status') != 'ok' else None
        return 'scene'

    def _crop(self, image, row, result, kind):
        h, w = image.shape[:2]
        box = None
        geometry = result.get('geometry') or {}
        if kind == 'display' and geometry.get('display'):
            d = geometry['display']
            # generous: the classical screen region can stop short of the last row
            px, py = 0.25 * (d['x1'] - d['x0']), 0.50 * (d['y1'] - d['y0'])
            box = [d['x0'] - px, d['y0'] - py, d['x1'] + px, d['y1'] + py]
        elif kind == 'dial' and geometry.get('dial'):
            c = geometry['dial']
            box = [c['cx'] - 1.25 * c['r'], c['cy'] - 1.25 * c['r'], c['cx'] + 1.25 * c['r'], c['cy'] + 1.25 * c['r']]
        if box is None:
            box = [0, 0, w, h]
        x0, y0, x1, y1 = int(max(0, box[0])), int(max(0, box[1])), int(min(w, box[2])), int(min(h, box[3]))
        if x1 - x0 < 64 or y1 - y0 < 64:
            x0, y0, x1, y1 = 0, 0, w, h
        crop = image[y0:y1, x0:x1]
        from . import vlm as vlm_mod
        side = max(crop.shape[:2])
        if side > vlm_mod.IMAGE_SIDE:
            f = vlm_mod.IMAGE_SIDE / float(side)
            crop = self.cv2.resize(crop, (int(crop.shape[1] * f), int(crop.shape[0] * f)), interpolation=self.cv2.INTER_AREA)
        elif side < 700:
            f = min(3.0, 900.0 / side)
            crop = self.cv2.resize(crop, (int(crop.shape[1] * f), int(crop.shape[0] * f)), interpolation=self.cv2.INTER_CUBIC)
        ok, data = self.cv2.imencode('.jpg', crop, [int(self.cv2.IMWRITE_JPEG_QUALITY), 95])
        if not ok:
            raise RuntimeError('Crop could not be encoded')
        return data.tobytes(), [x0, y0, x1, y1]

    def _ask(self, image, row, result, hint, kind):
        from . import vlm as vlm_mod
        note = {'used': False, 'kind': kind, 'model': None, 'seconds': None, 'load_seconds': None, 'decision': None}
        if self.vlm is None:
            note['skipped'] = 'The local model is switched off'
            return None, note
        remaining = (self.deadline - time.monotonic()) if self.deadline else 300.0
        if remaining < 100:
            note['skipped'] = 'Not enough time left for the local model'
            return None, note
        started = time.monotonic()
        try:
            self.vlm.acquire(time.time() + min(240.0, remaining - 60.0))
            note['load_seconds'] = round(time.monotonic() - started, 1)
            jpeg, box = self._crop(image, row, result, kind)
            prompt = PROMPTS[kind]
            if kind == 'display':
                names = hint.get('quantities') or []
                prompt = prompt % (('The asset record mentions: %s.\n' % ', '.join(names)) if names else '')
            elif kind in ('rotameter', 'level') and hint.get('unit'):
                # a tube with two printed scales: say which one to read (1.4.1)
                prompt += '\nRead the scale marked %s (if the tube has two scales, use that one).' % hint['unit']
            budget = (self.deadline - time.monotonic() - 15.0) if self.deadline else 240.0
            try:
                answer, info = self.vlm.ask(jpeg, prompt, timeout=max(30.0, min(300.0, budget)))
            except vlm_mod.Unavailable as first:
                # one retry: the model is often stopped mid-answer when Spot's own services take memory
                left = (self.deadline - time.monotonic()) if self.deadline else 240.0
                if left < 100 or 'request failed' not in str(first):
                    raise
                note['retried'] = str(first)
                self.vlm.release()
                self.vlm.acquire(time.time() + min(180.0, left - 60.0), prefer='2b')
                budget = (self.deadline - time.monotonic() - 15.0) if self.deadline else 240.0
                answer, info = self.vlm.ask(jpeg, prompt, timeout=max(30.0, min(300.0, budget)))
            note.update(used=True, model=info['model'], seconds=info['seconds'], crop=box,
                        finish_reason=info.get('finish_reason'), answer=answer)
            return answer, note
        except vlm_mod.Unavailable as error:
            note['skipped'] = str(error)
            return None, note
        except Exception as error:      # the model is an aid: its failure never costs the classical result
            note['skipped'] = 'Local model fault: %s' % clean_error(error)
            return None, note

    # ------------------------------------------------------------------ fusion
    def _unit(self, text):
        if not isinstance(text, str) or not text.strip():
            return None
        known = self.display.unit_of(text, attached=True) or self.scale.canonical_unit(text)
        if known:
            return known
        raw = text.strip()
        # the model sometimes repeats the prompt's placeholder ("printed unit", "printed unit or empty") or a non-unit
        if 'unit' in raw.lower() or raw.lower() in _NOT_UNITS or len(raw) > 12:
            return None
        return raw

    def _shown_unit(self, m):
        """The unit to show for a model field: the canonical one, but PSIA/PSIG/BARG keep their gauge/absolute letter."""
        text = m.get('unit_text')
        if text and re.match(r'(?i)^(psi|bar)[ag]$', text.strip()):
            return text.strip()
        return m.get('unit') or text

    def ocr_digits(self, image, box):
        """Numbers OCR finds in the region the model looked at: {digits: quad in source pixels}."""
        x0, y0, x1, y1 = box
        crop = image[y0:y1, x0:x1]
        if crop.size == 0:
            return {}
        f = min(3.0, 1600.0 / max(crop.shape[:2]))
        if abs(f - 1.0) > 0.1:
            crop = self.cv2.resize(crop, None, fx=f, fy=f, interpolation=self.cv2.INTER_CUBIC if f > 1 else self.cv2.INTER_AREA)
        else:
            f = 1.0
        found = {}
        for line in self.ocr.read_lines(crop, 2) or []:
            quad = [[x0 + p[0] / f, y0 + p[1] / f] for p in line.get('box') or []]
            for token in re.findall(r'[-+\u2212]?\d[\d,]*(?:\.\d+)?', str(line.get('text', '')).replace(' ', '')):
                digits = _digits(token)
                if digits and digits not in found:
                    found[digits] = quad if len(quad) == 4 else None
        return found

    def fuse_display(self, row, result, answer, confirm=None):
        """Screen values: the model names and structures the fields, OCR confirms the digits.

        ``confirm`` is called only when the model lists a value the first OCR pass did not
        find; it returns the numbers a second OCR pass reads in the model's own crop."""
        seen = answer.get('readings') if isinstance(answer.get('readings'), list) else []
        model = []
        for item in seen[:8]:
            if not isinstance(item, dict):
                continue
            digits = _digits(item.get('value'))
            if digits is None:
                continue
            model.append({'label': str(item.get('label') or '').strip()[:40] or None, 'digits': digits,
                          'value': _to_float(item.get('value')), 'unit': self._unit(item.get('unit')),
                          'unit_text': (self._unit(item.get('unit')) and str(item.get('unit') or '').strip()[:12]) or None})
        classical = [dict(f) for f in (result.get('fields') or []) if _number(f.get('value'))]
        for f in classical:
            f['digits'] = _digits(f.get('text') if f.get('text') is not None else f.get('value'))
        used, fields, notes, second = set(), [], [], None
        for m in model:
            match = next((i for i, c in enumerate(classical) if i not in used and c['digits'] == m['digits']), None)
            field = {'label': m['label'], 'text': m['digits'], 'value': m['value'], 'unit': self._shown_unit(m), 'box': None}
            if match is not None:
                used.add(match)
                c = classical[match]
                field.update(box=c.get('box'), status='ok', method='ocr_and_model', text=c.get('text') or m['digits'])
                field['label'] = m['label'] or c.get('label')
                if c.get('unit') and m['unit'] and c['unit'] != m['unit']:
                    field.update(unit=c['unit'], status='needs_review')
                    notes.append('%s: OCR reads the unit as %s, the model as %s' % (field['label'] or m['digits'], c['unit'], m['unit']))
                else:
                    field['unit'] = c.get('unit') or self._shown_unit(m)
            else:
                if second is None and confirm is not None:
                    try:
                        second = confirm() or {}
                    except Exception:
                        second = {}
                if second and m['digits'] in second:
                    field.update(status='ok', method='ocr_and_model', box=second[m['digits']])
                else:
                    field.update(status='needs_review', method='model_only')
            fields.append(field)
        for i, c in enumerate(classical):
            if i not in used:
                fields.append({'label': c.get('label'), 'text': c.get('text'), 'value': c['value'], 'unit': c.get('unit'),
                               'box': c.get('box'), 'status': 'needs_review', 'method': 'ocr_only'})
        if not model:
            return row, 'model_listed_no_values'
        fields.sort(key=lambda f: (f['box'] is None, min(p[1] for p in f['box']) if f['box'] else 0))
        required = (result.get('template') or {}).get('missing')
        if fields and all(f['status'] == 'ok' for f in fields) and not required:
            status = 'ok'
        else:
            status = 'needs_review' if fields else 'unreadable'
        out = []
        for index, f in enumerate(fields):
            ok = f['status'] == 'ok' and status == 'ok'
            out.append({'field_id': 'field-%d' % (index + 1), 'label': f['label'] or 'Display value %d' % (index + 1),
                        'role': 'primary' if index == 0 else 'secondary',
                        'value': f['value'] if ok else None, 'candidate_value': None if ok else f['value'],
                        'unit': f['unit'], 'status': f['status'], 'method': f['method'], 'text': f['text'],
                        'source': 'display', 'box': f['box'],
                        'marks_evidence': 'recognised_text' if f['box'] else 'unavailable'})
        first = out[0]
        only_ocr = sum(1 for f in fields if f['method'] == 'ocr_only')
        only_model = sum(1 for f in fields if f['method'] == 'model_only')
        if only_model:
            notes.append('%d value(s) were read by the model only' % only_model)
        if only_ocr:
            notes.append('%d number(s) were found by OCR but not listed by the model' % only_ocr)
        if status == 'ok':
            notes.append('Every value was read identically by OCR and by the local model')
        row.update(status=status, readings=out, value=first['value'], candidate_value=first['candidate_value'],
                   unit=first['unit'], reader='hybrid_display', readings_complete=not required,
                   reasons=[r for r in row.get('reasons') or [] if 'unit' not in r.lower()] + notes)
        return row, 'fused'

    def fuse_dial(self, row, answer):
        """A pointer measured by geometry is accepted when the model independently reads the same value."""
        measured = row.get('candidate_value')
        guess, unit = _to_float(answer.get('value')), self._unit(answer.get('unit'))
        lo, hi = _to_float(answer.get('min')), _to_float(answer.get('max'))
        if measured is None:
            if guess is None:
                return row, 'model_gave_no_value'
            field = {'field_id': 'pointer-1', 'label': 'Pointer reading', 'role': 'primary', 'value': None,
                     'candidate_value': guess, 'unit': unit, 'status': 'needs_review', 'method': 'model_estimate',
                     'source': 'local_model', 'marks_evidence': 'unavailable'}
            row.update(status='needs_review', candidate_value=guess, unit=unit, readings=[field], reader='local_model',
                       reasons=list(row.get('reasons') or []) + ['No needle was measured; the value is the local model\'s estimate'])
            return row, 'model_estimate_for_review'
        span = row.get('scale_span')
        if not (_number(span) and span > 0) and lo is not None and hi is not None and hi > lo:
            span = hi - lo
        tolerance = 0.03 * span if _number(span) and span > 0 else max(0.03 * abs(measured), 1e-9)
        if guess is not None and abs(guess - measured) <= tolerance and (row.get('unit') is None or unit is None or unit == row['unit']):
            unit = row.get('unit') or unit
            row.update(status='ok', value=measured, candidate_value=None, unit=unit)
            for field in row.get('readings') or []:
                if field.get('role') == 'primary':
                    field.update(status='ok', value=measured, candidate_value=None, unit=unit)
            row['reasons'] = [r for r in row.get('reasons') or [] if 'Unit not established' not in r] + \
                ['The local model independently read %g, within %.3g of the measured needle' % (guess, tolerance)]
            return row, 'confirmed'
        if row.get('unit') is None and unit:
            row['unit'] = unit
            for field in row.get('readings') or []:
                if field.get('role') == 'primary' and field.get('unit') is None:
                    field['unit'] = unit
            row['reasons'] = list(row.get('reasons') or []) + ['Unit %s read by the local model' % unit]
        row['reasons'] = list(row.get('reasons') or []) + [
            'The local model read %s; the measured needle value is kept for review' % ('%g' % guess if guess is not None else 'no value')]
        return row, 'not_confirmed'

    def fuse_model_only(self, row, answer, kind):
        fields = []

        def add(label, text, value, unit=None):
            fields.append({'field_id': 'field-%d' % (len(fields) + 1), 'label': label, 'role': 'primary' if not fields else 'secondary',
                           'value': None, 'candidate_value': value, 'unit': unit, 'status': 'needs_review',
                           'method': 'model_estimate', 'text': text, 'source': 'local_model', 'marks_evidence': 'unavailable'})
        if kind == 'level':
            level = _to_float(answer.get('level_percent'))
            if answer.get('visible') is not False and level is not None and 0 <= level <= 100:
                add('Liquid level', '%g' % level, level, '%')
            if _to_float(answer.get('scale_value')) is not None:
                add('Scale at surface', _digits(answer['scale_value']), _to_float(answer['scale_value']), self._unit(answer.get('unit')))
        elif kind == 'tote':
            if isinstance(answer.get('present'), bool):
                add('Tote', 'Present' if answer['present'] else 'Not present', 1.0 if answer['present'] else 0.0)
        elif kind == 'rotameter':
            if _to_float(answer.get('value')) is not None:
                add('Flow', _digits(answer['value']), _to_float(answer['value']), self._unit(answer.get('unit')))
        elif kind == 'lamp':
            for lamp in (answer.get('lamps') if isinstance(answer.get('lamps'), list) else [])[:6]:
                if isinstance(lamp, dict) and isinstance(lamp.get('on'), bool):
                    name = ' '.join(str(lamp.get(k) or '') for k in ('label', 'color')).strip() or 'Lamp'
                    add(name[:40], 'ON' if lamp['on'] else 'OFF', 1.0 if lamp['on'] else 0.0)
        else:
            for item in (answer.get('readings') if isinstance(answer.get('readings'), list) else [])[:6]:
                if isinstance(item, dict) and _to_float(item.get('value')) is not None:
                    add(str(item.get('label') or 'Reading')[:40], _digits(item['value']), _to_float(item['value']), self._unit(item.get('unit')))
        if not fields:
            return row, 'model_gave_no_value'
        row.update(status='needs_review', readings=fields, candidate_value=fields[0]['candidate_value'], unit=fields[0]['unit'],
                   reader='local_model', reasons=list(row.get('reasons') or []) + [
                       'Estimated by the local model only; no second reader exists for this instrument type'])
        return row, 'model_estimate_for_review'

    # ------------------------------------------------------------------ card
    def _card(self, row, result, hint, capture, seconds, model_note):
        context = capture.get('context') or {}
        span_of = lambda f: f.get('scale_span') or row.get('scale_span')
        fields, dial_marks, boxes = [], [], []
        shown = [f for f in row.get('readings') or [] if f.get('display', True)]
        for index, f in enumerate(shown):
            value = f.get('value') if f.get('value') is not None else f.get('candidate_value')
            text = f.get('text') if f.get('text') not in (None, '') else self.card.format_value(value, span_of(f))
            fields.append({'label': f.get('label'), 'text': text, 'unit': f.get('unit'), 'status': f.get('status')})
            if f.get('geometry'):
                dial_marks.append({'geometry': f['geometry'], 'status': f.get('status'), 'index': index + 1})
            if f.get('box'):
                boxes.append({'quad': f['box'], 'status': f.get('status'), 'index': index + 1})
        geometry = result.get('geometry') or {}
        if row.get('instrument') == 'display' and not boxes:
            # classical-only display result: the boxes of the numbers OCR found, in the same order as the fields
            found = [f for f in (result.get('fields') or []) if f.get('box') and _number(f.get('value'))]
            if len(found) == len(shown):
                boxes = [{'quad': f['box'], 'status': s.get('status'), 'index': i + 1} for i, (f, s) in enumerate(zip(found, shown))]
        if row.get('instrument') == 'dial' and not dial_marks and geometry.get('dial') and result.get('instrument'):
            dial_marks.append({'geometry': geometry, 'status': row.get('status'), 'index': 1})
        region = geometry.get('display')
        marks = {'dials': dial_marks, 'boxes': boxes,
                 'region': [region['x0'], region['y0'], region['x1'], region['y1']] if region and row.get('instrument') == 'display' else None}
        family = row.get('instrument') if row.get('instrument') in FAMILY_NAMES else None
        if hint.get('family') == 'photohelic':
            family = 'photohelic'
        instrument = FAMILY_NAMES.get(family, 'Instrument')
        if row.get('instruments_in_photo', 1) > 1:
            instrument = '%d analog gauges' % row['instruments_in_photo']
        if hint.get('hi') is not None and family in ('dial', 'photohelic'):
            unit = (' ' + hint['unit']) if hint.get('unit') else ''
            instrument += (' · %g–%g%s' % (hint['lo'], hint['hi'], unit) if hint.get('lo') is not None
                           else ' · scale to %g%s' % (hint['hi'], unit))
        method = {'gauge_geometry': 'Needle geometry + OCR', 'display_text': 'OCR', 'hybrid_display': 'OCR + local model',
                  'local_model': 'Local model'}.get(row.get('reader'), 'Classical vision')
        if model_note.get('used'):
            if 'model' not in method.lower():
                method += ' + local model check'
            method += ' (%s)' % model_note['model']
        timing = '%.1f s' % seconds
        if model_note.get('used'):
            timing += '  (model %.0f s)' % ((model_note.get('seconds') or 0) + (model_note.get('load_seconds') or 0))
        details = [('Asset', context.get('asset_id')), ('Instrument', instrument), ('Method', method),
                   ('Inference', timing), ('Captured', _when(capture.get('timestamp'))),
                   ('Mission', _mission(context.get('group_name')))]
        notes = [n for n in (row.get('reasons') or []) if n and 'single printed unit' not in n][:3]
        if model_note.get('skipped') and row.get('status') != 'ok':
            notes = notes[:2] + ['Model check skipped: %s' % model_note['skipped']]   # the first note is the most important
        footer = 'VLM_Spot_Inspector %s  ·  read on the robot  ·  original photo unchanged  ·  job %s' % (
            VERSION, str(capture.get('capture_id') or '')[:12])
        return {'title': capture.get('action_name') or 'Inspection', 'status': row.get('status'), 'fields': fields,
                'details': details, 'notes': notes, 'footer': footer, 'marks': marks}

    # ------------------------------------------------------------------ entry
    def inspect(self, capture, outdir, deadline_seconds=None):
        started = time.monotonic()
        deadline_seconds = deadline_seconds or getattr(self, 'budget', None) or self.settings.get('budget_seconds')
        self.deadline = started + float(deadline_seconds) if deadline_seconds else None
        output = Path(outdir)
        output.mkdir(parents=True, exist_ok=True)
        raw = confined(self.root, capture['image']).read_bytes()
        context = capture.get('context') or {}
        hint = self._hint(context, capture)
        image = None
        if len(raw) <= MAX_IMAGE_BYTES:
            image = self.cv2.imdecode(self.np.frombuffer(raw, dtype=self.np.uint8), self.cv2.IMREAD_COLOR)
            if image is not None and image.shape[0] * image.shape[1] > MAX_IMAGE_PIXELS:
                image = None
        commissioned = bool(self.settings.get('calibration') is not None or self.settings.get('display')
                            or self.settings.get('instrument'))
        fault = None
        if image is None:
            result = {'status': 'unreadable', 'value': None, 'unit': None, 'readings': [], 'confidence': 0.0,
                      'reasons': ['Capture is not a decodable image within the size limits'], 'timings': {}}
        elif hint.get('family') == 'none':
            # the asset table says this stop photographs no instrument: nothing is read and the model is not started
            if hint.get('source') == 'companion':
                why = 'a %s inspection by another extension at this stop' % (
                    'thermal' if any('ir' in c.lower() or 'thermal' in c.lower() for c in hint.get('companions') or [])
                    else 'acoustic')
            elif hint.get('source') == 'asset_table':
                why = 'asset table' + (': ' + hint['table_note'] if hint.get('table_note') else '')
            else:
                why = ('the inspection name marks an acoustic stop' if self.hints._ISA_AI.search(capture.get('action_name') or '')
                       else 'the inspection name marks a thermal-camera stop')
            result = {'instrument': 'none', 'status': 'unreadable', 'value': None, 'unit': None, 'readings': [],
                      'confidence': 0.0, 'timings': {}, 'reasons': ['No instrument at this inspection (%s)' % why]}
        else:
            try:
                result = self._classical(image, hint)
            except Exception as error:     # one bad photo must still reach Orbit with a plain reason
                fault = {'error': clean_error(error), 'trace': traceback.format_exc()[-1500:]}
                result = {'instrument': hint.get('family') if hint.get('family') in ('dial', 'display') else None,
                          'status': 'unreadable', 'value': None, 'unit': None, 'readings': [], 'confidence': 0.0,
                          'reasons': ['The classical reader stopped on this photo (%s)' % type(error).__name__], 'timings': {}}
        row = self._row(result, hint, commissioned)
        scale = ((result.get('readings') or [{}])[0] or {}).get('scale') or {}
        if _number(scale.get('min_number')) and _number(scale.get('max_number')):
            row['scale_span'] = float(scale['max_number'] - scale['min_number'])
        elif hint.get('lo') is not None and hint.get('hi') is not None:
            row['scale_span'] = float(hint['hi'] - hint['lo'])
        classical_seconds = time.monotonic() - started
        model_note = {'used': False}
        kind = None if image is None else self._model_kind(row, result, hint)
        if kind:
            answer, model_note = self._ask(image, row, result, hint, kind)
            if answer is not None:
                try:
                    if kind == 'display':
                        row, decision = self.fuse_display(row, result, answer,
                                                          confirm=lambda: self.ocr_digits(image, model_note['crop']))
                    elif kind == 'dial':
                        row, decision = self.fuse_dial(row, answer)
                    else:
                        row, decision = self.fuse_model_only(row, answer, kind)
                    model_note['decision'] = decision
                except Exception as error:
                    model_note['decision'] = 'fusion_fault: %s' % clean_error(error)
            row['vlm_called'] = bool(model_note.get('used'))
        try:
            check_display_fields(row, hint)
            drop_stray_numbers(row)
        except Exception as error:      # tidying must never cost the reading
            row.setdefault('reasons', []).append('Display check skipped (%s)' % type(error).__name__)
        try:
            check_expected(row, hint)
        except Exception as error:
            row.setdefault('reasons', []).append('Range check skipped (%s)' % type(error).__name__)
        for problem in hint.get('tag_problems') or []:
            row.setdefault('reasons', []).append('Metadata tag ignored: %s' % problem)
        mismatch = family_mismatch(hint, row)
        if mismatch:
            withhold(row, mismatch)
        if row.get('status') == 'ok' and row.get('instrument') == 'display' and _drive(context, capture):
            units = {str(f.get('unit') or '').strip().lower() for f in row.get('readings') or [] if f.get('status') == 'ok'}
            if not units & {'rpm', 'hz', 'a'}:
                demote(row, 'A drive keypad shows speed, frequency or current; none of them was read (check the framing)')
        if row.get('status') == 'ok' and row.get('instrument') == 'dial':
            shown = [f for f in row.get('readings') or [] if f.get('display', True) and f.get('status') == 'ok']
            if (shown and not all(f.get('unit') for f in shown)) or (not shown and not row.get('unit')):
                # a bare number is not a reading the data platform can use; the asset table supplies the unit
                demote(row, 'No unit was found on the dial and the asset record gives none (add it to the asset table)')
        # numbers a person can trust: no fourteen-decimal values
        span = row.get('scale_span')
        for field in row.get('readings') or []:
            for key in ('value', 'candidate_value'):
                if _number(field.get(key)) and row.get('instrument') == 'dial':
                    field[key] = self.card.round_value(field[key], field.get('scale_span') or span)
        for key in ('value', 'candidate_value'):
            if _number(row.get(key)) and row.get('instrument') == 'dial':
                row[key] = self.card.round_value(row[key], span)
        total = time.monotonic() - started
        row.update(schema=SCHEMA, source_sha256=_sha(raw), gauge_selector=self.settings.get('selector'),
                   asset={'asset_id': context.get('asset_id'), 'hint': {k: v for k, v in hint.items() if k != 'text'}},
                   model=model_note, reader_fault=fault)
        row.setdefault('timings', {}).update(total_seconds=round(total, 2), classical_seconds=round(classical_seconds, 2),
                                             model_seconds=model_note.get('seconds'), model_load_seconds=model_note.get('load_seconds'))
        if image is not None:
            try:
                view = self._card(row, result, hint, capture, total, model_note)
                data = self.card.encode(self.card.render(image, view))
                marked = output / 'gauge-reading.jpg'
                atomic_bytes(marked, data)
                row['marked_image'] = str(marked.relative_to(self.root))
                row['marked_image_sha256'] = _sha(data)
                row['annotation_status'] = 'available'
                row['card'] = {k: view[k] for k in ('title', 'status', 'fields', 'details', 'notes')}
            except Exception as error:
                row['annotation_status'] = 'unavailable'
                row.setdefault('reasons', []).append('Result card could not be drawn (%s)' % type(error).__name__)
        for field in row.get('readings') or []:
            field.pop('geometry', None)
        row['reader_provenance'] = self.identity
        row = plain(row)
        atomic_json(output / 'gauge-reading.json', row)
        return row

    def close(self):
        if self.vlm is not None:
            try:
                self.vlm.release()
            except Exception:
                pass


def _when(stamp):
    if not isinstance(stamp, str) or len(stamp) < 19:
        return None
    return stamp[:19].replace('T', ' ') + ' UTC'


def _mission(group):
    """'2026-11-19T185619Z_OC19FinalPilotTest' -> 'OC19FinalPilotTest'."""
    if not isinstance(group, str) or not group:
        return None
    m = re.match(r'^\d{4}-\d{2}-\d{2}T\d{6}Z_(.+)$', group)
    return m.group(1) if m else group
