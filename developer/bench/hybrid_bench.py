#!/usr/bin/env python3
"""Measure the whole hybrid reader (classical vision + the local model) on the reviewed photo bank.

Runs on any Linux machine with Python 3.10-3.12; meant for the RTX 5090 box, where the same Qwen3-VL
GGUF files that are on the robot are served by llama.cpp's ``llama-server``. Every photo goes through
exactly the code the robot runs (``mission_inspection.hybrid.Hybrid``); only the model transport
differs (a plain HTTP endpoint instead of the on-robot broker).

    python hybrid_bench.py --images <folder with the reviewed photos> --split dev --out runs/dev_2b.jsonl \\
                           --endpoint http://127.0.0.1:8080 --model-name "Qwen3-VL 2B"

    --no-model            classical readers only (no endpoint needed)
    --hints code|none     use the instrument code of each photo as the Orbit asset ID (default), or nothing
    --replay FILE         reuse the model answers recorded in an earlier run (no GPU needed)
    --score-only          print the table for an existing --out file

Labels never reach the reader: they are used only by the scoring at the end.
Photos are found by content (sha256), so the folder layout and file names do not matter.
"""
import argparse
import base64
import collections
import hashlib
import json
import math
import os
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

HERE = Path(__file__).resolve().parent
UNITS = {'kgf/cm2': 'kgf/cm²', 'degF': '°F', 'degC': '°C', 'F': '°F', 'C': '°C', 'in H2O': 'inH2O', 'gpm': 'GPM',
         'US gal/min': 'GPM', 'US Gal/min': 'GPM', 'μS/cm': 'µS/cm'}   # same units, different spelling
POINTER_TASKS = ('dial', 'photohelic', 'linear_gauge', 'rotameter', 'liquid_level')
FIELD_TASKS = ('digital', 'multiple_instruments', 'mixed_instruments')
_HTTP = build_opener(ProxyHandler({}))


class Endpoint(object):
    """The reader's model client, talking to one llama-server (or any OpenAI-compatible) endpoint."""

    def __init__(self, url, name, unavailable, parse, record):
        self.url, self.name, self.Unavailable, self.parse, self.record = url.rstrip('/'), name, unavailable, parse, record
        self.model = 'bench'
        self.item = None

    def _call(self, path, payload=None, timeout=10):
        body = None if payload is None else json.dumps(payload).encode('utf-8')
        request = Request(self.url + path, data=body, headers={'Content-Type': 'application/json'} if body else {})
        with _HTTP.open(request, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode('utf-8', 'replace') or '{}')

    def acquire(self, deadline, prefer=None):
        try:
            status, _ = self._call('/health', timeout=5)
        except (URLError, OSError, ValueError) as error:
            raise self.Unavailable('Model endpoint %s does not answer (%s)' % (self.url, type(error).__name__))
        if status != 200:
            raise self.Unavailable('Model endpoint is not ready (HTTP %s)' % status)
        return self.model

    def ask(self, jpeg, prompt, timeout, max_tokens=512):
        payload = {'temperature': 0, 'max_tokens': int(max_tokens), 'stream': False,
                   'response_format': {'type': 'json_object'},
                   'messages': [{'role': 'user', 'content': [
                       {'type': 'text', 'text': prompt},
                       {'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,' + base64.b64encode(jpeg).decode('ascii')}}]}]}
        started = time.time()
        try:
            status, body = self._call('/v1/chat/completions', payload, timeout=max(30, timeout))
            choice = body['choices'][0]
            text = choice['message']['content']
        except (URLError, OSError, ValueError, KeyError, IndexError, TypeError) as error:
            raise self.Unavailable('Model request failed: %s' % type(error).__name__)
        answer = self.parse(text)
        self.record.append({'id': self.item, 'answer': answer, 'raw': text if answer is None else None,
                            'finish_reason': choice.get('finish_reason'), 'seconds': round(time.time() - started, 2)})
        if answer is None:
            raise self.Unavailable('Model answer is not JSON')
        return answer, {'seconds': round(time.time() - started, 2), 'model': self.name, 'finish_reason': choice.get('finish_reason')}

    def release(self):
        pass


class Replay(object):
    """Model answers recorded by an earlier run, replayed in order for each photo."""

    def __init__(self, answers, name, unavailable):
        self.answers, self.name, self.Unavailable, self.item, self.model = answers, name, unavailable, None, 'replay'

    def acquire(self, deadline, prefer=None):
        if not self.answers.get(self.item):
            raise self.Unavailable('No recorded model answer for this photo')
        return self.model

    def ask(self, jpeg, prompt, timeout, max_tokens=512):
        queue = self.answers.get(self.item) or []
        if not queue or queue[0].get('answer') is None:
            raise self.Unavailable('No recorded model answer for this photo')
        got = queue.pop(0)
        return got['answer'], {'seconds': got.get('seconds'), 'model': self.name, 'finish_reason': got.get('finish_reason')}

    def release(self):
        pass


