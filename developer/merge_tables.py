#!/usr/bin/env python3
"""Merges asset tables into the one table the package puts on every robot (sites/ALL_SITES/assets.csv).

    python3 developer/merge_tables.py sites/ALL_SITES/assets.csv new_site.csv [more.csv ...]          (check only)
    python3 developer/merge_tables.py sites/ALL_SITES/assets.csv new_site.csv --write                 (write)

* Rows are keyed by `asset_id_or_action` (Asset ID, inspection/action name, or a name ending in `*`).
* The same key in two tables: identical rows are kept once; a value missing in one table is taken from the other;
  two different values (instrument, count, low, high, unit, quantities, fields) are a CONFLICT: nothing is written
  and every conflict is listed, to be fixed in the table that is wrong.
* A pattern (`NAME*`) that covers an exact row of another type is reported (WARNING): the exact row wins on the
  robot, but the pattern may be broader than meant.
* The first table's column order is kept; columns only in later tables are added at the end. Notes are joined.
Python 3.6+, standard library only. Writes the first file in place (a copy goes to <file>.before_merge).
"""
import csv
import shutil
import sys

KEY = 'asset_id_or_action'
COMPARED = ('instrument', 'count', 'low', 'high', 'unit', 'quantities', 'fields')


def load(path):
    with open(path, newline='', encoding='utf-8-sig') as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames or KEY not in reader.fieldnames:
            sys.exit('%s: no %s column (start it from sites/TEMPLATE/assets.csv)' % (path, KEY))
        rows = []
        for n, row in enumerate(reader, start=2):
            key = (row.get(KEY) or '').strip()
            if key:
                rows.append((n, key, {k: (v or '').strip() for k, v in row.items() if k}))
        return reader.fieldnames, rows


def same_number(a, b):
    try:
        return float(a) == float(b)
    except ValueError:
        return a == b


def main(argv):
    write = '--write' in argv
    paths = [a for a in argv if not a.startswith('--')]
    if len(paths) < 2:
        print(__doc__)
        return 2
    columns, merged, origin, conflicts = [], {}, {}, []
    for path in paths:
        names, rows = load(path)
        columns += [c for c in names if c and c not in columns]
        seen = set()
        for line, key, row in rows:
            if key in seen:
                conflicts.append('%s line %d: %s is listed twice in the same table' % (path, line, key))
                continue
            seen.add(key)
            if key not in merged:
                merged[key], origin[key] = row, '%s line %d' % (path, line)
                continue
            have = merged[key]
            for col in COMPARED:
                a, b = have.get(col, ''), row.get(col, '')
                if a and b and not (same_number(a, b) if col in ('count', 'low', 'high') else a == b):
                    conflicts.append('%s: %s is %r in %s, %r in %s line %d' % (key, col, a, origin[key], b, path, line))
                elif b and not a:
                    have[col] = b
            note_a, note_b = have.get('note', ''), row.get('note', '')
            if note_b and note_b not in note_a:
                have['note'] = (note_a + ' | ' + note_b) if note_a else note_b
    warnings = []
    for key, row in merged.items():
        if key.endswith('*'):
            stem = key[:-1].rstrip()
            for other, o in merged.items():
                if not other.endswith('*') and other.startswith(stem) and o.get('instrument') and row.get('instrument') \
                        and o['instrument'] != row['instrument']:
                    warnings.append('pattern %s (%s) also covers %s (%s): the exact row wins' % (key, row['instrument'], other, o['instrument']))
    exact = sum(1 for k in merged if not k.endswith('*'))
    print('%d rows (%d names, %d patterns) from %d tables' % (len(merged), exact, len(merged) - exact, len(paths)))
    for w in warnings[:40]:
        print('WARNING  ' + w)
    if conflicts:
        for c in conflicts:
            print('CONFLICT ' + c)
        print('NOT WRITTEN: %d conflict(s). Fix the wrong table and run again.' % len(conflicts))
        return 1
    if not write:
        print('OK: no conflict. Add --write to write %s' % paths[0])
        return 0
    shutil.copyfile(paths[0], paths[0] + '.before_merge')
    exact_rows = [merged[k] for k in merged if not k.endswith('*')]
    pattern_rows = [merged[k] for k in merged if k.endswith('*')]
    with open(paths[0], 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=columns, extrasaction='ignore', lineterminator='\n')
        w.writeheader()
        for row in exact_rows + pattern_rows:
            w.writerow({c: row.get(c, '') for c in columns})
    print('WRITTEN: %s (the previous one is %s.before_merge). Then: python3 developer/refresh_checksums.py is not '
          'needed (tables are not in app/), rebuild the package.' % (paths[0], paths[0]))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
