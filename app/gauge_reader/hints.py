"""What the mission itself says about an inspection point.

Orbit stores an ``asset_id`` with every inspection action, and the fleet names
its points with a code such as ``GRE_ASH_0-160`` (use case, maker, scale) or
``2GRE_ASH_0-200`` (two gauges in the photo). This module turns that text into
reading hints: which kind of instrument to expect, how many, the printed scale
range and the unit. Hints never contain a reading; they only say what to look for.
"""
import json
import re
from pathlib import Path

_CATALOG = None

FAMILY = {'GRE': 'dial', 'OCR': 'display', 'TLR': 'level', 'CD': 'tote', 'CV': 'scene', 'VE': 'other'}
_CODE = re.compile(r'(?<![A-Z0-9])(\d)?(GRE|OCR|TLR|CD|CV|VE)_([A-Z0-9]+)_([^\s|]+)', re.I)
_RANGE = re.compile(r'^(-?\d+(?:\.\d+)?)-(-?\d+(?:\.\d+)?)([A-Z]?)$', re.I)
_NUM = r'(\d+(?:\.\d+)?)'
_UNIT_WORDS = [(r'PSIG?', 'psi'), (r'KPA', 'kPa'), (r'MPA', 'MPa'), (r'MBAR', 'mbar'), (r'BAR', 'bar'),
               (r'IN\.?H2O|INWC|"H2O|INCHES?OFWATER', 'inH2O'), (r'INHG', 'inHg'), (r'GPM', 'GPM'),
               (r'DEG\.?F|°F|F', '°F'), (r'DEG\.?C|°C|C', '°C')]
_DISPLAY_WORDS = ('DIGITAL', 'DISPLAY', 'HYGROPRO', 'HUGPRO', 'HYGRO', 'VFD', 'KEYPAD', 'HMI', 'SCREEN', 'LCD',
                  'READOUT', 'TRANSMITTER', 'ANALYZER', 'ANALYSER', 'AIRFLOW', 'CONTROLLER', 'METER')
_DIAL_WORDS = ('GAUGE', 'GAGE', 'DIAL', 'ASHCROFT', 'WIKA', 'WISE', 'NOSHOK', 'THERMOMETER', 'MANOMETER', 'WINTERS')
_PHOTOHELIC_WORDS = ('PHOTOHELIC', 'MAGNEHELIC', 'PIVFN')
_LEVEL_WORDS = ('LEVEL', 'TANK', 'SIGHTGLASS', 'SIGHT GLASS')
_TOTE_WORDS = ('TOTE', 'DRUM', 'CONTAINER')
# fleet action names carry the use case in the tag: F28-OCRVFN154-..., F28-PIVFN158-..., FB1A-CDFB1A-...
_ACTION_TAGS = [(r'(?<![A-Z])OCR[A-Z]{2,}', 'display'), (r'(?<![A-Z])PIVFN', 'photohelic'),
                (r'(?<![A-Z])CD[A-Z0-9]{2,}', 'tote'), (r'(?<![A-Z])TLR[A-Z]{2,}', 'level'),
                (r'(?<![A-Z])GRE[A-Z]{2,}', 'dial')]
# Inspection names at the sites follow instrument-tag letters (ISA style) after the area prefix:
# OCPB1A-PI242-7-10RA (pressure indicator), OCPB1A-TI420-4-70RB (thermal-camera stop: 338 of 344 carry a thermal
# image, the PTZ photo shows a motor or cabinet), OCPB1A-OCR242-4-30RA (display), FB1A-FI243-3-40RA (flow),
# OCPB1A-LI241-1-10-42RA (level), F28-CGL113-RA.CHEMGUARD (gas monitor screen), FB1A-PI37%HCL-CDM-1RA (CDM gauge).
# Measured on 762 PTZ inspections of 33 missions (2026-11-22 exports).
_ISA_TAGS = [(r'(?:^|-)PI(?!VFN)(?=\d|[A-Z0-9%]*-CDM)', 'dial'), (r'(?:^|-)TI(?=\d)', 'none'),
             (r'(?:^|-)AI(?=\d)', 'none'),   # acoustic-imager stop (OC19-2 OFA, 2026-12-10)
             (r'(?:^|-)OCR(?=\d)', 'display'), (r'(?:^|-)FI(?=\d)', 'rotameter'), (r'(?:^|-)LI(?=\d)', 'level'),
             (r'(?:^|-)CG[ALF](?=\d)', 'display'), (r'\bLIGHTS? STATUS\b', 'lamp')]