def index_images(folder, wanted, cache):
    """{sha256: path} for the photos of the bank found anywhere under ``folder``."""
    known = json.loads(cache.read_text()) if cache.is_file() else {}
    known = {k: v for k, v in known.items() if os.path.isfile(v)}
    if not wanted.issubset(known):
        for path in sorted(Path(folder).rglob('*')):
            if path.suffix.lower() not in ('.jpg', '.jpeg', '.png') or not path.is_file():
                continue
            if path.stem in wanted:                      # the reviewed set names files by their sha256
                known.setdefault(path.stem, str(path))
                continue
            known.setdefault(hashlib.sha256(path.read_bytes()).hexdigest(), str(path))
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({k: v for k, v in known.items() if k in wanted}))
    return {k: v for k, v in known.items() if k in wanted}


def shown(row):
    out = []
    for f in row.get('readings') or []:
        if f.get('display', True) is False:
            continue
        value = f.get('value') if f.get('value') is not None else f.get('candidate_value')
        if isinstance(value, (int, float)):
            out.append({'value': float(value), 'unit': f.get('unit'), 'status': f.get('status')})
    return out


def _unit(text):
    return UNITS.get(text, text)


def judge(task, fields, refs):
    """(all values right, all values and units right) for one photo, under the bank's own tolerances."""
    refs = [r for r in refs if isinstance(r.get('value'), (int, float))]
    if not refs or not fields:
        return False, False

    def close(field, ref):
        return abs(field['value'] - ref['value']) <= float(ref.get('tolerance') or 0.0) + 1e-9 * max(1.0, abs(ref['value']))

    def unit_ok(field, ref):
        a, b = str(_unit(field.get('unit')) or '').lower(), str(_unit(ref.get('unit')) or '').lower()
        return a == b or a.rstrip('ga') == b.rstrip('ga')           # PSIg / PSIa are written as psi in the labels
    if task in POINTER_TASKS and len(fields) == 1:
        hits = [r for r in refs if close(fields[0], r)]            # one pointer, possibly labelled in two units
        return bool(hits), any(unit_ok(fields[0], r) for r in hits)
    used, values, units = set(), 0, 0
    for ref in refs:                                               # one-to-one matching of fields to references
        cands = [i for i, f in enumerate(fields) if i not in used and close(f, ref)]
        if not cands:
            continue
        good = [i for i in cands if unit_ok(fields[i], ref)]
        used.add((good or cands)[0])
        values += 1
        units += bool(good)
    if task in POINTER_TASKS:                                      # several gauges: each one read must match a reference
        need = min(len(refs), len(fields))
        return values >= need and len(fields) >= 1 and values >= 1, units >= need and units >= 1
    return values == len(refs), units == len(refs)


def wilson(k, n, z=1.96):
    if not n:
        return 0.0, 0.0
    p, d = k / float(n), 1 + z * z / n
    c, h = (p + z * z / (2 * n)) / d, z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, c - h), min(1.0, c + h)


