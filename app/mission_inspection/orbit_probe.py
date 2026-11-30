"""Read-only Orbit v0 run and image proof, independent of the DAQ collector (Python 3.8+)."""
import argparse
import binascii
import getpass
import json
import os
import socket
import ssl
import struct
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote, urlsplit

from .orbit import API, IMAGE_LIMIT, OrbitClient, OrbitContractError, OrbitHTTPError, _resolve, _millis
from .store import Store, CapacityError
from .util import atomic_bytes, atomic_json, image_extension, read_json, sha, utcnow

RUN_FIELDS = ('uuid', 'runType', 'startTime', 'endTime', 'missionName', 'missionStatus',
              'robotHostname', 'robotSerial', 'robotNickname', 'actionCount', 'pendingActionCount')
DERIVED_CHANNELS = ('project-gauge-ai/reading', 'project-gauge-ai/marked-image')
MAX_RELATIONS = 10000
ROOT = Path(__file__).resolve().parents[1]


def origin(value):
    p = urlsplit(value)
    if (p.scheme != 'https' or not p.hostname or p.username is not None or p.password is not None
            or p.path not in ('', '/') or p.query or p.fragment or '\\' in value
            or any(ord(c) < 33 for c in value) or p.port == 0):
        raise ValueError('Use only the Orbit HTTPS origin (no path, user info, or token).')
    return value.rstrip('/')


def identifier(value, name):
    if not isinstance(value, str) or not value.strip() or len(value) > 512 or value in ('.', '..') or any(
            c in '/?#\\' or ord(c) < 32 for c in value):
        raise OrbitContractError('Invalid or missing ' + name)
    return value


def transport(config, report):
    p = urlsplit(config['url'])
    report['stage'] = 'tcp_connect'
    with socket.create_connection((p.hostname, p.port or 443), timeout=10) as sock:
        report['tcp_connected'] = True
        report['stage'] = 'tls_verify'
        context = ssl.create_default_context(cafile=config.get('ca_file') or None)
        with context.wrap_socket(sock, server_hostname=p.hostname) as secured:
            report['verified_tls'] = secured.version()


def make_client(config):
    if config.get('token_file'):
        return OrbitClient(config)
    if not sys.stdin.isatty():
        raise ValueError('Use an interactive terminal for the hidden token prompt, or supply --token-file.')
    secret = getpass.getpass('Orbit API token (hidden, not saved): ').strip()
    if not secret or any(c.isspace() for c in secret):
        raise ValueError('Enter one Orbit API token.')
    # Both supported hosts use Linux. Anonymous inode, no named credential to clean up on exit.
    with tempfile.TemporaryFile('w+b') as f:
        f.write(secret.encode())
        f.flush()
        return OrbitClient(dict(config, token_file='/proc/self/fd/%d' % f.fileno()))


def check_schema(client, report, spec_file):
    try:
        spec = read_json(spec_file) if spec_file else client.get_json(API + 'docs/spec')
    except OrbitHTTPError as e:
        if spec_file or e.status not in (403, 404, 405):
            raise
        report['contract'] = {'source': 'documented v0; validating actual responses', 'spec_http': e.status}
        return
    except OrbitContractError:
        if spec_file:
            raise
        # Some legacy instances serve Swagger HTML, or an SPA shell, at this address.
        report['contract'] = {'source': 'documented v0; validating actual responses', 'spec_json': False}
        return
    if not isinstance(spec, dict) or not isinstance(spec.get('paths'), dict):
        raise OrbitContractError('Provided API description has no paths; cannot verify the read contract')
    paths = {(k[7:] if k.startswith('/api/v0/') else k).rstrip('/'): v for k, v in spec['paths'].items()}
    for key, params in (('/runs', {'types', 'orderBy', 'limit'}), ('/runs/{runUuid}', set()),
                        ('/run_events', {'runUuid', 'limit'}), ('/run_captures', {'runEventUuid', 'limit'})):
        item = _resolve(spec, paths.get(key, {}))
        op = _resolve(spec, item.get('get', {}))
        actual = {_resolve(spec, x).get('name') for x in item.get('parameters', []) + op.get('parameters', [])}
        if not op or not params <= actual:
            raise OrbitContractError('Instance spec lacks the documented GET or query fields for ' + key)
    report['contract'] = {'source': 'local OpenAPI' if spec_file else 'instance OpenAPI',
                          'api_version': spec.get('info', {}).get('version')}


