"""Scores display readings of a run folder against display_truth.json.
    python score_display.py <run folder> [--list]"""
import glob
import json
import sys

truth = json.load(open('/home/claude/m2/display_truth.json'))
rows = {}
for f in glob.glob(sys.argv[1] + '/rows/*.json'):
    r = json.load(open(f))
    rows[r['_item']['robot'] + '|' + r['_item']['mission'] + '|' + r['_item']['inspection']] = r


def got(r):
    out = []
    for x in (r.get('card') or {}).get('fields', []) or []:
        try:
            out.append((float(str(x.get('text')).replace(',', '.')), x.get('unit')))
        except (TypeError, ValueError):
            pass
    if not out:
        for x in r.get('readings') or []:
            if x.get('value') is not None:
                out.append((float(x['value']), x.get('unit')))
    return out


def same(a, b):
    return abs(a - b) < 1e-6


def judge(r, want):
    have = got(r)
    values_right = sorted(v for v, _ in have) == sorted(float(v) for v, _ in want)
    units = {(round(float(v), 4), u) for v, u in want if u}
    units_right = values_right and all(any(same(hv, v) and hu == u for hv, hu in have) for v, u in units)
    return values_right, units_right


c = {'ok_right': 0, 'ok_right_units': 0, 'ok_WRONG': 0, 'review_right': 0, 'review_wrong': 0, 'unreadable': 0}
detail = []
for key, want in truth['labels'].items():
    r = rows.get(key)
    if r is None:
        continue
    vr, ur = judge(r, want)
    st = r.get('status')
    if st == 'ok':
        c['ok_right' if vr else 'ok_WRONG'] += 1
        c['ok_right_units'] += 1 if ur else 0
    elif st == 'needs_review':
        c['review_right' if vr else 'review_wrong'] += 1
    else:
        c['unreadable'] += 1
    detail.append((key.split('|')[2], st, vr, ur, got(r), want))
false_ok = sum(1 for k in truth['nothing'] if k in rows and rows[k].get('status') == 'ok')
unsure_ok = [(k.split('|')[2], got(rows[k])) for k in truth['unsure'] if k in rows and rows[k].get('status') == 'ok']
n = len(truth['labels'])
print('%s: %d labelled displays' % (sys.argv[1], n))
print('  ok and every value right: %d (units right too: %d)   ok but WRONG: %d' % (c['ok_right'], c['ok_right_units'], c['ok_WRONG']))
print('  needs_review with values right: %d, with values wrong: %d, unreadable: %d' % (c['review_right'], c['review_wrong'], c['unreadable']))
print('  "ok" on a photo with nothing readable: %d of %d' % (false_ok, len(truth['nothing'])))
print('  "ok" on photos with an uncertain digit:', unsure_ok)
if '--list' in sys.argv:
    for d in sorted(detail):
        if not (d[1] == 'ok' and d[2] and d[3]):
            print('   ', d[0], d[1], 'values_right=%s units_right=%s' % (d[2], d[3]), 'got', d[4], 'want', d[5])