_ISA_AI = re.compile(r'(?:^|-)AI(?=\d)')
NOT_INSPECTIONS = re.compile(r'^(interrupt mission|resume mission|waiting-for-entities|mission (start|end|paused))', re.I)
BODY_CAMERAS = ('frontleft_fisheye_image', 'frontright_fisheye_image', 'left_fisheye_image', 'right_fisheye_image',
                'back_fisheye_image', 'hand_color_image')
# Instrument photos come from the Spot CAM PTZ. Every other image channel belongs to another extension or camera
# (acoustic imager 'Acoustic-streaming-service_Soundsurface' / 'Acoustic_measurements', thermal 'spot-cam-ir-raw',
# 'thermal-inspection_...'): 1.6.4 read those as displays (OC19-2 OFA missions of 2026-12-10, 2 images per acoustic
# stop, 60-140 s each on a busy Core I/O). 1.6.5 reads only these channels.
INSTRUMENT_CHANNELS = ('spot-cam-ptz',)


def catalog():
    global _CATALOG
    if _CATALOG is None:
        path = Path(__file__).with_name('catalog.json')
        _CATALOG = json.loads(path.read_text(encoding='utf-8'))['cases'] if path.is_file() else {}
    return _CATALOG


def _empty(text=None):
    return {'family': None, 'count': None, 'lo': None, 'hi': None, 'unit': None, 'code': None, 'make': None,
            'model': None, 'source': None, 'text': text}


def _from_code(text):
    m = _CODE.search(text or '')
    if not m:
        return None
    count, use, make, diff = m.group(1), m.group(2).upper(), m.group(3).upper(), m.group(4)
    out = _empty(text)
    code = '%s%s_%s_%s' % (count or '', use, make, diff)
    out.update(family=FAMILY[use], count=int(count) if count else 1, code=code, make=make)
    known = catalog().get(code) or catalog().get('%s_%s_%s' % (use, make, diff)) or {}
    if use == 'GRE':
        r = _RANGE.match(diff)
        if r:
            out['lo'], out['hi'] = float(r.group(1)), float(r.group(2))
        out['unit'] = known.get('unit')
        if make == 'DWY':
            out['family'] = 'photohelic'
            out['unit'] = out['unit'] or 'inH2O'
    elif use == 'OCR':
        out['model'] = diff
    elif use == 'TLR' and make == 'FLT':
        out['family'] = 'rotameter'
    elif use == 'CV':
        out['family'] = 'lamp' if 'LGHT' in diff.upper() or 'LIGHT' in diff.upper() else 'scene'
    return out


def _from_words(text):
    """Free text such as ASHCROFT2_200PSI or HYGROPRO_DIGITALREADER_TEMPERATURE_PRESSURE."""
    if not text:
        return None
    up = text.upper()
    flat = re.sub(r'[\s_.\-]+', ' ', up)
    out = _empty(text)
    # THERMOMETER / MANOMETER are dials even though they contain METER (a display word)
    up_display = re.sub(r'THERMOMETER|MANOMETER', ' ', up)
    if any(w in up for w in _PHOTOHELIC_WORDS):
        out['family'] = 'photohelic'
    elif any(w in up_display for w in _DISPLAY_WORDS):
        out['family'] = 'display'
    elif any(w in up for w in _DIAL_WORDS):
        out['family'] = 'dial'
    elif any(w in flat for w in _TOTE_WORDS):
        out['family'] = 'tote'
    elif any(w in flat for w in _LEVEL_WORDS):
        out['family'] = 'level'
    # "0-200PSI", "200PSI", "550F": a scale written with its unit
    for pattern, unit in _UNIT_WORDS:
        m = re.search(r'(?<![A-Z0-9.])(?:(-?\d+(?:\.\d+)?)\s*(?:-|TO)\s*)?' + _NUM + r'\s*(' + pattern + r')(?![A-Z0-9])', up)
        # Plant equipment tags end in things like "-20C", "-2C-40", "-01C" (train/position letters, not °C).
        # A bare one-letter unit (F or C) is only believed with a full rising range such as "0-550F",
        # or when the text names a gauge ("ASHCROFT_550F"); plant tags never do.
        if m and len(m.group(3)) == 1:
            ranged = m.group(1) is not None and float(m.group(1)) < float(m.group(2))
            if not ranged and not any(w in up for w in _DIAL_WORDS):
                m = None
        if m:
            out['hi'], out['unit'] = float(m.group(2)), unit
            if m.group(1) is not None:
                out['lo'] = float(m.group(1))
            if out['family'] is None:
                out['family'] = 'dial'
            break
    # "ASHCROFT2": a count glued to the maker's name; "2 GAUGES"
    m = re.search(r'(?:ASHCROFT|WIKA|WISE|GAUGES?|GAGES?|DIALS?)(\d)(?!\d)', up) or \
        re.search(r'(?<!\d)(\d)\s*(?:X\s*)?(?:GAUGES|GAGES|DIALS)', up)
    if m and out['family'] in (None, 'dial') and 2 <= int(m.group(1)) <= 4:
        out['count'] = int(m.group(1))
        out['family'] = 'dial'
    if out['family'] is None:
        return None
    if out['count'] is None:
        out['count'] = 1
    for w in ('TEMPERATURE', 'PRESSURE', 'DEW', 'FLOW', 'HUMIDITY', 'SPEED', 'FREQUENCY', 'CURRENT', 'PH'):
        if w in flat.split() or w in up:
            out.setdefault('quantities', []).append(w.lower())
    return out