def envelope(response):
    rows, total = response.get('resources'), response.get('total')
    if (not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows)
            or type(total) is not int or total < len(rows) or response.get('offset', 0) != 0):
        raise OrbitContractError('Unexpected Orbit list shape: expected first-page resources and integer total')
    return rows, total


def linked_rows(client, resource, field, identity):
    # Legacy v0 advertises limit, not offset, on filtered events/captures. Retry with the
    # real total if necessary and fail closed if Orbit caps a response or is still changing.
    params = {field: identity, 'limit': 100}
    rows, total = envelope(client.get_json(API + resource + '/', params))
    if total > MAX_RELATIONS:
        raise OrbitContractError(resource + ': selected relationship exceeds the bounded proof limit')
    if len(rows) != total:
        params['limit'] = total
        rows, total = envelope(client.get_json(API + resource + '/', params))
        if len(rows) != total or total > MAX_RELATIONS:
            raise OrbitContractError(resource + ': truncated relationship; complete coverage cannot be proved')
    ids = set()
    for row in rows:
        k = identifier(row.get('uuid'), resource + ' uuid')
        if row.get(field) != identity or k in ids:
            raise OrbitContractError(resource + ': parent mismatch or duplicate identity')
        ids.add(k)
    return rows


def completed(run):
    if run.get('runType') != 'mission' or not run.get('endTime'):
        return False
    if _millis(run['endTime']) < _millis(run.get('startTime')):
        raise OrbitContractError('Mission endTime precedes startTime')
    return True


def summary(run):
    return {k: run.get(k) for k in RUN_FIELDS if k in run}


def image_kind(data):
    """Check a complete image container. Transport proof does not claim readability of an instrument."""
    ext = image_extension(data)
    if ext == '.png':
        pos, header, idat = 8, False, False
        while pos + 12 <= len(data):
            n = int.from_bytes(data[pos:pos + 4], 'big')
            end = pos + 8 + n
            if end + 4 > len(data):
                break
            typ = data[pos + 4:pos + 8]
            if binascii.crc32(data[pos + 4:end]) & 0xffffffff != int.from_bytes(data[end:end + 4], 'big'):
                break
            if not header:
                if typ != b'IHDR' or n != 13 or not all(struct.unpack('>II', data[pos + 8:pos + 16])):
                    break
                header = True
            if typ == b'IDAT' and n:
                idat = True
            if typ == b'IEND' and n == 0 and idat and end + 4 == len(data):
                return 'png'
            pos = end + 4
        raise OrbitContractError('Truncated or invalid PNG container')
    if ext == '.jpg':
        pos, frame = 2, False
        while pos + 4 < len(data) and data[pos] == 255:
            while pos < len(data) and data[pos] == 255:
                pos += 1
            if pos + 3 >= len(data):
                break
            marker = data[pos]
            n = int.from_bytes(data[pos + 1:pos + 3], 'big')
            if n < 2 or pos + 1 + n > len(data):
                break
            if marker in (192,193,194,195,197,198,199,201,202,203,205,206,207) and n >= 8:
                frame = all(struct.unpack('>HH', data[pos + 4:pos + 8]))
            if marker == 218:
                if frame and data.rfind(b'\xff\xd9') > pos + n + 1:
                    return 'jpeg'
                break
            pos += 1 + n
        raise OrbitContractError('Truncated or invalid JPEG container')
    return None


