"""Read image files with the CPU instrument readers, outside the queue. Nothing is published.

Reports the reading, the time each stage took and the memory the process used,
so that the reader can be timed on the Core I/O itself before a mission.
"""
import argparse
import json
import os
import resource
import sys
import time
from pathlib import Path

from .gauge_registry import DEFAULT_REGISTRY, load, matching, vision_check, _vision_path
from .util import atomic_bytes, atomic_json, memory, sha


def read_file(path, calibration=None, out_dir=None, instrument=None, template=None):
    _vision_path()
    import cv2
    import numpy
    from gauge_reader import annotate, router
    from .gauge_adapter import build_row
    raw = Path(path).read_bytes()
    image = cv2.imdecode(numpy.frombuffer(raw, dtype=numpy.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError('Not a decodable image: %s' % path)
    cv2.setNumThreads(2)
    started = time.monotonic()
    result = router.read_instrument(image, instrument=instrument, calibration=calibration, template=template, threads=2)
    row = build_row(result, calibration is not None or template is not None)
    row['wall_seconds'] = time.monotonic() - started
    row['source_sha256'] = sha(raw)
    row['image_size'] = [int(image.shape[1]), int(image.shape[0])]
    if out_dir is not None:
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        picture = annotate.draw_display(image, result) if result.get('instrument') == 'display' else annotate.draw(
            image, result if result.get('instrument') else {'status': 'unreadable', 'readings': [], 'geometry': None})
        ok, encoded = cv2.imencode('.jpg', picture, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
        if ok:
            atomic_bytes(out_dir / (Path(path).stem + '.marked.jpg'), encoded.tobytes())
            row['marked_image'] = str(out_dir / (Path(path).stem + '.marked.jpg'))
        atomic_json(out_dir / (Path(path).stem + '.reading.json'), row)
    return row


def main(argv=None):
    parser = argparse.ArgumentParser(description='Read gauge image file(s) on the CPU; nothing is queued or published')
    parser.add_argument('images', nargs='*')
    parser.add_argument('--out', default='gauge-trial-output')
    parser.add_argument('--action', help='Use the approved calibration of this action name, if there is one')
    parser.add_argument('--channel')
    parser.add_argument('--mission', help='Mission name, for registry entries limited to one mission')
    parser.add_argument('--instrument', choices=['dial', 'display'], help='Skip the automatic choice of reader')
    parser.add_argument('--registry', default=str(DEFAULT_REGISTRY))
    parser.add_argument('--self-test', action='store_true')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    for name in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
        os.environ.setdefault(name, '2')
    if args.self_test:
        report = vision_check()
        report['memory_available_gib'] = round(memory().get('MemAvailable', 0) / 1024.0 ** 3, 2)
        print(json.dumps(report, indent=2))
        print('VISION READY' if report.get('ready') else 'VISION NOT READY: run INSTALL_VISION.sh from the complete kit')
        return 0 if report.get('ready') else 2
    if not args.images:
        parser.error('give at least one image file, or --self-test')
    calibration, instrument, template = None, args.instrument, None
    if args.action:
        found = matching({'action_name': args.action, 'channel': args.channel, 'group_name': args.mission or ''},
                         load(args.registry))
        if len(found) > 1:
            raise ValueError('More than one approved registry entry matches this action')
        if found:
            calibration, template = found[0].get('calibration'), found[0].get('display')
            instrument = found[0].get('instrument') or instrument
        print('Registry:', 'approved entry used' if found else 'no entry for this action (automatic reading)')
    rows = []
    for path in args.images:
        row = read_file(path, calibration, args.out, instrument, template)
        rows.append(row)
        shown = ' ; '.join('%s%s %s' % ((r['label'] + ' ') if row.get('instrument') == 'display' else '',
                                        r.get('text') or '%.6g' % (r['value'] if r['value'] is not None else r['candidate_value']),
                                        r.get('unit') or '(unit unknown)') for r in row['readings'][:6]) or 'no reading'
        print('%-34s | %-7s | %s | %s | confidence %.2f | %.2f s' % (
            Path(path).name[:34], row.get('instrument') or 'none', shown, row['status'], row.get('confidence') or 0.0,
            row['wall_seconds']), flush=True)
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
    seconds = sorted(r['wall_seconds'] for r in rows)
    summary = {'images': len(rows), 'median_seconds': seconds[len(seconds) // 2], 'max_seconds': seconds[-1],
               'peak_process_memory_mib': round(peak, 1),
               'memory_available_gib_after': round(memory().get('MemAvailable', 0) / 1024.0 ** 3, 2),
               'output': str(Path(args.out).resolve()),
               'note': 'Timing of this machine and this moment; accuracy is not scored here'}
    print(json.dumps(summary if not args.json else {'summary': summary, 'rows': rows}, indent=2))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError) as error:
        print('ERROR:', error, file=sys.stderr)
        sys.exit(2)
