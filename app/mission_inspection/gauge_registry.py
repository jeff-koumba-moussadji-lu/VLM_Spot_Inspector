"""Commissioned instruments: what one inspection action shows and how to read it.

The registry is a small JSON file kept beside the other pilot configuration:

  {"schema": "project-gauge-ai/gauge-registry/1",
   "gauges": [{"action_name": "...", "channel": null, "group_prefix": null, "mission": null,
               "instrument": "dial" | "display" | null,
               "calibration": {... approved dial scale ...}          (dials, optional)
               "display": {"fields": [{"label": "...", "unit": "..."}]}   (displays, optional)
               "approved": true, "approved_by": "...", "approved_at": "..."}]}

An entry is used only when a named person approved it and exactly one entry
matches the captured action. An action without an entry is read automatically:
the reader decides between dial and display from the photograph. Nothing here
is written during an inspection.

Command line (GAUGES.sh):
  list                                         show the registry
  type --action NAME --instrument dial|display --by NAME
                                               fix which reader an action uses
  propose --job JOB_ID | --image FILE --action NAME [--instrument dial|display]
                                               read a reference capture, write a proposal + marked image
  approve --proposal FILE --by NAME [--unit U] add an inspected proposal to the registry
  scale --action NAME --min A --max B --unit U --by NAME
                                               typed dial scale card (first/last graduation mark and unit)
  remove --action NAME [--channel C]           delete an entry
Selectors for missions that reuse an action name: --channel, --mission (the mission name inside
the capture's group name), --group-prefix.
"""
import argparse
import json
import os
import re
import sys
from pathlib import Path

from .util import atomic_bytes, atomic_json, read_json, sha, utcnow

SCHEMA = 'project-gauge-ai/gauge-registry/1'
ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REGISTRY = ROOT / 'config/gauges.json'
INSTRUMENTS = ('dial', 'display')
SELECTOR_KEYS = ('action_name', 'channel', 'group_prefix', 'mission')


class RegistryError(ValueError):
    pass


def _vision_path():
    vision = ROOT / '.vision'
    if vision.is_dir() and str(vision) not in sys.path:
        sys.path.insert(0, str(vision))
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))


def vision_check():
    """Import the readers' libraries and report their versions (no image is read)."""
    _vision_path()
    report = {'ready': False}
    try:
        import cv2
        import numpy
        import gauge_reader
        from gauge_reader import display, ocr, reader, router
        report.update(opencv=cv2.__version__, numpy=numpy.__version__, gauge_reader=reader.VERSION,
                      display_reader=display.VERSION, router=router.VERSION,
                      location=str(Path(gauge_reader.__file__).resolve().parent))
        report['ocr'] = ocr.self_test()
        report['ready'] = report['ocr'].get('ready') is True
    except Exception as error:
        report['error'] = '%s: %s' % (type(error).__name__, error)
    return report


def load(path):
    """Return a validated registry document ({'gauges': []} when the file is absent)."""
    path = Path(path)
    if not path.exists():
        return {'schema': SCHEMA, 'gauges': []}
    document = read_json(path)
    if not isinstance(document, dict) or document.get('schema') != SCHEMA or not isinstance(document.get('gauges'), list):
        raise RegistryError('Not a gauge registry: %s' % path)
    for entry in document['gauges']:
        if not isinstance(entry, dict) or not isinstance(entry.get('action_name'), str) or not entry['action_name']:
            raise RegistryError('Every registry entry needs an action_name')
        for key in SELECTOR_KEYS[1:]:
            if entry.get(key) is not None and not isinstance(entry[key], str):
                raise RegistryError('Registry %s must be text or null' % key)
        name = entry['action_name']
        if entry.get('instrument') not in (None,) + INSTRUMENTS:
            raise RegistryError('Registry entry %r: instrument must be dial or display' % name)
        if entry.get('calibration') is not None and not isinstance(entry['calibration'], dict):
            raise RegistryError('Registry entry %r: calibration must be an object' % name)
        shown = entry.get('display')
        if shown is not None:
            fields = shown.get('fields') if isinstance(shown, dict) else None
            if not isinstance(fields, list) or not fields or not all(
                    isinstance(f, dict) and (f.get('label') or f.get('unit')) for f in fields):
                raise RegistryError('Registry entry %r: display needs a list of fields with a label or unit' % name)
        if entry.get('calibration') is None and entry.get('instrument') is None and shown is None:
            raise RegistryError('Registry entry %r has neither an instrument type, a dial calibration nor a display' % name)
        if entry.get('calibration') is not None and (entry.get('instrument') == 'display' or shown is not None):
            raise RegistryError('Registry entry %r mixes a dial calibration with a display' % name)
    return document


def approved(entry):
    """A named person stands behind this entry (dial calibrations carry their own approval)."""
    calibration = entry.get('calibration')
    if calibration is not None:
        return calibration.get('approved') is True and bool(str(calibration.get('approved_by') or '').strip())
    return entry.get('approved') is True and bool(str(entry.get('approved_by') or '').strip())