def binding_for(metadata, mapping):
    hits = []
    for rule in mapping.get('bindings', []):
        if rule.get('approved') is not True or not str(rule.get('approved_by') or '').strip():
            continue
        if not metadata['channel'] or rule.get('channel') != metadata['channel']:
            continue
        if rule.get('group_name'):  # DAQ action groups are not Orbit run names.
            continue
        if rule.get('orbit_site_element_uuid'):
            if rule['orbit_site_element_uuid'] != metadata.get('orbit_site_element_uuid'):
                continue
        elif rule.get('orbit_action_uuid'):
            if rule['orbit_action_uuid'] != metadata['orbit_action_uuid']:
                continue
        elif (rule.get('globally_unique_action') is not True or not rule.get('action_name')
              or rule['action_name'] != metadata['action_name']):
            continue
        hits.append(rule.get('element_id'))
    return hits[0] if len(hits) == 1 and isinstance(hits[0], str) and hits[0].strip() else None


def isolated_store(base, origin_url, run_uuid):
    parent = Path(base).expanduser().resolve()
    spool = (parent / ('orbit-history-' + sha((origin_url + '\n' + run_uuid).encode())[:24])).resolve()
    live = Path(os.environ.get('MISSION_SPOOL', '~/autowalk-ai-data')).expanduser().resolve()
    if spool == live or live in spool.parents or spool in live.parents:
        raise ValueError('Choose an import parent outside the live DAQ spool.')
    tag = {'origin': origin_url, 'run_uuid': run_uuid, 'mode': 'orbit_history_replay'}
    marker = spool / 'orbit_history.json'
    if spool.exists() and (not marker.is_file() or read_json(marker) != tag):
        raise ValueError('Import directory is not the isolated replay for this origin and run.')
    spool.mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_json(marker, tag)
    return Store(spool)


def capture_metadata(client, run, event, cap):
    return {'provenance': 'orbit_history_replay', 'orbit_origin': client.url,
            'orbit_run_uuid': run['uuid'], 'orbit_run_event_uuid': event['uuid'],
            'orbit_capture_uuid': cap['uuid'], 'orbit_action_uuid': event.get('actionUuid'),
            'orbit_site_element_uuid': event.get('siteElementUuid') or cap.get('siteElementUuid'),
            'timestamp': cap.get('time'), 'timestamp_clock': 'orbit_api_utc',
            'orbit_created_at': cap.get('createdAt'), 'action_name': event.get('actionName'),
            'channel': cap.get('channelName'), 'robot_serial': run.get('robotSerial'),
            'robot_hostname': run.get('robotHostname'), 'mission_name': run.get('missionName'),
            'event_type': event.get('eventType'), 'alignment_status': 'NOT_REPORTED'}


def import_image(store, data, meta, kind, mapping, row):
    key = 'orbit-history:' + sha(meta['orbit_origin'].encode())[:24] + ':' + meta['orbit_capture_uuid']
    target = binding_for(meta, mapping) if row['eligible_for_binding'] else None
    if target:
        row['job_id'], _ = store.enqueue(key, data, dict(meta, element_id=target), mode='replay')
        job = store.job(row['job_id'])
        if job['metadata'].get('element_id') != target:
            raise OrbitContractError('Imported target changed. Use a fresh isolated import parent for a new binding.')
        row['element_id'] = target
        return
    # Preserve unbound evidence, but do not let an unreviewed image become an inference job.
    import shutil
    p = store.root / 'unbound' / (sha(key.encode())[:32] + ('.jpg' if kind == 'jpeg' else '.png'))
    if p.exists() and sha(p.read_bytes()) != row['sha256']:
        raise OrbitContractError('Previously imported capture now has different bytes')
    if not p.exists():
        if shutil.disk_usage(store.root).free - len(data) < store.disk_reserve:
            raise CapacityError('Replay import would cross the disk reserve')
        atomic_bytes(p, data)
    store.record(key, 'orbit_history_unbound', dict(meta, image_path=str(p.relative_to(store.root)), sha256=row['sha256']))
    row['unbound_path'] = str(p.relative_to(store.root))


