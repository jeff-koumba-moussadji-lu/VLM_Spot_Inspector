"""Setup and lifecycle for additive Autowalk processing. Never controls robot motion."""
import getpass
import json
import os
import sys
import time
from pathlib import Path
from .util import atomic_json, atomic_bytes, read_json, clean_error, utcnow

ROOT = Path(__file__).parents[1]
DEFAULT_CONFIG = ROOT / 'config' / 'local.json'


def configure(path=DEFAULT_CONFIG):
    path = Path(path).resolve()
    if path.exists():
        raise RuntimeError('Configuration already exists: %s. Edit it or choose another --config.' % path)
    route = (input('Capture source [daq / orbit] (default daq): ').strip() or 'daq').lower()
    if route not in ('daq', 'orbit'):
        raise ValueError('Choose daq or orbit')
    cfg = {'source': route, 'legacy_root': '/data/home/spot/coreio-standalone-v2',
           'bindings': str(path.parent / 'bindings.json'), 'strategy': 'hybrid',
           'timeout': 240, 'interval': 5, 'epoch': 'autowalk-ai-v2'}
    cfg['legacy_root'] = input('Installed reader directory [%s]: ' % cfg['legacy_root']).strip() or cfg['legacy_root']
    if route == 'daq':
        cfg['robot'] = input('Robot IP [192.168.50.3]: ').strip() or '192.168.50.3'
        cfg['username'] = input('Spot ROBOT account username (not SSH account): ').strip()
        if not cfg['username']:
            raise ValueError('Robot username required')
        cfg['publish_daq'] = True
    else:
        from urllib.parse import urlsplit
        url = input('Orbit HTTPS address (for example https://orbit.example): ').strip().rstrip('/')
        p = urlsplit(url)
        if p.scheme != 'https' or not p.hostname or p.username or p.path not in ('', '/') or p.query or p.fragment:
            raise ValueError('Provide only a valid HTTPS origin')
        token = getpass.getpass('Orbit API token (saved locally with mode 600): ').strip()
        if not token or '\n' in token:
            raise ValueError('Invalid token')
        token_path = path.parent / 'orbit-token'
        atomic_bytes(token_path, token.encode())
        os.chmod(token_path, 0o600)
        orbit = {'url': url, 'token_file': str(token_path), 'interval': 5}
        ca = input('Private CA PEM file, if required [leave empty for system CAs]: ').strip()
        if ca:
            orbit['ca_file'] = str(Path(ca).expanduser().resolve())
        cfg['orbit_config'] = str(path.parent / 'orbit.json')
        atomic_json(cfg['orbit_config'], orbit)
    if not Path(cfg['bindings']).exists():
        atomic_json(cfg['bindings'], {'bindings': []})
    atomic_json(path, cfg)
    print('Saved configuration:', path)
    print('Run CHECK.sh, then START.sh --capture-only. Collect one normal inspection to create exact bindings.')


