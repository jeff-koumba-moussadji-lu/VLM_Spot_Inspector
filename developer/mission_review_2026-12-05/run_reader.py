"""Runs the robot's reader (classical readers only, no model) on every camera photo of the uploaded missions.
    benchenv/bin/python run_reader.py <kit app folder> <assets.csv> <out folder> [jobs]
Each photo is read the way the worker reads it: action name = inspection name, the site asset table, no model."""
import json
import multiprocessing
import os
import shutil
import sys
import time
import traceback
from pathlib import Path

APP, ASSETS, OUT = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), Path(sys.argv[3]).resolve()
JOBS = int(sys.argv[4]) if len(sys.argv) > 4 else 4
sys.path.insert(0, str(APP))
sys.dont_write_bytecode = True


def one(item):
    from mission_inspection import hybrid
    key = '%s__%s__%s' % (item['robot'], item['mission'][:40].replace('/', '_').replace(' ', '_'), item['inspection'])
    dest = OUT / 'rows' / (key + '.json')
    if dest.exists():
        return key
    root = OUT / 'work' / key
    shutil.rmtree(str(root), ignore_errors=True)
    (root / 'incoming').mkdir(parents=True)
    photo = Path(item['data']) / ('%s spot-cam-ptz.jpg' % item['inspection'])
    shutil.copy(str(photo), str(root / 'incoming' / 'photo.jpg'))
    reader = hybrid.Hybrid(root, settings={'asset_table': str(ASSETS)}, vlm_client=None)
    capture = {'capture_id': key, 'image': 'incoming/photo.jpg', 'action_name': item['inspection'],
               'timestamp': '2026-12-05T00:00:00+00:00',
               'context': {'asset_id': None, 'group_name': item['mission'], 'channel': 'spot-cam-ptz',
                           'custom_metadata': item['tags']}}
    started = time.time()
    try:
        row = reader.inspect(capture, root / 'output', deadline_seconds=600)
    except Exception:
        row = {'status': 'unreadable', 'reader_fault': {'error': traceback.format_exc()[-600:]}}
    row['_seconds'] = round(time.time() - started, 2)
    row['_item'] = {k: item[k] for k in ('robot', 'mission', 'inspection', 'tags')}
    row['_photo'] = str(photo)
    marked = sorted((root / 'output').rglob('*.jpg')) if (root / 'output').exists() else []
    if marked:
        (OUT / 'marked').mkdir(exist_ok=True)
        shutil.copy(str(marked[0]), str(OUT / 'marked' / (key + '.jpg')))
        row['_marked'] = str(OUT / 'marked' / (key + '.jpg'))
    (OUT / 'rows').mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(row, default=str))
    shutil.rmtree(str(root), ignore_errors=True)
    return key


def main():
    rows = json.load(open('/home/claude/m2/inventory.json'))
    items = [r for r in rows if any(s == 'spot-cam-ptz' for s in r['sources'])
             and os.path.exists(os.path.join(r['data'], '%s spot-cam-ptz.jpg' % r['inspection']))]
    OUT.mkdir(parents=True, exist_ok=True)
    print('%d photos' % len(items), flush=True)
    started = time.time()
    with multiprocessing.Pool(JOBS) as pool:
        for n, _ in enumerate(pool.imap_unordered(one, items), 1):
            if n % 50 == 0:
                print('  %d read (%.0f s)' % (n, time.time() - started), flush=True)
    print('done in %.0f s' % (time.time() - started))


if __name__ == '__main__':
    main()