def verify_run(client, run, report, opts):
    run_id = run['uuid']
    report['selected_run'] = summary(run)
    if not completed(run):
        raise OrbitContractError('Selected run is not an ended mission')
    if opts.robot_serial and run.get('robotSerial') != opts.robot_serial:
        raise OrbitContractError('Selected run does not belong to the requested robot serial')
    store = isolated_store(opts.import_spool, client.url, run_id) if opts.import_spool else None
    if store:
        report['replay_spool'] = str(store.root)
    bindings = read_json(opts.bindings) if opts.bindings else {'bindings': []}
    if not isinstance(bindings, dict) or not isinstance(bindings.get('bindings'), list) or not all(
            isinstance(b, dict) for b in bindings['bindings']):
        raise ValueError('Bindings must contain a list of reviewed binding objects.')
    metrics = dict(events=0, captures=0, missing_data_url=0, payloads_downloaded=0,
                   non_image_payloads=0, images=0, inspection_image_candidates=0, replay_jobs=0)
    report['coverage'], report['captures'] = metrics, []
    native = {'status': 'checking', 'by_run_event_uuid': {}, 'native_ui_rendering': 'unverified',
              'note': 'Observed API channel names prove presence in this run/event only; not display or association to a specific original.'}
    report['derived_channel_evidence'] = native
    report['stage'] = 'linked_events'
    events = linked_rows(client, 'run_events', 'runUuid', run_id)
    metrics['events'] = len(events)
    seen = set()
    for event in events:
        report['stage'] = 'linked_captures'
        report['checking_event_uuid'] = event['uuid']
        caps = linked_rows(client, 'run_captures', 'runEventUuid', event['uuid'])
        # Some versions omit embedded dataCaptures. When present they may only be a
        # preview; every embedded identity must belong to the full filtered listing.
        embedded = event.get('dataCaptures')
        if embedded is not None:
            if not isinstance(embedded, list):
                raise OrbitContractError('Unexpected RunEvent dataCaptures shape')
            listed = {c['uuid'] for c in caps}
            for c in embedded:
                if (not isinstance(c, dict) or c.get('uuid') not in listed
                        or c.get('runEventUuid', event['uuid']) != event['uuid']):
                    raise OrbitContractError('Embedded capture is inconsistent with the selected event')
        metrics['captures'] += len(caps)
        for cap in caps:
            if cap['uuid'] in seen:
                raise OrbitContractError('Capture UUID appears under more than one event')
            seen.add(cap['uuid'])
            meta = capture_metadata(client, run, event, cap)
            row = dict(run_event_uuid=event['uuid'], capture_uuid=cap['uuid'], action=meta['action_name'],
                       channel=meta['channel'], orbit_action_uuid=meta['orbit_action_uuid'],
                       orbit_site_element_uuid=meta['orbit_site_element_uuid'], event_type=meta['event_type'])
            report['captures'].append(row)
            if meta['channel'] in DERIVED_CHANNELS:
                native['by_run_event_uuid'].setdefault(event['uuid'], {}).setdefault(meta['channel'], []).append(cap['uuid'])
            if not cap.get('dataUrl'):
                row['kind'] = 'no_data_url'
                metrics['missing_data_url'] += 1
                continue
            report['stage'] = 'image_download'
            report['checking_capture_uuid'] = cap['uuid']
            data = client.get_bytes(cap['dataUrl'], limit=IMAGE_LIMIT)
            metrics['payloads_downloaded'] += 1
            row.update(bytes=len(data), sha256=sha(data))
            if not data or data.lstrip().lower().startswith((b'<!doctype html', b'<html')):
                raise OrbitContractError('Empty payload or HTML page in place of the requested capture data')
            kind = image_kind(data)
            if not kind and urlsplit(cap['dataUrl']).path.lower().endswith(('.png', '.jpg', '.jpeg')):
                raise OrbitContractError('Image URL did not supply a supported image container')
            row['kind'] = kind or 'non_image'
            if not kind:
                metrics['non_image_payloads'] += 1
                continue
            metrics['images'] += 1
            eligible = (meta['event_type'] == 'daq' and isinstance(meta['channel'], str) and bool(meta['channel'])
                        and not meta['channel'].startswith('project-gauge-ai/'))
            row['eligible_for_binding'] = eligible
            metrics['inspection_image_candidates'] += int(eligible)
            if store and eligible:
                report['stage'] = 'local_replay_import'
                import_image(store, data, meta, kind, bindings, row)
                metrics['replay_jobs'] += int('job_id' in row)
    report.pop('checking_event_uuid', None)
    report.pop('checking_capture_uuid', None)
    report['all_listed_relations_checked'] = True
    native['status'] = 'observed' if native['by_run_event_uuid'] else 'not_observed'
    native['channels'] = {ch: ('observed' if any(ch in g for g in native['by_run_event_uuid'].values())
                               else 'not_observed') for ch in DERIVED_CHANNELS}
    if not metrics['images']:
        raise OrbitContractError('No supported PNG/JPEG image bytes in the selected mission')
    if not metrics['inspection_image_candidates']:
        raise OrbitContractError('Images exist, but no eligible DAQ inspection image/channel was proved')
    report['stage'] = 'selected_run_image_access_verified'
    report['image_read_verified'] = True