def doctor(store, cfg):
    from .worker import model_idle
    from .util import memory
    report = {'at': utcnow(), 'python': sys.version, 'source': cfg['source'],
              'memory': memory(), 'checks': {}, 'ready': True}
    checks = report['checks']
    reader = cfg.get('reader', 'legacy')
    checks['reader'] = reader
    root = Path(cfg['legacy_root'])
    gauge = reader == 'gauge'
    if gauge:
        from .gauge_registry import vision_check
        checks['vision'] = vision_check()
        report['ready'] &= checks['vision'].get('ready') is True
    required = () if gauge else ('config/runtime.json',) if reader == 'general' else ('edge/hybrid.py', 'edge/pipeline.py', 'config/assets.json', 'config/profiles.json', 'config/runtime.json')
    for f in required:
        checks[f] = (root / f).is_file()
        report['ready'] &= checks[f]
    if cfg['source'] == 'orbit':
        from .orbit import OrbitClient
        try:
            checks['orbit'] = OrbitClient(read_json(cfg['orbit_config'])).preflight(store)
        except Exception as e:
            checks['orbit'] = {'error': clean_error(e)}; report['ready'] = False
    else:
        try:
            from bosdyn.api import data_acquisition_store_pb2 as pb
            from bosdyn.client.data_acquisition_store import DataAcquisitionStoreClient
            from .collector import sdk_query_fields
            checks['sdk'] = {'query_stored_captures': hasattr(DataAcquisitionStoreClient, 'query_stored_captures'),
                             'store_metadata': hasattr(DataAcquisitionStoreClient, 'store_metadata'),
                             'query_max_capture_id': hasattr(DataAcquisitionStoreClient, 'query_max_capture_id'),
                             'required_query_fields': all(sdk_query_fields(pb.QueryParameters).values())}
            report['ready'] &= all(checks['sdk'].values())
        except ImportError:
            checks['sdk'] = {'error': 'SDK unavailable; run INSTALL_BUNDLED_SDK.sh on Core I/O Python 3.8 ARM64'}
            report['ready'] = False
    try:
        if gauge:
            checks['model'] = 'not required by the gauge reader'
        else:
            runtime = read_json(root / 'config/runtime.json')
            model_idle(runtime.get('existing_vlm', {}).get('url', 'http://127.0.0.1:8080/v1'))
            checks['model'] = 'healthy, slots idle'
    except Exception as e:
        checks['model'] = clean_error(e); report['ready'] = False
    bindings = read_json(cfg['bindings']).get('bindings', []) if cfg.get('bindings') and Path(cfg['bindings']).exists() else []
    checks['reviewed_bindings'] = sum(bool(x.get('element_id')) and x.get('approved') is True and bool(str(x.get('approved_by','')).strip()) for x in bindings)
    if reader == 'legacy':
        report['ready'] &= checks['reviewed_bindings'] > 0
    elif gauge:
        from .gauge_registry import DEFAULT_REGISTRY, load as load_gauges, approved
        checks['commissioned_gauges'] = sum(1 for entry in load_gauges(cfg.get('gauges') or DEFAULT_REGISTRY)['gauges']
                                            if approved(entry))
        checks['uncommissioned_captures'] = 'Read automatically; unit and scale come from the dial text'
    else:
        checks['unbound_captures'] = 'Read visible fields with capture-scoped identity and provisional values'
    from .services import service_record, readiness
    record_path = service_record(store, 'collector')
    live_ready = record_path.exists() and readiness(store, 'collector', read_json(record_path))['ready']
    checks['collector_connected_and_polled'] = bool(live_ready)
    report['ready'] = bool(report['ready'] and live_ready)
    report['scope'] = 'Local stages plus collector readiness. Native Orbit display requires checking the actual inspection.'
    if cfg['source'] == 'daq':
        checks['orbit_access'] = 'Independent check: run CHECK_ORBIT.sh from this host.'
    atomic_json(store.root / 'preflight.json', report)
    print(json.dumps(report, indent=2))
    return report


def draft_live_bindings(store, cfg, output):
    """Capture identity inventory only. Never guesses a match by gauge type or expected value."""
    root = Path(cfg['legacy_root'])
    registry = read_json(root / 'config/assets.json')
    known = [a['element_id'] for a in registry['assets'] if a.get('element_id')]
    rows, seen = [], set()
    for j in reversed(store.jobs(100000)):
        if j['mode'] != 'live':
            continue
        m = j['metadata']
        key = (m.get('orbit_site_element_uuid'), None if m.get('orbit_site_element_uuid') else m.get('action_name'), m.get('channel'))
        if key in seen:
            continue
        seen.add(key)
        row = {'action_name': m.get('action_name'), 'channel': m.get('channel'),
               'element_id': '', 'approved': False, 'approved_by': '', 'sample_job_id': j['id']}
        if key[0]:
            row['orbit_site_element_uuid'] = key[0]
        elif m.get('provenance') == 'live_daq_store':
            row['globally_unique_action'] = False
        rows.append(row)
    if not rows:
        raise RuntimeError('No eligible live image identities in the queue. Run RECOVER_MISSION.sh or wait for a connected collector and a new inspection.')
    if Path(output).exists():
        raise FileExistsError('Draft output exists; refusing to replace reviewed bindings')
    atomic_json(output, {'bindings': rows, 'available_element_ids': known,
                         'note': 'Set exact element_id after checking capture, ROI, scale, unit. For DAQ names without group scope, globally_unique_action=true attests this instrument name is unique across monitored missions. No expected readings belong here.'})
    print('Draft with %s observed capture identities: %s' % (len(rows), output))


