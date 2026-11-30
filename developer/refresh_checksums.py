#!/usr/bin/env python3
"""Refresh app/PACKAGE_FILES.json and app/PILOT_MANIFEST.json after changing files in app/.
Usage (from the top folder):  python3 developer/refresh_checksums.py app <version>
Then check:  python3 app/VERIFY_PACKAGE.py"""
import hashlib, json, sys
from pathlib import Path
root = Path(sys.argv[1]); ver = sys.argv[2]
h = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
pm = json.loads((root/'PILOT_MANIFEST.json').read_text()); pm['version'] = ver
for rel, e in pm['files'].items():
    cur = h(root/rel)
    if cur != e['after']:
        if e['after'] not in e['before']: e['before'].append(e['after'])
        e['after'] = cur; print('pilot manifest updated:', rel)
(root/'PILOT_MANIFEST.json').write_text(json.dumps(pm, indent=2, sort_keys=False) + '\n')
pf = json.loads((root/'PACKAGE_FILES.json').read_text()); pf['version'] = ver
for rel in pf['files']:
    cur = h(root/rel)
    if cur != pf['files'][rel]: pf['files'][rel] = cur; print('package hash updated:', rel)
(root/'PACKAGE_FILES.json').write_text(json.dumps(pf, indent=2) + '\n')