def probe(client, report, opts):
    report['stage'] = 'authenticate'
    response = client.get_bytes(API + 'api_token/authenticate')
    if response.lstrip().startswith(b'<'):
        raise OrbitContractError('Authentication endpoint returned markup (possible browser sign-in page)')
    report['token_authenticated'] = True
    report['stage'] = 'inspect_api_contract'
    check_schema(client, report, opts.spec_file or client.config.get('spec_file'))
    if opts.run_uuid:
        key = identifier(opts.run_uuid, 'run UUID')
        report['stage'] = 'selected_run_read'
        run = client.get_json(API + 'runs/' + quote(key, safe=''))
        if run.get('uuid') != key:
            raise OrbitContractError('Selected Run identity mismatch')
        verify_run(client, run, report, opts)
        return
    report['stage'] = 'list_mission_runs'
    params = {'types': 0, 'orderBy': 'newest', 'limit': opts.limit}
    if opts.robot_serial:
        params['robotSerial'] = opts.robot_serial
    rows, total = envelope(client.get_json(API + 'runs/', params))
    completed_runs = []
    for run in rows:
        if opts.robot_serial and run.get('robotSerial') != opts.robot_serial:
            raise OrbitContractError('Orbit returned a run outside the requested robot serial')
        if completed(run):
            identifier(run.get('uuid'), 'run uuid')
            completed_runs.append(summary(run))
    report.update(stage='run_list_read', recent_completed_missions=completed_runs,
                  list_rows_checked=len(rows), total_matching_before_completed_filter=total,
                  note='Choose the matching robot, mission, and time. Rerun with --run-uuid UUID to prove image access.')


