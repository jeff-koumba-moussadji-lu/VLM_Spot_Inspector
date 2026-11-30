"""The asset table: what instrument each inspection photographs, written once by a person.

Orbit's Asset IDs at most sites are plant equipment tags (OCBC1-AFD111-1-00, OC33-PMP111-4-00) that say
nothing about the instrument in the photo. This table fills that gap. It lives on the Core I/O at
``<data>/config/assets.csv`` and is re-read whenever the file changes (no restart needed).

Columns (a header row is required; extra columns are ignored; Excel's UTF-8 CSV is fine):

  asset_id_or_action  the inspection's Asset ID, or its action name when the mission has no Asset ID.
                      A name ending in * covers every inspection whose name starts with it
                      (Temp_ashcroft_* = Temp_ashcroft_01 ... Temp_ashcroft_27). An exact name wins over a pattern,
                      and a longer pattern over a shorter one (1.4.0).
  instrument          dial | display | photohelic | level | tote | rotameter | lamp | scene | none
                      "none" = this inspection photographs no instrument (a motor, a cabinet, a thermal stop):
                      the photo is not read and never gets a reading
  count               number of gauges in the photo (dials only; empty = 1)
  low, high           printed scale range (dials only), e.g. 0 and 200
  unit                unit of the scale or display, e.g. psi, bar, °F, kgf/cm²
  quantities          for displays, the values the screen shows, e.g. speed;frequency;current
  fields              optional (1.4.0): the values to report, separated by | , each as name:unit or
                      name:unit:low:high, e.g. Dew Point:°C:-110:20 | Pressure:psig:0:200. Only these go to
                      Orbit Key Results for a display; their units are used as written; a value outside
                      low-high is never READ (a lost minus sign or decimal point is restored, as REVIEW).
                      name:unit:low:high:below=0 reports a pointer below the printed start as 0 (1.4.1);
                      name:unit:low:high:decimals=1 takes the screen's digits and puts the point (1.4.2);
                      name:unit:low:high:other=0.0353 converts a value read on a second printed scale (1.4.2)
  note                free text, kept for the person reading the table

The same words work as Orbit metadata tags on the inspection (1.4.0), one tag each:
  type=dial   range=0-200   unit=psi   count=2   field=Dew Point:°C:-110:20
Tags win over the table, the table over the Asset ID text, the Asset ID over the inspection name; with none
of them the photo alone decides, as before. A tag or row that cannot be understood is ignored, never fatal.

The table only says what to look for. It never contains a reading.
"""
import csv
import io
import os
import re
from pathlib import Path

INSTRUMENTS = ('dial', 'display', 'photohelic', 'level', 'tote', 'rotameter', 'lamp', 'scene', 'none')
COLUMNS = ('asset_id_or_action', 'instrument', 'count', 'low', 'high', 'unit', 'quantities', 'fields', 'note')
QUANTITIES = ('temperature', 'pressure', 'dew', 'humidity', 'flow', 'speed', 'frequency', 'current', 'voltage',
              'power', 'level', 'ph')
_ALIASES = {'gauge': 'dial', 'analog': 'dial', 'analog gauge': 'dial', 'thermometer': 'dial', 'keypad': 'display',
            'vfd': 'display', 'screen': 'display', 'digital': 'display', 'hmi': 'display', 'magnehelic': 'photohelic',
            'no instrument': 'none', 'no': 'none', 'skip': 'none', 'n/a': 'none', 'na': 'none', 'tank': 'level',
            'flowmeter': 'rotameter', 'flow meter': 'rotameter', 'lamps': 'lamp', 'lights': 'lamp', 'light': 'lamp'}


def key(text):
    """Asset IDs and action names are matched without case and surrounding spaces."""
    return re.sub(r'\s+', ' ', str(text or '')).strip().upper()


def _number(text):
    text = str(text or '').strip().replace(',', '.')
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        raise ValueError('not a number: %r' % text)