def summarise(rows, items):
    by_task = collections.defaultdict(lambda: collections.Counter())
    seconds = collections.defaultdict(list)
    for row in rows:
        item = items[row['id']]
        k = by_task[item['task']]
        refs = [r for r in item['readings'] if isinstance(r.get('value'), (int, float))]
        k['photos'] += 1
        k['model_used'] += bool(row.get('model_used'))
        k['faults'] += bool(row.get('fault'))
        seconds[item['task']].append(row.get('seconds') or 0.0)
        read = row.get('status') == 'ok'
        if not refs:
            k['no_reference'] += 1
            k['no_reference_marked_read'] += read
            continue
        value, unit = judge(item['task'], row.get('fields') or [], refs)
        k['scored'] += 1
        k['value'] += value
        k['value_unit'] += unit
        k['read'] += read
        k['read_value'] += read and value
        k['read_value_unit'] += read and unit
    table = {}
    for task, k in sorted(by_task.items()):
        n = k['scored']
        pct = lambda a, b: None if not b else '%.1f%% (%d/%d, 95%% interval %.0f-%.0f%%)' % (
            (100.0 * a / b, a, b) + tuple(100 * x for x in wilson(a, b)))
        table[task] = {'photos': k['photos'], 'scored': n, 'value_right': pct(k['value'], n),
                       'value_and_unit_right': pct(k['value_unit'], n), 'marked_READ': k['read'],
                       'READ_and_right': pct(k['read_value_unit'], k['read']),
                       'model_used_on': k['model_used'], 'reader_faults': k['faults'],
                       'photos_without_a_numeric_reference': k['no_reference'],
                       'of_those_marked_READ': k['no_reference_marked_read'],
                       'median_seconds': round(statistics.median(seconds[task]), 1) if seconds[task] else None}
    return table


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--kit', default=str(HERE.parent.parent / 'app'), help='the kit\'s app folder (default: ../../app)')
    ap.add_argument('--manifest', default=str(HERE / 'manifest.json'))
    ap.add_argument('--images', help='folder that contains the reviewed photos (any layout)')
    ap.add_argument('--split', choices=['dev', 'test', 'all'], default='dev')
    ap.add_argument('--tasks', default='', help='comma-separated task names; default all')
    ap.add_argument('--hints', choices=['code', 'none'], default='code')
    ap.add_argument('--endpoint', default='http://127.0.0.1:8080')
    ap.add_argument('--model-name', default='Qwen3-VL (bench)')
    ap.add_argument('--no-model', action='store_true')
    ap.add_argument('--replay')
    ap.add_argument('--out', required=True)
    ap.add_argument('--limit', type=int)
    ap.add_argument('--score-only', action='store_true')
    args = ap.parse_args()

    manifest = json.loads(Path(args.manifest).read_text())
    items = {i['id']: i for i in manifest['items']}
    tasks = {t.strip() for t in args.tasks.split(',') if t.strip()}
    chosen = [i for i in manifest['items'] if (args.split == 'all' or i['split'] == args.split) and (not tasks or i['task'] in tasks)]
    if args.limit:
        chosen = chosen[:args.limit]
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    answers_path = out.with_suffix('.model_answers.jsonl')

    if not args.score_only:
        if not args.images:
            ap.error('--images is required unless --score-only')
        sys.path.insert(0, args.kit)
        from mission_inspection import hybrid, vlm
        found = index_images(args.images, {i['image_sha256'] for i in chosen}, out.parent / '.image_index.json')
        missing = [i for i in chosen if i['image_sha256'] not in found]
        print('%d photos selected, %d found under %s' % (len(chosen), len(chosen) - len(missing), args.images), flush=True)
        if len(missing) == len(chosen):
            sys.exit('No photo of the bank was found there. Point --images at the folder with the reviewed photos.')
        record = []
        if args.no_model:
            client = None
        elif args.replay:
            recorded = collections.defaultdict(list)
            for line in Path(args.replay).read_text().splitlines():
                got = json.loads(line)
                recorded[got['id']].append(got)
            client = Replay(recorded, args.model_name, vlm.Unavailable)
        else:
            client = Endpoint(args.endpoint, args.model_name, vlm.Unavailable, vlm.parse_json, record)
            try:
                client.acquire(0)                       # fail now, not after an hour, if the server is not up
            except vlm.Unavailable as error:
                sys.exit('STOPPED: %s. Start llama-server first, or use --no-model.' % error)
        done = {json.loads(l)['id'] for l in out.read_text().splitlines()} if out.exists() else set()
        work = Path(tempfile.mkdtemp(prefix='gauge-bench-'))
        try:
            with open(out, 'a') as sink, open(answers_path, 'a') as answer_sink:
                for n, item in enumerate(i for i in chosen if i['id'] not in done and i['image_sha256'] in found):
                    root = work / str(item['id'])
                    (root / 'incoming').mkdir(parents=True)
                    name = 'photo' + Path(found[item['image_sha256']]).suffix.lower()
                    shutil.copy(found[item['image_sha256']], str(root / 'incoming' / name))
                    if client is not None:
                        client.item = item['id']
                    reader = hybrid.Hybrid(root, settings={}, vlm_client=client)
                    action = (item.get('actions') or ['Inspection'])[0].split('|')[-1]
                    capture = {'capture_id': 'bench-%s' % item['id'], 'image': 'incoming/' + name, 'action_name': action,
                               'timestamp': '2026-01-01T00:00:00+00:00',
                               'context': {'asset_id': item.get('case_hint') if args.hints == 'code' else None,
                                           'group_name': 'bench', 'channel': 'spot-cam-ptz', 'custom_metadata': []}}
                    started = time.time()
                    try:
                        row = reader.inspect(capture, root / 'output', deadline_seconds=600)
                    except Exception as error:             # counted as a failed photo, never hidden
                        row = {'status': 'unreadable', 'readings': [], 'reader_fault': {'error': repr(error)[:200]}}
                    model = row.get('model') or {}
                    sink.write(json.dumps({'id': item['id'], 'task': item['task'], 'status': row.get('status'),
                                           'instrument': row.get('instrument'), 'fields': shown(row),
                                           'model_used': bool(model.get('used')), 'model_decision': model.get('decision'),
                                           'model_skipped': model.get('skipped'), 'fault': bool(row.get('reader_fault')),
                                           'seconds': round(time.time() - started, 2)}) + '\n')
                    sink.flush()
                    while record:
                        answer_sink.write(json.dumps(record.pop(0)) + '\n')
                    answer_sink.flush()
                    shutil.rmtree(str(root), ignore_errors=True)
                    if (n + 1) % 25 == 0:
                        print('  %d photos read' % (n + 1), flush=True)
        finally:
            shutil.rmtree(str(work), ignore_errors=True)

    rows = [json.loads(l) for l in out.read_text().splitlines()] if out.exists() else []
    rows = [r for r in rows if r['id'] in items]
    table = summarise(rows, items)
    report = {'run': str(out), 'split': args.split, 'hints': args.hints, 'photos': len(rows),
              'model': None if args.no_model else args.model_name, 'by_task': table}
    Path(str(out) + '.summary.json').write_text(json.dumps(report, indent=1, ensure_ascii=False))
    print(json.dumps(report, indent=1, ensure_ascii=False))


if __name__ == '__main__':
    main()