def arguments(argv):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--url', help='Orbit HTTPS origin (or enter interactively)')
    p.add_argument('--orbit-config', help='Existing Orbit JSON config (defaults to config/orbit.json if present)')
    p.add_argument('--ca-file', help='PEM file of trusted CA(s) for the Orbit hostname')
    p.add_argument('--token-file', help='Optional private mode-600 file; otherwise token prompt is hidden')
    p.add_argument('--tls-only', action='store_true', help='Check TCP and certificate without a token')
    p.add_argument('--spec-file', help='Optional trusted OpenAPI JSON for this installation')
    p.add_argument('--robot-serial', help='Restrict recent runs or validate selected mission robot')
    p.add_argument('--run-uuid', help='Exact UUID selected after reviewing runs')
    p.add_argument('--limit', type=int, default=30, help='Recent mission run list size (1-1000)')
    p.add_argument('--import-spool', help='Explicit local replay import parent (outside the live spool); requires --run-uuid')
    p.add_argument('--bindings', help='Optional reviewed binding JSON for replay import; unbound images are retained')
    p.add_argument('--report', help='Optional local JSON report file; default is stdout only')
    opts = p.parse_args(argv)
    if opts.import_spool and not opts.run_uuid or opts.bindings and not opts.import_spool:
        p.error('--import-spool requires --run-uuid; --bindings requires --import-spool')
    if not 1 <= opts.limit <= 1000:
        p.error('--limit must be 1..1000')
    if opts.tls_only and (opts.run_uuid or opts.import_spool):
        p.error('--tls-only cannot request run inspection/import')
    return opts


def settings(opts):
    file = Path(opts.orbit_config).expanduser() if opts.orbit_config else ROOT / 'config/orbit.json'
    # Never borrow credentials from a different origin just because it is in the machine's config.
    cfg = read_json(file) if opts.orbit_config or (not opts.url and file.is_file()) else {}
    if not isinstance(cfg, dict):
        raise ValueError('Orbit config must be a JSON object.')
    if opts.url and cfg.get('url') and origin(opts.url) != origin(cfg['url']):
        raise ValueError('Explicit URL and credential config origin disagree; use a separate config.')
    for k in ('ca_file', 'token_file', 'spec_file'):
        if cfg.get(k):
            cfg[k] = str((file.parent / Path(cfg[k]).expanduser()).resolve())
    addr = opts.url or cfg.get('url')
    if not addr:
        if not sys.stdin.isatty():
            raise ValueError('Specify --url with the Orbit HTTPS origin.')
        addr = input('Orbit HTTPS origin: ').strip()
    cfg['url'] = origin(addr)
    if opts.ca_file:
        cfg['ca_file'] = str(Path(opts.ca_file).expanduser())
    if opts.token_file:
        cfg['token_file'] = str(Path(opts.token_file).expanduser())
    return cfg


def main(argv=None):
    opts = arguments(argv)
    report = dict(at=utcnow(), stage='configuration', verified_tls=False, tcp_connected=False,
                  token_authenticated=False, image_read_verified=False, orbit_writes=0, robot_writes=0)
    code = 0
    try:
        cfg = settings(opts)
        report['origin'] = cfg['url']
        transport(cfg, report)
        if opts.tls_only:
            report['stage'] = 'verified_tls_only'
        else:
            report['stage'] = 'load_token'
            probe(make_client(cfg), report, opts)
    except (KeyboardInterrupt, EOFError):
        report['error'] = 'Cancelled; no further requests.'
        code = 2
    except OrbitHTTPError as e:
        report['http_status'] = e.status
        report['error'] = {401: 'Unauthorized: token missing, invalid or expired for this instance.',
                           403: 'Forbidden: this account/token cannot read this resource.',
                           404: 'Resource or v0 endpoint not found; verify selected ID and installed API.'}.get(
                               e.status, 'Orbit rejected the request; see http_status.')
        code = 2
    except ssl.SSLCertVerificationError:
        report['error'] = 'Certificate verification failed: check hostname, trusted CA and local clock.'
        code = 2
    except (ValueError, OrbitContractError, CapacityError) as e:
        report['error'] = str(e) if type(e) in (ValueError, OrbitContractError, CapacityError) else 'Invalid local configuration or API record.'
        code = 2
    except Exception as e:
        report['error'] = type(e).__name__ + ': check connectivity, TLS, local files and the installed API for this stage.'
        code = 2
    if opts.report:
        try:
            atomic_json(opts.report, report)
        except OSError:
            report['report_save_failed'] = True
            code = 2
    print(json.dumps(report, indent=2, ensure_ascii=True))
    return code


if __name__ == '__main__':
    sys.exit(main())