def parse_rows(text):
    """(entries by key, list of problems). One bad row never stops the others."""
    entries, problems = {}, []
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return entries, ['The table is empty']
    fields = {f.strip().lower(): f for f in reader.fieldnames if f}
    if 'asset_id_or_action' not in fields or 'instrument' not in fields:
        return entries, ['The header must have the columns asset_id_or_action and instrument']
    for line, raw in enumerate(reader, start=2):
        row = {name: (raw.get(fields[name]) or '').strip() if name in fields else '' for name in COLUMNS}
        if not row['asset_id_or_action'] and not row['instrument']:
            continue
        if not row['asset_id_or_action']:
            problems.append('Row %d: no asset_id_or_action' % line)
            continue
        instrument = _ALIASES.get(row['instrument'].lower(), row['instrument'].lower())
        if instrument in ('', 'unknown', '?'):
            continue                      # not decided yet: the reader works as without the table
        if instrument not in INSTRUMENTS:
            problems.append('Row %d (%s): unknown instrument %r' % (line, row['asset_id_or_action'], row['instrument']))
            continue
        try:
            count = int(_number(row['count']) or 1)
            low, high = _number(row['low']), _number(row['high'])
        except ValueError as error:
            problems.append('Row %d (%s): %s' % (line, row['asset_id_or_action'], error))
            continue
        if low is not None and high is not None and high <= low:
            problems.append('Row %d (%s): high must be above low' % (line, row['asset_id_or_action']))
            continue
        quantities = [q for q in re.split(r'[;,/ ]+', row['quantities'].lower()) if q]
        unknown = [q for q in quantities if q not in QUANTITIES]
        if unknown:
            problems.append('Row %d (%s): unknown quantities %s (known: %s)' % (
                line, row['asset_id_or_action'], ', '.join(unknown), ', '.join(QUANTITIES)))
            quantities = [q for q in quantities if q in QUANTITIES]
        try:
            wanted = parse_fields(row['fields'])
        except ValueError as error:
            problems.append('Row %d (%s): fields: %s' % (line, row['asset_id_or_action'], error))
            wanted = []
        for f in wanted:
            q = quantity_of(f['name'])
            if q and q not in quantities:
                quantities.append(q)
        k = key(row['asset_id_or_action'])
        if k in entries:
            problems.append('Row %d: %s appears twice; the later row is used' % (line, row['asset_id_or_action']))
        entries[k] = {'instrument': instrument, 'count': max(1, min(count, 4)), 'lo': low, 'hi': high,
                      'unit': row['unit'] or None, 'quantities': quantities, 'fields': wanted,
                      'note': row['note'] or None, 'name': row['asset_id_or_action'], 'line': line}
    return entries, problems


_QUANTITY_OF = (('dew', 'dew'), ('temp', 'temperature'), ('press', 'pressure'), ('hum', 'humidity'),
                ('flow', 'flow'), ('speed', 'speed'), ('freq', 'frequency'), ('curr', 'current'), ('amp', 'current'),
                ('volt', 'voltage'), ('power', 'power'), ('level', 'level'))


def quantity_of(name):
    text = str(name or '').strip().lower()
    for start, quantity in _QUANTITY_OF:
        if text.startswith(start) or (' ' + start) in text:
            return quantity
    return None


def parse_fields(text):
    """'Dew Point:°C:-110:20 | Pressure:psig' -> [{'name', 'unit', 'lo', 'hi'}]. Raises ValueError on a bad number."""
    out = []
    for part in re.split(r'[|]', str(text or '')):
        bits = [b.strip() for b in part.split(':')]
        if not bits or not bits[0]:
            continue
        lo = _number(bits[2]) if len(bits) > 2 else None
        hi = _number(bits[3]) if len(bits) > 3 else None
        if lo is not None and hi is not None and hi <= lo:
            raise ValueError('%s: high must be above low' % bits[0])
        item = {'name': bits[0][:40], 'unit': (bits[1] if len(bits) > 1 and bits[1] else None), 'lo': lo, 'hi': hi}
        for extra in bits[4:]:
            name, _, value = extra.partition('=')
            if name.strip().lower() == 'below' and lo is not None:
                item['below'] = _number(value)       # a pointer below the printed start is reported as this (1.4.1)
            elif name.strip().lower() == 'other' and _number(value):
                item['other'] = _number(value)        # factor from a second printed scale to this unit (1.4.2)
            elif name.strip().lower() == 'decimals' and _number(value) is not None:
                item['decimals'] = max(0, min(int(_number(value)), 4))   # digits on the screen, point from here (1.4.2)
        out.append(item)
    return out[:12]


