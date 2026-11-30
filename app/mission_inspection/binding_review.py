"""Match observed inspection photos to configured instruments without changing calibration."""
import argparse
import collections
import contextlib
import json
import os
import sqlite3
import sys
import uuid
from pathlib import Path

from .util import atomic_bytes, atomic_json, confined, lock, read_json, utcnow


def samples(root):
    """The newest available original for each observed identity, including distinct DAQ groups."""
    queue = root / 'queue.sqlite3'
    result = {}
    if queue.is_file():
        with contextlib.closing(sqlite3.connect(queue.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            for ident, image, meta in db.execute(
                    "SELECT id,image_path,metadata FROM jobs WHERE mode='live' ORDER BY created DESC,id"):
                m = json.loads(meta)
                source, action, channel = (m.get(k) for k in ('provenance', 'action_name', 'channel'))
                if source not in ('live_daq_store', 'live_orbit') or not isinstance(channel, str) or not channel or channel.startswith('project-gauge-ai/'):
                    continue
                site = m.get('orbit_site_element_uuid') if source == 'live_orbit' else None
                if not site and not action:
                    continue
                group = m.get('group_name') if source == 'live_daq_store' else None
                key = (source, site or '', '' if site else action, channel, group or '')
                if key in result:
                    continue
                path = confined(root, image)
                if path.suffix in ('.jpg', '.png') and path.is_file():
                    result[key] = (ident, path, m)
    return list(result.values())


def overlap(a, b):
    """Return True if both selectors could claim this identity in the worker."""
    if a.get('channel') != b.get('channel'):
        return False
    sa, sb = (x.get('orbit_site_element_uuid') for x in (a, b))
    if sa and sb:
        return sa == sb
    if a.get('action_name') != b.get('action_name'):
        return False
    ga, gb = (x.get('group_name') for x in (a, b))
    # Orbit capture metadata does not carry a DAQ group.
    if sa or sb:
        return not (ga or gb)
    return not (ga and gb and ga != gb)


def review(cfg, spool, list_only=False, ask=input, emit=print):
    examples = samples(Path(spool))
    if not examples:
        emit('No observed live inspection images with a usable identity. Run RECOVER_MISSION.sh '
             'for a completed mission, or wait for a connected collector. No bindings changed.')
        return 0
    directory = Path(cfg['legacy_root']) / 'config'
    assets = read_json(directory / 'assets.json')['assets']
    profiles = read_json(directory / 'profiles.json')
    counts = collections.Counter(a.get('element_id') for a in assets)
    valid = set()
    emit('Configured instruments (choose by physical identity; do not use an expected reading):')
    for asset in assets:
        element, profile_id = (asset.get(k) for k in ('element_id', 'profile_id'))
        profile = profiles.get(profile_id, {})
        if element and counts[element] == 1 and profile.get('reader'):
            valid.add(element)
        emit('  element_id=%s | asset_id=%s | profile=%s | reader=%s | unit=%s%s' % (
            element, asset.get('asset_id'), profile_id, profile.get('reader'), profile.get('unit'),
            '' if element in valid else ' | unavailable: missing profile or ambiguous element'))
    target = Path(cfg['bindings'])
    old = target.read_bytes()  # SETUP creates this file. Refuse to replace a missing or malformed registry.
    mapping = json.loads(old)
    existing = mapping['bindings']
    if not isinstance(existing, list) or not all(isinstance(row, dict) for row in existing):
        raise ValueError('Expected a bindings list of objects in %s' % target)
    additions = []
    operator = ''
    emit('Inspect each original before selecting. Gallery links assume DASHBOARD.sh and a local SSH tunnel. '
         'Binding an identity does not approve a reader, gauge scale, ROI or calibration.')
    emit('An exact DAQ group applies only while that group name matches. Later runs with new groups need review '
         'unless the action/channel is verified to identify the same physical instrument everywhere.')
    for ident, path, m in examples:
        action, channel, group = (m.get(k) for k in ('action_name', 'channel', 'group_name'))
        site = m.get('orbit_site_element_uuid') if m['provenance'] == 'live_orbit' else None
        selector = {'action_name': action, 'channel': channel}
        if site:
            selector['orbit_site_element_uuid'] = site
        elif group:
            selector['group_name'] = group
        emit('\n%s action=%r channel=%r group=%r site_element=%r\n  original: %s\n  gallery: http://127.0.0.1:18783/image/%s' %
             (m['provenance'], action, channel, group, site, path, ident))
        conflicts = [x for x in existing + additions if overlap(selector, x)]
        if conflicts:
            emit('Existing or staged selector(s) overlap; skipped: %s' %
                 ', '.join(str(x.get('element_id') or '<unassigned>') for x in conflicts))
            continue
        if list_only or not valid:
            continue
        element = ask('Type its exact configured element_id [Enter to skip]: ').strip()
        if not element:
            continue
        if element not in valid:
            emit('Unknown, ambiguous or unconfigured element_id; skipped.')
            continue
        if not site:
            related = [(other_id, other_path, other.get('group_name')) for other_id, other_path, other in examples
                       if other_id != ident and other.get('action_name') == action and other.get('channel') == channel]
            if related:
                emit('Before selecting UNIQUE, inspect the other originals with this action/channel:')
                for other_id, other_path, other_group in related:
                    emit('  group=%r %s | http://127.0.0.1:18783/image/%s' % (other_group, other_path, other_id))
            if group:
                scope = ask('Press Enter to use this exact DAQ group only; type UNIQUE only if this action/channel '
                            'identifies the same instrument across ALL monitored missions and groups: ').strip()
            else:
                scope = ask('No group or stable Orbit element. Type UNIQUE only if this action/channel identifies '
                            'the same instrument across ALL monitored missions and groups [Enter to skip]: ').strip()
            if scope == 'UNIQUE':
                selector.pop('group_name', None)
                selector['globally_unique_action'] = True
            elif scope or not group:
                emit('No verified scope; skipped.')
                continue
        if any(overlap(selector, x) for x in existing + additions):
            emit('Selected scope overlaps an existing or staged selector; skipped.')
            continue
        if not operator:
            operator = ask('Name or ID of the operator who inspected the original [Enter to skip]: ').strip()
        if not operator:
            emit('No reviewer supplied; skipped.')
            continue
        additions.append(dict(selector, element_id=element, approved=True, approved_by=operator,
                              approved_at=utcnow(), sample_job_id=ident))
    if not additions:
        emit('No bindings changed.')
        return 0
    emit('\nProposed additions:\n' + json.dumps(additions, ensure_ascii=False, indent=2))
    if ask('Type SAVE to approve exactly these additions [Enter to cancel]: ').strip() != 'SAVE':
        emit('Cancelled; no bindings changed.')
        return 0
    with lock(target.with_name(target.name + '.review.lock')):
        if target.read_bytes() != old:
            raise RuntimeError('Bindings changed during review; rerun to review the current file.')
        backup = target.with_name(target.name + '.bak-' + uuid.uuid4().hex[:12])
        atomic_bytes(backup, old)
        atomic_json(target, dict(mapping, bindings=existing + additions))
    emit('Saved %d reviewed binding(s) to %s; original backup: %s' % (len(additions), target, backup))
    return len(additions)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, epilog='Run on Core I/O after recovering or collecting live originals. '
                                     'A group-specific binding may need review again if a later run uses a new group.')
    parser.add_argument('--config', type=Path, default=Path(__file__).resolve().parents[1] / 'config/local.json')
    parser.add_argument('--spool', type=Path, default=Path(os.environ.get('MISSION_SPOOL', '~/autowalk-ai-data')).expanduser())
    parser.add_argument('--list', action='store_true', help='list configured instruments and observed originals without writing')
    args = parser.parse_args(argv)
    try:
        review(read_json(args.config), args.spool, args.list)
    except (KeyboardInterrupt, EOFError):
        print('Review interrupted.', file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error) as error:
        print('Review stopped: %s' % error, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