def _from_action(name):
    if not name:
        return None
    up = name.upper()
    for pattern, family in _ACTION_TAGS:
        if re.search(pattern, up):
            out = _empty(name)
            out.update(family=family, count=1)
            return out
    return _from_words(name)


def _from_isa(name):
    """Instrument type from the tag letters of an inspection name, or None."""
    if not isinstance(name, str) or not name.strip():
        return None
    up = name.upper()
    for pattern, family in _ISA_TAGS:
        if re.search(pattern, up):
            out = _empty(name)
            out.update(family=family, count=1, source='action_code')
            return out
    return None


def parse(asset_id=None, action_name=None, custom=None):
    """Hints for one inspection.

    An instrument code in the Asset ID (GRE_ASH_0-160, ASHCROFT_0-200PSI) wins. Next come the instrument-tag
    letters of the inspection name (PI, TI, OCR ...): they say what the stop photographs, while a plant
    equipment tag in the Asset ID (OC33-VFD111-1-00) names the machine, which may be photographed thermally.
    """
    isa = _from_isa(action_name)
    found = _hints_before_isa(asset_id, action_name, custom)
    if isa is None:
        return found
    if found.get('source') in ('asset_id', 'custom_metadata') and found.get('code'):
        return found                                     # a fleet instrument code is the strongest statement
    if found.get('source') in ('asset_id', 'custom_metadata') and (found.get('unit') or found.get('hi') is not None):
        if found.get('family') in (isa['family'], None) or isa['family'] == 'dial' and found.get('family') == 'photohelic':
            return found                                 # instrument-style Asset ID that agrees with the tag letters
    if found.get('family') == 'photohelic' and isa['family'] == 'dial':
        return found
    return isa


def _hints_before_isa(asset_id=None, action_name=None, custom=None):
    """Hints for one inspection. The asset id wins; the action name fills what it leaves open."""
    texts = [('asset_id', asset_id)]
    for item in custom or []:
        if isinstance(item, dict):
            texts.append(('custom_metadata', ' '.join(str(v) for v in item.values() if isinstance(v, (str, int, float)))))
        elif isinstance(item, str):
            texts.append(('custom_metadata', item))
    best = None
    for source, text in texts:
        if not isinstance(text, str) or not text.strip():
            continue
        found = _from_code(text) or _from_words(text)
        if found:
            found['source'] = source
            best = found
            break
    by_name = None
    if isinstance(action_name, str) and action_name.strip():
        by_name = _from_code(action_name) or _from_action(action_name)
        if by_name:
            by_name['source'] = 'action_name'
    if best is None:
        return by_name or _empty(asset_id or action_name)
    if by_name:
        for key in ('lo', 'hi', 'unit', 'code', 'make', 'model'):
            if best.get(key) is None and by_name.get(key) is not None and by_name['family'] == best['family']:
                best[key] = by_name[key]
    return best


def is_inspection(action_name, channel):
    """False for the body-camera snapshots the mission stores when it pauses, resumes or waits, and for any image
    that is not from an instrument camera (INSTRUMENT_CHANNELS): acoustic, thermal and other extensions' images."""
    if isinstance(action_name, str) and NOT_INSPECTIONS.match(action_name.strip()):
        return False
    if isinstance(channel, str) and channel.strip():
        return channel.strip().lower() in INSTRUMENT_CHANNELS
    return True


def typed_scale(hint):
    """(lo, hi, unit) when the hint states both ends of a dial scale, else None."""
    if hint and hint.get('family') in ('dial', 'photohelic') and hint.get('lo') is not None and hint.get('hi') is not None \
            and hint['hi'] > hint['lo']:
        return float(hint['lo']), float(hint['hi']), hint.get('unit')
    return None
