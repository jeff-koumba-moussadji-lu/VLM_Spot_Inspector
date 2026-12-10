import json, glob, collections, sys
rows = [json.load(open(f)) for f in sorted(glob.glob(sys.argv[1] + '/rows/*.json'))]
def kind(r):
    h = r.get('hint') or (r.get('result') or {}).get('hint') or {}
    return r.get('instrument') or '?'
stat = collections.Counter(); byk = collections.defaultdict(collections.Counter); secs = collections.defaultdict(list)
for r in rows:
    k = kind(r); st = r.get('status'); stat[st] += 1; byk[k][st] += 1; secs[k].append(r.get('_seconds', 0))
    if r.get('reader_fault'): byk[k]['FAULT'] += 1
print('status overall:', dict(stat))
for k in sorted(byk): print('  %-14s %s   median %.1f s, max %.1f s' % (k, dict(byk[k]), sorted(secs[k])[len(secs[k])//2], max(secs[k])))
