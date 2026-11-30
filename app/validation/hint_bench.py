#!/usr/bin/env python3
"""Dials read with the instrument code that Orbit carries for the inspection point.

The code (for example GRE_ASH_0-160) is mission metadata available on the robot
before the photo is read; it states the printed scale, never the reading. Every
reviewed dial or Photohelic photo that has a code is read twice from the same
pixels: without the code (automatic) and with it (guided). Scoring is the same
as route_bench: the primary value within the reviewer's tolerance of a reference
channel, and separately value with the right unit. Photos of two gauges need
every reference channel matched by one of the dials read.
"""
import argparse, json, sys, time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import cv2  # noqa: E402
from gauge_reader import guided, hints, reader  # noqa: E402
import route_bench  # noqa: E402

UNITS = {'kgf/cm2': 'kgf/cm²', 'degF': '°F', 'degC': '°C', 'F': '°F', 'C': '°C', 'inH2O': 'inH2O', 'in H2O': 'inH2O'}
IMAGES = None


def one(item):
    image = cv2.imread(str(Path(IMAGES) / (item['image_sha256'] + '.jpg')))
    hint = hints.parse(item['case_hint'])
    row = {'id': item['id'], 'task': item['task'], 'code': item['case_hint'], 'hint': {k: hint[k] for k in ('family', 'count', 'lo', 'hi', 'unit')}}
    for name, h in (('auto', None), ('guided', hint)):
        started = time.time()
        try:
            if h is None:
                res = reader.read_gauge(image, ocr_fn=route_bench.dial_ocr)
                res['dials'] = None
            else:
                res = guided.read(image, h, ocr_fn=route_bench.dial_ocr, line_ocr_fn=None)
        except Exception as error:  # a crash is a failed read, and is counted
            res = {'status': 'unreadable', 'value': None, 'unit': None, 'dials': None, 'error': repr(error)[:200]}
        dials = res.get('dials')
        row[name] = {'status': res.get('status'), 'value': res.get('value'), 'unit': res.get('unit'),
                     'error': res.get('error'), 'seconds': round(time.time() - started, 2),
                     'mode': (res.get('calibration') or {}).get('mode') or res.get('hint_mode'),
                     'dials': None if dials is None else [{'status': d.get('status'), 'value': d.get('value'), 'unit': d.get('unit')} for d in dials]}
    return row


def judge(read, refs):
    """(value right, value and unit right) for one photo."""
    def hit(value, unit):
        m = [r for r in refs if value is not None and abs(value - r['value']) <= r['tolerance'] + 1e-9]
        return bool(m), any(UNITS.get(r['unit'], r['unit']) == unit for r in m)
    if read.get('dials'):
        values = [(d['value'], d['unit']) for d in read['dials'] if d['value'] is not None]
        ok_v = all(any(hit(v, u)[0] and abs(v - r['value']) <= r['tolerance'] + 1e-9 for v, u in values) for r in refs)
        ok_u = ok_v and all(any(abs(v - r['value']) <= r['tolerance'] + 1e-9 and UNITS.get(r['unit'], r['unit']) == u for v, u in values) for r in refs)
        return ok_v and len(values) >= 1, ok_u
    return hit(read.get('value'), read.get('unit'))


def summarise(rows, manifest):
    refs = {i['id']: i['readings'] for i in manifest['items']}
    out = {}
    for name in ('auto', 'guided'):
        k = {'photos': 0, 'value': 0, 'value_unit': 0, 'accepted': 0, 'accepted_value': 0, 'accepted_value_unit': 0, 'crashed': 0}
        for row in rows:
            v, u = judge(row[name], refs[row['id']])
            k['photos'] += 1; k['value'] += v; k['value_unit'] += u; k['crashed'] += bool(row[name].get('error'))
            if row[name]['status'] == 'ok':
                k['accepted'] += 1; k['accepted_value'] += v; k['accepted_value_unit'] += u
        out[name] = k
    return out


def main():
    global IMAGES
    ap = argparse.ArgumentParser()
    ap.add_argument('--manifest', default='/home/claude/work/bench/manifest.json')
    ap.add_argument('--images', default='/home/claude/restored/workbench/COREIO_Human_Reference_Workbench_20261025/review/images')
    ap.add_argument('--split', required=True, choices=['dev', 'test'])
    ap.add_argument('--out', required=True); ap.add_argument('--limit', type=int)
    ap.add_argument('--score-only', action='store_true')
    args = ap.parse_args()
    IMAGES = args.images
    manifest = json.load(open(args.manifest))
    items = [i for i in manifest['items'] if i['split'] == args.split and i['task'] in ('dial', 'photohelic') and i.get('case_hint')
             and hints.parse(i['case_hint'])['family'] in ('dial', 'photohelic')]
    if args.limit:
        items = items[:args.limit]
    out = Path(args.out)
    if not args.score_only:
        done = {json.loads(l)['id'] for l in out.read_text().splitlines()} if out.exists() else set()
        todo = [i for i in items if i['id'] not in done]
        with ProcessPoolExecutor(2, initializer=_init, initargs=(args.images,)) as pool, open(out, 'a') as f:
            for row in pool.map(one, todo):
                f.write(json.dumps(row) + '\n'); f.flush()
    rows = [json.loads(l) for l in out.read_text().splitlines()]
    summary = summarise(rows, manifest)
    summary['by_task'] = {t: summarise([r for r in rows if r['task'] == t], manifest) for t in sorted({r['task'] for r in rows})}
    print(json.dumps(summary, indent=1))


def _init(images):
    global IMAGES
    IMAGES = images
    route_bench._CACHE = '/home/claude/work/bench/ocr_cache'


if __name__ == '__main__':
    main()
