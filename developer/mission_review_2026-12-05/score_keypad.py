"""Scores gauge_reader/keypad.py on the keypad screens of display_truth.json that show rpm and Hz.
    python score_keypad.py <kit app folder> <run folder with rows (for the photo paths)>"""
import json, glob, os, sys, time, collections, cv2
sys.path.insert(0, sys.argv[1])
from gauge_reader import keypad, ocr
SPECS = [{'name': 'Speed', 'unit': 'rpm', 'lo': 0, 'hi': 3600}, {'name': 'Frequency', 'unit': 'Hz', 'lo': 0, 'hi': 60, 'decimals': 1},
         {'name': 'Current', 'unit': 'A', 'lo': 0, 'hi': 400, 'decimals': 1}]
truth = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'display_truth.json')))
rows = {}
for f in glob.glob(os.path.join(sys.argv[2], 'rows', '*.json')):
    r = json.load(open(f)); rows[r['_item']['robot'] + '|' + r['_item']['mission'] + '|' + r['_item']['inspection']] = r
t = collections.Counter(); secs = []
for key, want in truth['labels'].items():
    wantd = {u: float(v) for v, u in want if u}
    if 'rpm' not in wantd:
        continue
    t['screens'] += 1
    s0 = time.time(); res = keypad.read(cv2.imread(rows[key]['_photo']), SPECS, ocr); secs.append(time.time() - s0)
    if not res or 'fields' not in res:
        t['nothing'] += 1; print('%-26s nothing' % key.split('|')[2]); continue
    line = []
    for f in res['fields']:
        right = abs(f['value'] - wantd.get(f['unit'], -1e9)) < 1e-6
        k = ('READ right' if right else 'READ WRONG') if f['status'] == 'ok' else ('REVIEW right value' if right else 'REVIEW other value')
        t[k] += 1
        line.append('%s %s %s%s p=%.2f' % (f['text'], f['unit'], 'READ' if f['status'] == 'ok' else 'rev', '' if right else '✗', f.get('prob') or 0))
    t['screens all READ right'] += res['status'] == 'ok' and all(abs(f['value'] - wantd[f['unit']]) < 1e-6 for f in res['fields'])
    print('%-26s %-11s %s' % (key.split('|')[2], res['status'], ' | '.join(line)))
print(dict(t)); print('seconds per screen: median %.1f, max %.1f' % (sorted(secs)[len(secs)//2], max(secs)))