_RANGE = re.compile(r'^\s*(-?\d+(?:[.,]\d+)?)\s*(?:-|to|…|\.\.)\s*(-?\d+(?:[.,]\d+)?)\s*$', re.I)


def tags_hint(custom):
    """A hint from Orbit metadata tags written as key=value (type=dial, range=0-200, unit=psi, count=2,
    field=Dew Point:°C:-110:20). None when no such tag is present. Bad tags are listed in 'tag_problems'."""
    out, problems, seen = {}, [], False
    for item in custom or []:
        if not isinstance(item, str) or '=' not in item:
            continue
        name, _, value = item.partition('=')
        name, value = name.strip().lower(), value.strip()
        if not value:
            continue
        try:
            if name in ('type', 'instrument'):
                family = _ALIASES.get(value.lower(), value.lower())
                if family not in INSTRUMENTS:
                    raise ValueError('unknown type %r' % value)
                out['family'] = family
            elif name == 'range':
                m = _RANGE.match(value)
                if not m:
                    raise ValueError('range must look like 0-200 or -30-60')
                lo, hi = float(m.group(1).replace(',', '.')), float(m.group(2).replace(',', '.'))
                if hi <= lo:
                    raise ValueError('range high must be above low')
                out['lo'], out['hi'] = lo, hi
            elif name == 'unit':
                out['unit'] = value[:20]
            elif name == 'count':
                out['count'] = max(1, min(int(float(value)), 4))
            elif name in ('field', 'fields'):
                out.setdefault('fields', []).extend(parse_fields(value))
            else:
                continue
            seen = True
        except ValueError as error:
            problems.append('%s: %s' % (item[:60], error))
    if not seen:
        return {'tag_problems': problems} if problems else None
    out['source'] = 'metadata_tags'
    if problems:
        out['tag_problems'] = problems
    quantities = [q for q in (quantity_of(f['name']) for f in out.get('fields') or []) if q]
    if quantities:
        out['quantities'] = quantities
    return out


class AssetTable(object):
    def __init__(self, path):
        self.path = Path(path)
        self._stamp = None
        self.entries, self.problems = {}, []

    def _refresh(self):
        try:
            stat = os.stat(str(self.path))
        except OSError:
            self._stamp, self.entries, self.problems = None, {}, []
            return
        stamp = (stat.st_mtime_ns, stat.st_size)
        if stamp == self._stamp:
            return
        try:
            text = self.path.read_bytes().decode('utf-8-sig')
        except (OSError, UnicodeDecodeError) as error:
            self.entries, self.problems = {}, ['The table could not be read: %s' % error]
        else:
            self.entries, self.problems = parse_rows(text)
        self._stamp = stamp

    def lookup(self, asset_id=None, action_name=None):
        """The table row for this inspection: exact Asset ID, exact action name, then the longest pattern
        (a name ending in *) that either starts. None if not listed."""
        self._refresh()
        for text, matched in ((asset_id, 'asset_id'), (action_name, 'action_name')):
            entry = self.entries.get(key(text)) if text else None
            if entry:
                return dict(entry, matched=matched)
        best = None
        for pattern, entry in self.entries.items():
            if not pattern.endswith('*'):
                continue
            stem = pattern[:-1].rstrip()
            for text, matched in ((asset_id, 'asset_id'), (action_name, 'action_name')):
                if text and stem and key(text).startswith(stem) and (best is None or len(stem) > best[0]):
                    best = (len(stem), dict(entry, matched=matched + '_pattern'))
        return best[1] if best else None

    def hint(self, asset_id=None, action_name=None):
        """A reading hint in the shape gauge_reader.hints.parse returns, or None when the table has no row."""
        entry = self.lookup(asset_id, action_name)
        if entry is None:
            return None
        family = entry['instrument']
        hint = {'family': family, 'count': entry['count'] if family == 'dial' else 1,
                'lo': entry['lo'], 'hi': entry['hi'],
                'unit': entry['unit'], 'code': None, 'make': None, 'model': None, 'source': 'asset_table',
                'text': asset_id or action_name, 'table_row': entry['line'], 'table_note': entry['note']}
        if entry['quantities']:
            hint['quantities'] = list(entry['quantities'])
        if entry.get('fields'):
            hint['fields'] = [dict(f) for f in entry['fields']]
        if family == 'photohelic' and not hint['unit']:
            hint['unit'] = 'inH2O'
        return hint