def matching(metadata, registry):
    """Approved entries that identify this captured action."""
    found = []
    group = str(metadata.get('group_name') or '')
    for entry in registry.get('gauges', []):
        if not approved(entry):
            continue
        if entry.get('channel') and entry['channel'] != metadata.get('channel'):
            continue
        if entry.get('group_prefix') and not group.startswith(entry['group_prefix']):
            continue
        if entry.get('mission') and entry['mission'] not in group:
            continue
        if entry['action_name'] == metadata.get('action_name'):
            found.append(entry)
    return found


def selector(entry):
    return {key: entry.get(key) for key in SELECTOR_KEYS}


def _save(path, document):
    path = Path(path)
    if path.exists():
        atomic_bytes(path.with_name(path.name + '.previous'), path.read_bytes())
    atomic_json(path, document)
    os.chmod(str(path), 0o600)


def _put(path, entry):
    document = load(path)
    document['gauges'] = [e for e in document['gauges'] if selector(e) != selector(entry)] + [entry]
    _save(path, document)
    load(path)                          # a registry that would not load again is never left behind silently


def _slug(text):
    return re.sub(r'[^A-Za-z0-9._-]+', '_', text).strip('_')[:80] or 'gauge'


def propose(image_path, action_name, channel=None, group_prefix=None, unit=None, out_dir=None, instrument=None,
            mission=None):
    """Read a reference capture; write proposal.json and proposal.jpg; return (path, entry)."""
    _vision_path()
    import cv2
    import numpy
    from gauge_reader import annotate, calibration, display, router
    raw = Path(image_path).read_bytes()
    image = cv2.imdecode(numpy.frombuffer(raw, dtype=numpy.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise RegistryError('Reference capture is not a decodable image')
    result = router.read_instrument(image, instrument=instrument)
    kind = result.get('instrument')
    out_dir = Path(out_dir or ROOT / 'commissioning' / _slug(action_name))
    out_dir.mkdir(parents=True, exist_ok=True)
    picture = annotate.draw_display(image, result) if kind == 'display' else annotate.draw(image, result)
    ok, encoded = cv2.imencode('.jpg', picture, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
    if ok:
        atomic_bytes(out_dir / 'proposal.jpg', encoded.tobytes())
    entry = {'action_name': action_name, 'channel': channel, 'group_prefix': group_prefix, 'mission': mission,
             'instrument': kind}
    note = {'created_at': utcnow(), 'status': result.get('status'), 'reference_image': str(image_path),
            'reference_sha256': sha(raw), 'marked_image': str(out_dir / 'proposal.jpg')}
    if kind == 'display':
        template = display.template_from(result)
        if not template['fields']:
            raise RegistryError('No display field was read from this capture; nothing to propose')
        entry['display'] = template
        note['fields'] = [{'label': f.get('label'), 'text': f.get('text'), 'unit': f.get('unit')} for f in result['fields']]
    elif kind == 'dial':
        try:
            cal = calibration.from_reading(result, image.shape, sha(raw), unit=unit)
        except calibration.CalibrationError as error:
            raise RegistryError('No scale could be proposed from this capture (%s). Use: GAUGES.sh scale --action ... '
                                '--min ... --max ... --unit ... --by ...' % error)
        entry['calibration'] = cal
        note.update(reading=result.get('value'), unit=cal.get('unit'))
    else:
        raise RegistryError('Neither a dial nor a display was found in this capture; nothing to propose')
    entry['proposal'] = note
    atomic_json(out_dir / 'proposal.json', entry)
    return out_dir / 'proposal.json', entry


def describe(entry):
    where = 'channel=%s%s' % (entry.get('channel') or '*', (' mission=%s' % entry['mission']) if entry.get('mission') else '')
    state = ('approved by %s' % ((entry.get('calibration') or entry).get('approved_by'))) if approved(entry) else 'NOT APPROVED'
    cal = entry.get('calibration')
    if cal is not None:
        values = [r['value'] for r in (cal.get('arc') or {}).get('table') or []] + [a['value'] for a in cal.get('anchors') or []]
        what = 'dial scale %.4g..%.4g %s (%s)' % (min(values), max(values), cal.get('unit') or 'no unit', cal.get('source'))
    elif entry.get('display'):
        what = 'display: ' + ', '.join('%s [%s]' % (f.get('label') or '?', f.get('unit') or '?') for f in entry['display']['fields'])
    else:
        what = 'reader fixed to %s' % entry.get('instrument')
    return '%-30s %s | %s | %s' % (entry['action_name'], where, what, state)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Commissioned instrument registry')
    parser.add_argument('--registry', default=str(DEFAULT_REGISTRY))
    parser.add_argument('--data', default=os.environ.get('MISSION_SPOOL', str(Path.home() / 'autowalk-ai-data')))
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('list')

    def selectors(a, required=True):
        a.add_argument('--action', required=required)
        a.add_argument('--channel'); a.add_argument('--group-prefix'); a.add_argument('--mission')
    a = sub.add_parser('type'); selectors(a)
    a.add_argument('--instrument', required=True, choices=INSTRUMENTS); a.add_argument('--by', required=True)
    a = sub.add_parser('propose'); selectors(a, required=False)
    a.add_argument('--image'); a.add_argument('--job'); a.add_argument('--unit'); a.add_argument('--out')
    a.add_argument('--instrument', choices=INSTRUMENTS)
    a = sub.add_parser('approve')
    a.add_argument('--proposal', required=True); a.add_argument('--by', required=True)
    a.add_argument('--unit'); a.add_argument('--secondary-unit', action='append', default=[])
    a = sub.add_parser('scale'); selectors(a)
    a.add_argument('--min', type=float, required=True); a.add_argument('--max', type=float, required=True)
    a.add_argument('--unit', required=True); a.add_argument('--by', required=True)
    a.add_argument('--secondary-unit', action='append', default=[])
    a = sub.add_parser('remove'); selectors(a)
    args = parser.parse_args(argv)
    who = (getattr(args, 'by', None) or '').strip()
    if hasattr(args, 'by') and not who:
        raise RegistryError('--by needs the name of the person who checked this')
    if args.command == 'list':
        document = load(args.registry)
        print('Registry: %s (%d entr%s)' % (args.registry, len(document['gauges']), 'y' if len(document['gauges']) == 1 else 'ies'))
        for entry in document['gauges']:
            print(' ', describe(entry))
        return 0
    if args.command == 'type':
        entry = {'action_name': args.action, 'channel': args.channel, 'group_prefix': args.group_prefix,
                 'mission': args.mission, 'instrument': args.instrument,
                 'approved': True, 'approved_by': who, 'approved_at': utcnow()}
        _put(args.registry, entry)
        print('APPROVED:', describe(entry))
        return 0
    if args.command == 'propose':
        image, action, channel = args.image, args.action, args.channel
        if args.job:
            from .store import Store
            store = Store(args.data)
            job = store.job(args.job)
            if job is None:
                raise RegistryError('No such queued capture: %s' % args.job)
            image = str(store.root / job['image_path'])
            action = action or job['metadata'].get('action_name')
            channel = channel or job['metadata'].get('channel')
        if not image or not action:
            raise RegistryError('propose needs --job, or --image together with --action')
        path, entry = propose(image, action, channel, args.group_prefix, args.unit, args.out, args.instrument, args.mission)
        note = entry['proposal']
        print('PROPOSAL (not yet used):', describe(entry))
        if entry['instrument'] == 'display':
            for field in note['fields']:
                print('   %-28s %s %s' % (field['label'] or '(no label)', field['text'], field['unit'] or '(no unit)'))
        else:
            print('Reading of the reference capture: %s %s (%s)' % (note['reading'], note['unit'] or '(no unit)', note['status']))
        print('Open the marked image and compare it with the real instrument:', note['marked_image'])
        print('If every field, unit and value is right:')
        print('  bash GAUGES.sh approve --proposal %s --by "YOUR NAME"' % path)
        return 0
    if args.command == 'approve':
        entry = read_json(args.proposal)
        entry.pop('proposal', None)
        if entry.get('calibration') is not None:
            _vision_path()
            from gauge_reader import calibration
            cal = entry['calibration']
            if args.unit:
                cal['unit'] = args.unit
            if args.secondary_unit:
                cal['secondary_units'] = list(args.secondary_unit)
            if not cal.get('unit'):
                raise RegistryError('The proposal has no unit; add --unit (for example --unit bar)')
            calibration.validate(cal)
            cal.update(approved=True, approved_by=who, approved_at=utcnow())
        else:
            if any(not f.get('unit') for f in (entry.get('display') or {}).get('fields') or []):
                raise RegistryError('A display field has no unit. Edit the "unit" in %s (for example "A"), then approve again'
                                    % args.proposal)
            entry.update(approved=True, approved_by=who, approved_at=utcnow())
        _put(args.registry, entry)
        print('APPROVED:', describe(entry))
        return 0
    if args.command == 'scale':
        _vision_path()
        from gauge_reader import calibration
        cal = calibration.from_scale(args.min, args.max, args.unit, args.secondary_unit)
        cal.update(approved=True, approved_by=who, approved_at=utcnow())
        entry = {'action_name': args.action, 'channel': args.channel, 'group_prefix': args.group_prefix,
                 'mission': args.mission, 'instrument': 'dial', 'calibration': cal}
        _put(args.registry, entry)
        print('APPROVED:', describe(entry))
        return 0
    if args.command == 'remove':
        document = load(args.registry)
        target = {'action_name': args.action, 'channel': args.channel, 'group_prefix': args.group_prefix,
                  'mission': args.mission}
        kept = [e for e in document['gauges'] if selector(e) != target]
        if len(kept) == len(document['gauges']):
            raise RegistryError('No such registry entry')
        document['gauges'] = kept
        _save(args.registry, document)
        print('Removed. Previous registry kept as %s.previous' % args.registry)
        return 0
    return 2


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (RegistryError, OSError, ValueError) as error:
        print('ERROR:', error, file=sys.stderr)
        sys.exit(2)