def start(store, cfg, capture_only=False, robot_user=None, credentials=None):
    from .services import launch_or_reuse as launch, await_readiness, await_worker_readiness
    from .worker import model_idle
    # Do not silently launch another managed instance.
    if cfg['source'] == 'daq':
        import bosdyn.client
        if credentials is None:
            username = robot_user or cfg.get('username') or input('Spot robot username: ')
            credentials = {'username': username,
                           'password': getpass.getpass('Spot robot password for %s at %s: ' % (username, cfg['robot']))}
        else:
            if (not isinstance(credentials, dict)
                    or set(credentials) not in ({'username', 'password'}, {'payload_guid', 'payload_secret'})
                    or not all(isinstance(v, str) and v for v in credentials.values())):
                raise ValueError('Robot credentials must be a username and password, or the payload credential')
            username = credentials.get('username', 'payload')
            if robot_user is not None and robot_user != username:
                raise ValueError('Supplied robot username differs from the supplied credential')
        collector_cmd = ['collect', '--robot', cfg['robot'], '--username', username, '--epoch', cfg['epoch'], '--start-now',
                         '--interval', str(cfg.get('interval',5))]
        if cfg.get('discover_daq_files'):
            collector_cmd.append('--discover-daq-files')
    else:
        collector_cmd = ['orbit-collect', '--orbit-config', cfg['orbit_config'], '--start-now',
                         '--interval', str(cfg.get('interval',5))]
    collector = launch(store, 'collector', collector_cmd, credentials)
    state = await_readiness(store, 'collector', collector)
    print('CAPTURE READY | first successful poll: %s | latest poll: %s' % (state['first_poll'], state['last_poll']))
    if capture_only:
        return
    reader = cfg.get('reader', 'legacy')
    if reader not in ('legacy', 'general', 'auto', 'gauge'):
        raise ValueError('Reader must be gauge, legacy, general or auto')
    gauge = reader == 'gauge'
    if reader == 'legacy' and not any(b.get('approved') is True and str(b.get('approved_by', '')).strip() and b.get('element_id')
               for b in read_json(cfg['bindings']).get('bindings', [])):
        raise RuntimeError('Collector is ready. Run REVIEW_BINDINGS.sh before starting inference.')
    if store.get('worker_halt'):
        raise RuntimeError('Collector is ready. STATUS.sh shows a previous worker error; resolve it before restarting inference.')
    if gauge:
        from .gauge_registry import DEFAULT_REGISTRY, load as load_gauges, approved
        registry = cfg.get('gauges') or str(DEFAULT_REGISTRY)
        commissioned = sum(1 for entry in load_gauges(registry)['gauges'] if approved(entry))
        print('Gauge reader: CPU only, no model needed | %d commissioned gauge(s) in %s' % (commissioned, registry))
    elif cfg.get('strategy', 'hybrid') == 'hybrid' or reader != 'legacy':
        runtime = read_json(Path(cfg['legacy_root']) / 'config/runtime.json')
        try:
            model_idle(runtime.get('existing_vlm', {}).get('url', 'http://127.0.0.1:8080/v1'))
        except Exception as error:
            raise RuntimeError('Collector is ready. Model readiness: %s. Check the model terminal or START_MODEL.sh.' % clean_error(error)) from None
    if cfg['source'] == 'daq' and cfg.get('publish_daq'):
        publisher = launch(store, 'publisher', ['publish-daq', '--robot', cfg['robot'], '--username', username, '--watch'], credentials)
        await_readiness(store, 'publisher', publisher)
        print('Publisher connected. The first store receipt will establish write access.')
    command = ['worker', '--enable-inference', '--allow-live', '--watch', '--reader', reader,
           '--strategy', 'fast' if gauge else cfg.get('strategy','hybrid'), '--legacy-root', cfg['legacy_root'],
           '--timeout', str(cfg.get('timeout',240))]
    if gauge:
        command += ['--gauges', registry]
        if cfg.get('vlm_assist') is True:
            command.append('--vlm-assist')
    elif cfg.get('bindings'):
        command += ['--bindings', cfg['bindings']]
    worker = launch(store, 'worker', command)
    await_worker_readiness(store, worker)
    print('PIPELINE RUNNING | capture polling verified | reader %s | serialized inference' % reader)
    if cfg['source'] == 'daq' and cfg.get('live_service', False) is True:
        # Off unless "live_service": true is set (1.3.0): Spot waits at every inspection that calls it, which the
        # fleet must not do. When enabled and it cannot start, the photo pipeline above keeps running unchanged.
        try:
            launch(store, 'live', ['live-service', '--robot', cfg['robot'],
                                   '--port', str(int(cfg.get('live_port', 21600)))], credentials)
            print('LIVE SERVICE launched (robot directory name spot-gauge-ai-reader)')
        except Exception as error:
            store.event('live_service_not_started', {'error': clean_error(error)})
            print('Live service not started: %s. The photo pipeline is unaffected.' % clean_error(error))
    print('Queued photos and future captures are processed automatically. Run RESULTS.sh to see each field.')
    print('Publication receipts prove robot storage. VERIFY_ORBIT.sh checks delivery to the selected Orbit run.')


