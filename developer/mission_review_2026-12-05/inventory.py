import json, os, re, sys, collections, glob
rows = []
for sess in sorted(glob.glob('/home/claude/m2/sessions/*')):
    datas = [d for d in glob.glob(os.path.join(os.path.realpath(sess), 'Data_*')) if os.path.isdir(d)]
    if not datas: continue
    data = datas[0]
    files = os.listdir(data)
    by = collections.defaultdict(set)
    for f in files:
        if ' ' in f:
            insp, rest = f.split(' ', 1)
            by[insp].add(rest)
    robot = os.path.basename(sess).split('__')[0]
    mission = re.sub(r'-20\d\d-.*$', '', os.path.basename(sess).split('__', 1)[1].replace('session-', ''))
    for insp, kinds in by.items():
        src = sorted({k.split(' ')[0].replace('-600px.jpg','').replace('.jpg','').replace('_capture.json','') for k in kinds if k.endswith('.jpg')})
        meta = {}
        try: meta = json.load(open(os.path.join(data, insp + ' metadata.json')))
        except Exception: pass
        cm = meta.get('custom_metadata') or meta.get('customMetadata') or []
        gai = sorted(k for k in kinds if k.startswith('project-gauge-ai'))
        rows.append(dict(robot=robot, mission=mission, inspection=insp, sources=src, tags=cm, gauge_ai=len(gai), data=data))
json.dump(rows, open('/home/claude/m2/inventory.json', 'w'), indent=1)
c = collections.Counter(s for r in rows for s in r['sources'])
print('capture sources:', c.most_common())
print('inspections:', len(rows), ' with PTZ photo:', sum(1 for r in rows if any(s.startswith('spot-cam-ptz') for s in r['sources'])))
print('with Orbit tags:', sum(1 for r in rows if r['tags']))
ex = [r for r in rows if r['tags']][:3]
for r in ex: print(r['inspection'], r['tags'])