def publish_watch(store, args):
    from .collector import connect, _failure_text, retryable_read_error
    from .daq_publish import publish_job, receipts, PublicationUncertain
    from .util import lock
    from .daq_readback import backfill_readbacks, readback_jobs, verify_publication, defer_readback
    sid = getattr(args, 'service_id', None)
    state = {'service_id': sid, 'phase': 'robot_connect_or_query', 'connected': False,
             'first_poll': None, 'last_poll': None, 'failed': False, 'error': None}
    robot = None

    def update(phase, **details):
        state.update(details, phase=phase, at=utcnow())
        store.set('publisher_status', state)

    try:
        robot, client, _, serial = connect(args.robot, args.username, args.credential_fd)
        expected_serial = getattr(args, 'expected_robot_serial', None)
        if expected_serial and serial != expected_serial:
            raise ValueError('Authenticated robot serial differs from the commissioned publisher target')
        failures = 0
        with lock(store.root / 'publisher.lock'):
            backfill_readbacks(store)
            while True:
                # A fresh timestamp always means an actual successful robot
                # read, including when the queue is empty. Disk scans are not
                # proof of an authenticated live connection.
                try:
                    client.query_max_capture_id(timeout=15)
                except Exception as error:
                    failures += 1
                    retryable = retryable_read_error(error)
                    update('daq_query', connected=False, error=_failure_text(error),
                           consecutive_failures=failures, retrying=retryable and args.watch)
                    if not args.watch or not retryable:
                        raise
                    time.sleep(min(60, 5 * 2 ** min(failures, 4)))
                    continue
                when = time.time()
                failures = 0
                update('polling', connected=True, first_poll=state['first_poll'] or when,
                       last_poll=when, consecutive_failures=0, retrying=False, error=None)
                count = 0
                # A bounded persistent queue handles both uncertain responses and
                # content verification. Reads never retry a non-idempotent write.
                for readback_job in readback_jobs(store, limit=1):
                    try:
                        proof = verify_publication(store, client, readback_job, serial, reconcile=True,
                            heartbeat=lambda: update('verifying_robot_contents', connected=True, last_poll=time.time()))
                        update('polling', last_readback_job=readback_job['id'],
                               last_robot_content_verified=proof['robot_content_verified'])
                    except Exception as error:
                        detail = _failure_text(error)
                        defer_readback(store, readback_job, error=detail)
                        store.set('daq_readback_error:' + readback_job['id'], {'at': utcnow(), 'error': detail})
                        if retryable_read_error(error):
                            update('daq_readback', connected=False, error=detail)
                            break
                if not state['connected']:
                    if not args.watch:
                        return
                    time.sleep(5)
                    continue
                for job in store.publication_jobs(limit=4):
                    ident = job['id']
                    if job['mode'] != 'live' or job['metadata'].get('provenance') != 'live_daq_store':
                        store.publication_disposition(ident, 'ineligible', 'Original live DAQ provenance is required')
                        continue
                    row = (job.get('result') or {}).get('result') or {}
                    if row.get('instrument') == 'none':
                        # no instrument at this stop (asset table, name, thermal/acoustic stop): nothing goes to Orbit
                        store.publication_disposition(ident, 'ineligible', 'No instrument at this inspection')
                        continue
                    prior = receipts(store, ident)
                    if prior.get('state') == 'stored_on_robot':
                        store.publication_disposition(ident, 'stored_on_robot')
                        continue
                    if any(r.get('state') in ('pending', 'uncertain') for r in prior.get('artifacts', {}).values()):
                        store.publication_disposition(ident, 'uncertain', 'Prior write requires reconciliation; not resubmitted')
                        continue
                    previous_error = store.get('publisher_local_error:' + ident)
                    if previous_error:
                        store.publication_disposition(ident, 'blocked', previous_error.get('error', 'Prior validation failure'))
                        continue
                    try:
                        publish_job(store, client, job, robot_serial=serial)
                        store.publication_disposition(ident, 'stored_on_robot')
                        count += 1
                        # Successful writes also establish a live connection.
                        update('publishing', connected=True, last_poll=time.time(), last_stored_job=ident)
                    except Exception as error:
                        detail = {'job': ident, 'error': _failure_text(error)}
                        store.event('publish_blocked', detail)
                        store.set('publisher_local_error:' + ident, detail)
                        durable = receipts(store, ident)
                        uncertain = (isinstance(error, PublicationUncertain) or
                            any(item.get('state') in ('pending', 'uncertain')
                                for item in durable.get('artifacts', {}).values()))
                        store.publication_disposition(ident, 'uncertain' if uncertain else 'blocked', detail['error'])
                        if uncertain:
                            # Do not call another Store RPC after a timeout until
                            # a read has re-established reachability. The failed
                            # artifact itself remains excluded from all retries.
                            update('publication_uncertain', connected=False, error=detail['error'])
                            break
                queue = store.publication_summary()
                update('polling' if state['connected'] else state['phase'], new_stored_jobs=count,
                       publication_queue=queue,
                       blocked=queue['states'].get('blocked', 0) + queue['states'].get('uncertain', 0),
                       note='DAQ receipts confirm robot storage only; verify exact artifacts through Orbit separately.')
                if not args.watch:
                    return
                time.sleep(5)
    except Exception as error:
        update(state['phase'], failed=True, connected=False, error=_failure_text(error))
        raise RuntimeError('%s: %s' % (state['phase'], _failure_text(error))) from None
    except KeyboardInterrupt:
        update('stopped', connected=False)
        raise
    finally:
        sync = getattr(robot, '_time_sync_thread', None)
        if sync is not None:
            sync.stop()
