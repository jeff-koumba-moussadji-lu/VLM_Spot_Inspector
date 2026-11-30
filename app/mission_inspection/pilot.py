"""Operator entry point for the additive, continuously armed inspection pilot.

Arming proves live service checks, not inspection accuracy or Orbit delivery.
No robot motion, mission editing, capture request or automatic failed-job retry.
"""
import argparse
import getpass
import json
import math
import os
import ssl
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

from . import model_background, operations, services
from .orbit import OrbitClient, _millis, _token_file
from .orbit_probe import origin, probe, transport
from .orbit_monitor import configuration_fingerprint as orbit_fingerprint
from .store import Store
from .util import atomic_bytes, atomic_json, clean_error, encode, lock, read_json, sha, utcnow

ROOT = Path(__file__).resolve().parents[1]
SERVICE_NAMES = ('collector', 'publisher', 'worker')
ALL_SERVICE_NAMES = SERVICE_NAMES + ('orbit-monitor',)


def _age(value, now):
    if type(value) not in (float, int) or not math.isfinite(value):
        return None
    return now - value


def configuration(path):
    path = Path(path).expanduser().resolve()
    cfg = read_json(path)
    if not isinstance(cfg, dict) or cfg.get('source') != 'daq':
        raise ValueError('Pilot requires source=daq. Orbit history collection cannot publish live inspection results.')
    for key in ('robot', 'legacy_root', 'epoch'):
        if not isinstance(cfg.get(key), str) or not cfg[key].strip():
            raise ValueError('Missing pilot configuration: ' + key)
    timeout = cfg.get('timeout', 240)
    if type(timeout) not in (float, int) or not math.isfinite(timeout) or not 0 < timeout <= 240:
        raise ValueError('Inference timeout must be positive and at most 240 seconds.')
    interval = cfg.get('interval', 5)
    if type(interval) not in (float, int) or not math.isfinite(interval) or not 1 <= interval <= 15:
        raise ValueError('Pilot collection interval must be between 1 and 15 seconds.')
    if cfg.get('strategy', 'hybrid') not in ('fast', 'hybrid'):
        raise ValueError('Configured reader strategy must be fast or hybrid.')
    observer = cfg.get('orbit_observer', False)
    if type(observer) is not bool:
        raise ValueError('orbit_observer must be true or false')
    cfg = dict(cfg, reader='auto', publish_daq=True, discover_daq_files=True, timeout=timeout,
               orbit_observer=observer, publication_transport='spot_daq_native_sync')
    cfg['legacy_root'] = str(Path(cfg['legacy_root']).expanduser().resolve())
    runtime = read_json(Path(cfg['legacy_root']) / 'config/runtime.json')
    cfg['model_url'] = runtime.get('existing_vlm', {}).get('url', 'http://127.0.0.1:8080/v1')
    model_url(cfg['model_url'])
    if cfg.get('bindings'):
        bindings = Path(cfg['bindings']).expanduser()
        if not bindings.is_absolute():
            bindings = path.parent / bindings
        mapping = read_json(bindings)
        if not isinstance(mapping, dict) or not isinstance(mapping.get('bindings'), list):
            raise ValueError('Bindings document must contain a bindings list; unbound images use the general reader.')
        cfg['bindings'] = str(bindings.resolve())
    destination = Path(cfg.get('orbit_config') or path.parent / 'orbit.json').expanduser()
    if not destination.is_absolute():
        destination = path.parent / destination
    cfg['orbit_config'] = str(destination.resolve())
    return cfg


def model_url(value):
    p = urlsplit(value)
    if (p.scheme != 'http' or p.hostname not in ('127.0.0.1', 'localhost', '::1') or
            p.port != 8080 or p.path.rstrip('/') not in ('', '/v1') or p.username or
            p.password or p.query or p.fragment):
        raise ValueError('Pilot requires the owned local model on HTTP port 8080.')
    base = value.rstrip('/')
    return base[:-3] if base.endswith('/v1') else base


def _model_http(url):
    base = model_url(url)
    client = build_opener(ProxyHandler({}))
    replies = []
    for resource in ('health', 'slots'):
        with client.open(base + '/' + resource, timeout=5) as response:
            data = response.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise RuntimeError('Model readiness response exceeds the size limit.')
        replies.append(json.loads(data))
    return replies


def model_status(store, url, require_idle=False, selection_path=None, model_data=None):
    """Combine fresh HTTP profile with the current owned supervisor evidence."""
    model_data = Path(model_data) if model_data is not None else store.root
    model_root = model_data / 'model'
    state = read_json(model_root / 'state.json')
    if state.get('controller_kind') == 'unattended_foreground':
        from .model_service import foreground_readiness
        owner_ready = lambda: foreground_readiness(model_data, require_idle=require_idle)
    else:
        background = read_json(model_root / 'background.json')
        owner_ready = lambda: model_background.readiness(model_data, background)
    if not owner_ready():
        raise RuntimeError('Owned model keeper/controller is missing or stale. Run PREPARE_PILOT.sh.')
    attention = state.get('attention_evidence') or {}
    if (state.get('runtime_profile_verified') is not True or
            state.get('gpu_layer_offload_verified') is not True or
            state.get('actual_slot_count') != 1 or attention.get('verified') is not True or
            attention.get('requested_mode') != 'auto'):
        raise RuntimeError('Current model lacks observed one-slot, GPU and CUDA vision-attention evidence.')
    selection_path = Path(selection_path or ROOT / 'config/model_runtime.json')
    if selection_path.exists():
        from .model_service import read_runtime_selection
        selected = read_runtime_selection(selection_path)
        if selected['image_id'] != state.get('image_id'):
            raise RuntimeError('Running model image differs from the selected immutable runtime. Reprepare the pilot.')
    health, slots = _model_http(url)
    if (not isinstance(health, dict) or health.get('status') != 'ok' or not isinstance(slots, list) or
            len(slots) != 1 or not isinstance(slots[0], dict) or
            type(slots[0].get('n_ctx')) is not int or slots[0]['n_ctx'] != 2048 or
            type(slots[0].get('is_processing')) is not bool):
        raise RuntimeError('Fresh model HTTP check does not prove one 2048-context slot.')
    if require_idle and slots[0]['is_processing']:
        raise RuntimeError('Model is processing a request; no new pilot was armed.')
    if not owner_ready():
        raise RuntimeError('Model ownership changed during readiness check.')
    if read_json(model_root / 'state.json').get('run_id') != state.get('run_id'):
        raise RuntimeError('Model run changed during readiness check.')
    return {'ready': True, 'run_id': state['run_id'], 'image_id': state.get('image_id'),
            'single_slot': True, 'vision_cuda_attention_observed': True,
            'slot_processing': slots[0]['is_processing']}


def orbit_configuration(path):
    path = Path(path).expanduser().resolve()
    cfg = read_json(path)
    if not isinstance(cfg, dict):
        raise ValueError('Orbit configuration must be a JSON object.')
    cfg = dict(cfg)
    cfg['url'] = origin(cfg.get('url', ''))
    for key in ('token_file', 'ca_file', 'spec_file'):
        if cfg.get(key):
            value = Path(cfg[key]).expanduser()
            cfg[key] = str((path.parent / value).resolve() if not value.is_absolute() else value.resolve())
    if not cfg.get('token_file'):
        raise ValueError('Continuous Orbit verification requires a private token file. Run PILOT_CONFIGURE.sh.')
    _token_file(cfg['token_file'])
    ssl.create_default_context(cafile=cfg.get('ca_file') or None)
    return cfg


def check_orbit(cfg):
    report = {'at': utcnow(), 'checked_at': time.time(), 'origin': cfg['url'],
              'image_read_verified': False, 'result_delivery_verified': False}
    transport(cfg, report)
    client = OrbitClient(cfg)
    probe(client, report, SimpleNamespace(spec_file=None, run_uuid=None, robot_serial=None, limit=5))
    if report.get('token_authenticated') is not True or report.get('stage') != 'run_list_read':
        raise RuntimeError('Orbit authenticated mission-list read did not complete.')
    return report


def configure_orbit(path):
    """Preserve existing config; validate new credentials before saving them."""
    path = Path(path).expanduser().resolve()
    if path.exists():
        report = check_orbit(orbit_configuration(path))
        print('Existing Orbit configuration verified and preserved: ' + str(path), flush=True)
        return report
    if not sys.stdin.isatty():
        raise ValueError('Orbit configuration is missing. Run PILOT_CONFIGURE.sh in an interactive Core I/O terminal.')
    url = origin(input('Orbit HTTPS origin: ').strip())
    ca = input('Trusted Orbit CA PEM path [empty for system CAs]: ').strip()
    cfg = {'url': url, 'interval': 30}
    if ca:
        cfg['ca_file'] = str(Path(ca).expanduser().resolve())
    # Validate TLS before accepting or storing a credential for this destination.
    transport(cfg, {})
    secret = getpass.getpass('Orbit API token (hidden; saved mode 600 for continuous delivery checks): ').strip()
    if not secret or any(c.isspace() for c in secret):
        raise ValueError('Provide one nonempty Orbit API token.')
    try:
        with tempfile.TemporaryFile('w+b') as token:
            token.write(secret.encode('utf-8'))
            token.flush()
            report = check_orbit(dict(cfg, token_file='/proc/self/fd/%d' % token.fileno()))
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        token_path = path.parent / ('orbit-token-' + uuid.uuid4().hex)
        atomic_bytes(token_path, secret.encode('utf-8'))
        os.chmod(token_path, 0o600)
        try:
            atomic_json(path, dict(cfg, token_file=str(token_path)))
        except BaseException:
            token_path.unlink()
            raise
    finally:
        secret = None
    print('Orbit authenticated read verified; private credential saved for continuous delivery checks.', flush=True)
    print('Actual inspection delivery and Orbit display still require a completed mission.', flush=True)
    return report


def sdk_check():
    try:
        from bosdyn.api import data_acquisition_store_pb2 as pb
        from bosdyn.client.data_acquisition_store import DataAcquisitionStoreClient
        from .collector import sdk_query_fields
    except ImportError:
        raise RuntimeError('Spot SDK missing. Run INSTALL_BUNDLED_SDK.sh and CHECK_SDK.sh in this package.') from None
    required = ('query_stored_captures', 'query_max_capture_id', 'store_metadata', 'store_image', 'store_data')
    if not all(hasattr(DataAcquisitionStoreClient, x) for x in required) or not all(sdk_query_fields(pb.QueryParameters).values()):
        raise RuntimeError('Spot SDK lacks required DAQ capture/publication methods. Run INSTALL_BUNDLED_SDK.sh and CHECK_SDK.sh.')


def configuration_fingerprint(cfg, orbit_identity=None):
    # Optional observer credentials do not change capture/inference/publication.
    # The observer independently pins its own origin, token and trust settings.
    local = {key: value for key, value in cfg.items() if key not in ('orbit_config', 'orbit_observer')}
    evidence = {'config': local, 'reader_files': {}}
    paths = [Path(cfg['legacy_root']) / 'config/runtime.json']
    if cfg.get('bindings'):
        paths.append(Path(cfg['bindings']))
    for path in paths:
        evidence['reader_files'][str(path)] = sha(path.read_bytes())
    return sha(encode(evidence).encode())


def _service_status(store, name, now, timeout, expected_orbit=None):
    path = services.service_record(store, name)
    record = read_json(path) if path.exists() else {}
    current = store.get(name + '_status') or {}
    current = current if record.get('service_id') and current.get('service_id') == record.get('service_id') else {}
    running = bool(record and services.owned_running(record))
    age = _age(current.get('last_poll'), now)
    # A worker's heartbeat is its inference start while its bounded child runs.
    freshness = timeout + 15 if name == 'worker' and current.get('state') == 'processing' else 45
    fresh = age is not None and 0 <= age <= freshness
    if name == 'worker':
        ready = running and fresh and current.get('state') in ('ready', 'idle', 'processing')
    else:
        ready = running and fresh and current.get('connected') is True and current.get('first_poll') is not None
    reason = current.get('reason') or current.get('error')
    configuration_matches = None
    if name == 'orbit-monitor':
        configuration_matches = bool(expected_orbit and current.get('origin') == expected_orbit[0] and
                                     current.get('config_fingerprint') == expected_orbit[1])
        if not configuration_matches:
            ready = False
            reason = 'Optional Orbit monitor configuration differs from current credentials/trust/origin; restart the observer to reload it.'
    ready = bool(ready and not current.get('failed'))
    return {'service_id': record.get('service_id'), 'owned_alive': running, 'fresh': fresh,
            'heartbeat_age_seconds': round(age, 1) if age is not None else None,
            'ready': ready, 'state': current.get('state') or current.get('phase'),
            'connected': current.get('connected'), 'reason': reason,
            'configuration_matches': configuration_matches,
            'log': record.get('log')}


def delivery_counts(store, started_at=None):
    counts = {'live_images': 0, 'readings_returned': 0, 'stored_on_robot': 0,
              'robot_content_verified': 0, 'orbit_api_verified': 0,
              'orbit_visual_presence': 0, 'orbit_ui_verified': 0, 'uncertain_writes': 0}
    with store.connection() as db:
        rows = db.execute("SELECT j.id,j.attempts,j.image_sha256,j.state,p.value AS published,v.value AS verified,r.value AS readback FROM jobs j "
                          "LEFT JOIN kv p ON p.key='daq_publish:'||j.id "
                          "LEFT JOIN kv v ON v.key='orbit_delivery:'||j.id "
                          "LEFT JOIN kv r ON r.key='daq_readback:'||j.id "
                          "WHERE j.mode='live' AND j.created>=?", (started_at or 0,))
        for row in rows:
            counts['live_images'] += 1
            counts['readings_returned'] += row['state'] == 'done'
            receipt = json.loads(row['published']) if row['published'] else {}
            counts['stored_on_robot'] += receipt.get('state') == 'stored_on_robot'
            counts['uncertain_writes'] += any(x.get('state') == 'uncertain' for x in receipt.get('artifacts', {}).values())
            readback = json.loads(row['readback']) if row['readback'] else {}
            same_readback = (readback.get('job_id') == row['id'] and readback.get('attempt') == row['attempts'] and
                             readback.get('source_image_sha256') == row['image_sha256'])
            counts['robot_content_verified'] += (same_readback and readback.get('robot_content_verified') is True and
                                                 readback.get('requested_artifacts_complete') is True)
            verified = json.loads(row['verified']) if row['verified'] else {}
            same_verification = (verified.get('job_id') == row['id'] and verified.get('attempt') == row['attempts'] and
                                 verified.get('source_image_sha256') == row['image_sha256'])
            counts['orbit_api_verified'] += same_verification and verified.get('orbit_api_delivery_verified') is True
            counts['orbit_ui_verified'] += same_verification and verified.get('native_ui_rendering') == 'verified'
            counts['orbit_visual_presence'] += same_verification and verified.get('visual_presence') == 'operator_attested'
    return counts


def observer_configuration(cfg):
    """Describe an optional observer without making it an operational prerequisite."""
    if not cfg.get('orbit_observer', False):
        return None, {'configured': False, 'state': 'disabled', 'ready': False,
                      'reason': 'Native Spot synchronization is used; direct Orbit verification is optional.'}
    try:
        orbit_cfg = orbit_configuration(cfg['orbit_config'])
        expected = (orbit_cfg['url'], orbit_fingerprint(orbit_cfg))
        return (orbit_cfg, expected), {'configured': True, 'state': 'configured', 'ready': False}
    except Exception as error:
        return None, {'configured': True, 'state': 'unavailable', 'ready': False,
                      'reason': clean_error(error)}


def start_observer(store, cfg):
    configuration, result = observer_configuration(cfg)
    if configuration is None:
        store.set('pilot_orbit_access', dict(result, at=utcnow()))
        return result
    orbit_cfg, expected = configuration
    try:
        existing = _service_status(store, 'orbit-monitor', time.time(), cfg['timeout'], expected)
        if existing['owned_alive'] and not existing['configuration_matches']:
            raise RuntimeError('Existing optional Orbit observer has different credentials/trust/origin; restart that observer to reload it.')
        access = check_orbit(orbit_cfg)
        store.set('pilot_orbit_access', access)
        record = services.launch_or_reuse(store, 'orbit-monitor',
            ['orbit-monitor', '--orbit-config', cfg['orbit_config'], '--config-fingerprint', expected[1],
             '--watch', '--interval', '30'])
        services.await_readiness(store, 'orbit-monitor', record)
        return dict(_service_status(store, 'orbit-monitor', time.time(), cfg['timeout'], expected), configured=True)
    except Exception as error:
        result = {'configured': True, 'state': 'unavailable', 'ready': False, 'reason': clean_error(error)}
        store.set('pilot_orbit_access', dict(result, at=utcnow()))
        print('Optional Orbit observer unavailable; local capture/inference/publication remain active: ' + result['reason'], flush=True)
        return result


def pending_capture_age(store, now):
    oldest, unknown, measured = None, 0, 0
    with store.connection() as db:
        rows = db.execute("SELECT metadata FROM jobs WHERE mode='live' AND state IN ('queued','processing')")
        for row in rows:
            metadata = json.loads(row['metadata'])
            try:
                if metadata.get('timestamp_clock') not in ('local_utc', 'orbit_api_utc'):
                    raise ValueError('Unverified clock')
                age = now - _millis(metadata.get('timestamp')) / 1000.0
                if age < 0:
                    raise ValueError('Capture timestamp is in the future')
                oldest = age if oldest is None else max(oldest, age)
                measured += 1
            except (ValueError, RuntimeError):
                unknown += 1
    return {'oldest_pending_capture_age_seconds': round(oldest, 1) if oldest is not None else None,
            'pending_capture_age_measured': measured, 'pending_capture_age_unknown': unknown,
            'pending_capture_to_result_budget_exceeded': oldest is not None and oldest >= 300}


def status(store, cfg, now=None):
    now = time.time() if now is None else now
    config_identity = configuration_fingerprint(cfg)
    observer_config, observer = observer_configuration(cfg)
    if observer_config is not None:
        observer = dict(_service_status(store, 'orbit-monitor', now, cfg.get('timeout', 240),
                                        observer_config[1]), configured=True)
    checks = {name: _service_status(store, name, now, cfg.get('timeout', 240)) for name in SERVICE_NAMES}
    try:
        model = model_status(store, cfg['model_url'], model_data=cfg.get('model_state_root'))
    except Exception as error:
        model = {'ready': False, 'reason': clean_error(error)}
    halt = store.get('worker_halt')
    queue = store.summary()
    oldest = queue.get('oldest_queued_age_seconds', 0)
    capture_age = pending_capture_age(store, now)
    session = store.get('pilot_session') or {}
    same_session = (session.get('config_fingerprint') == config_identity and
                    session.get('model_run_id') == model.get('run_id') and
                    all(session.get('services', {}).get(name) == check['service_id']
                        for name, check in checks.items()))
    armed = bool(session.get('armed_at') and not session.get('stopped_at') and not halt and model['ready'] and
                 same_session and all(check['ready'] for check in checks.values()))
    blockers = [name + ' is not currently ready' for name, check in checks.items() if not check['ready']]
    if not model['ready']:
        blockers.append(model.get('reason', 'model not ready'))
    if halt:
        blockers.append('Persistent worker halt: inspect the failed attempt; uncertain requests are never blindly retried.')
    if session.get('armed_at') and not session.get('stopped_at') and not same_session:
        blockers.append('Service or model identity differs from the armed session; recheck with PILOT_START.sh.')
    if capture_age['pending_capture_to_result_budget_exceeded']:
        blockers.append('A pending capture has exceeded 300 seconds since its verified capture timestamp.')
    if capture_age['pending_capture_age_unknown']:
        blockers.append('Some pending capture clocks are unverified; end-to-end latency cannot be claimed for them.')
    if oldest >= 300:
        blockers.append('Oldest queued image has already exceeded the 300-second capture-to-result budget.')
    elif oldest + cfg.get('timeout', 240) >= 300:
        blockers.append('Queue age leaves less than the configured inference deadline before 300 seconds.')
    return {'at': utcnow(), 'armed_for_capture': armed,
            'publication_transport': 'spot_daq_native_sync',
            'acquisition_alive': checks['collector']['ready'],
            'inference_active': bool(checks['worker']['ready'] and not halt and model['ready']),
            'inference_state': checks['worker']['state'],
            'automatic_orbit_readback_active': observer.get('ready') is True,
            'orbit_observer': observer,
            'orbit_delivery': 'Exact Orbit content is unverified until API readback; native Spot synchronization is independent of this observer.',
            'model': model, 'services': checks, 'worker_halt': halt,
            'queue': {'states': queue['states'], 'oldest_queued_age_seconds': oldest,
                      'pending_budget_exceeded': oldest >= 300,
                      'capture_to_result_budget_seconds': 300, **capture_age},
            'session_id': session.get('session_id'),
            'session_delivery': delivery_counts(store, session.get('started_at')),
            'qualification': {'status': 'not_established_by_service_readiness', 'accuracy': None,
                              'latency_target': 'Each required inference under 300 seconds; measured by PILOT_ACCEPTANCE.sh.',
                              'accuracy_target': 'Above 85 percent on a fixed, labeled representative mission cohort.',
                              'orbit_display': 'Robot content proof, Orbit visual presence and Orbit API proof are separate.'},
            'attention': blockers,
            'next_action': 'Launch the existing Autowalk normally; then inspect PILOT_STATUS.sh and qualify the completed mission.'
                           if armed else 'Resolve the reported blockers; do not treat process launch as a successful pilot.'}


def start(store, config_path, launch_model=True):
    with lock(store.root / 'pilot-start.lock'):
        return _start(store, config_path, launch_model)


def _start(store, config_path, launch_model):
    cfg = configuration(config_path)
    if store.get('worker_halt'):
        raise RuntimeError('Persistent worker halt is present. Run PREPARE_PILOT.sh; no halt was cleared or image retried.')
    sdk_check()
    config_identity = configuration_fingerprint(cfg)
    if launch_model:
        subprocess.run(['bash', str(ROOT / 'START_MODEL_BACKGROUND.sh'), '--data', str(store.root)], check=True)
    worker_record_path = services.service_record(store, 'worker')
    worker_owned = worker_record_path.exists() and services.owned_running(read_json(worker_record_path))
    model = model_status(store, cfg['model_url'], require_idle=not worker_owned,
                         model_data=cfg.get('model_state_root'))
    previous = store.get('pilot_session') or {}
    continuing = (previous.get('armed_at') and not previous.get('stopped_at') and worker_owned and
                  previous.get('model_run_id') == model['run_id'])
    if worker_owned:
        if not continuing or previous.get('config_fingerprint') != config_identity:
            raise RuntimeError('A worker is already running with a different or unpinned pilot configuration. '
                               'Use PILOT_STOP.sh then PILOT_START.sh; no running request was resubmitted.')
        current = status(store, cfg)
        if current['armed_for_capture']:
            print('ALREADY ARMED: current model and local services verified; active inference continues.', flush=True)
            return previous
        raise RuntimeError('Existing pilot is not currently healthy: ' + '; '.join(current['attention']) +
                           '. No worker was duplicated or active request retried.')
    session = previous if continuing else {'schema': 'project-gauge-ai/pilot-session/2',
        'session_id': uuid.uuid4().hex, 'started_at': time.time(), 'source': 'daq',
        'robot': cfg['robot'], 'model_run_id': model['run_id'],
        'publication_transport': 'spot_daq_native_sync', 'config_fingerprint': config_identity}
    store.set('pilot_session', session)
    operations.start(store, cfg)
    checks = {name: _service_status(store, name, time.time(), cfg['timeout']) for name in SERVICE_NAMES}
    if store.get('worker_halt') or not all(check['ready'] for check in checks.values()):
        raise RuntimeError('A local service became unready during pilot arming. Inspect PILOT_STATUS.sh; services were not retried.')
    model_status(store, cfg['model_url'], model_data=cfg.get('model_state_root'))
    # Direct Orbit credentials and availability do not participate in this local
    # configuration proof. The optional observer pins its own configuration.
    if configuration_fingerprint(configuration(config_path)) != config_identity:
        raise RuntimeError('Pilot reader configuration changed during startup. Use PILOT_STOP.sh then PILOT_START.sh.')
    session = dict(session, armed_at=session.get('armed_at') or time.time(),
                   services={name: value['service_id'] for name, value in checks.items()})
    store.set('pilot_session', session)
    atomic_json(store.root / 'pilot/session.json', session)
    observer = start_observer(store, cfg)
    print('ARMED: normal Autowalk captures will be collected, inferred and published to Spot for native Orbit synchronization.', flush=True)
    print('Spot receipts/content readback and Orbit delivery remain separate evidence. Direct Orbit access is optional.', flush=True)
    if not observer.get('ready'):
        print('Orbit API delivery is not currently observed from this host; this does not block local processing.', flush=True)
    print('Use PILOT_STATUS.sh to inspect health, queue and publication evidence.', flush=True)
    return session


def stop(store):
    # Preserve an uncertain request before terminating its worker. A later start
    # must never convert a terminated client into permission to resubmit.
    worker = store.get('worker_status') or {}
    if worker.get('state') == 'processing' and not store.get('worker_halt'):
        store.set('worker_halt', {'at': utcnow(), 'reason': 'Pilot stopped while an inference was processing.',
                                'job': worker.get('job'), 'server_cancellation_confirmed': False})
    errors = []
    for name in ('worker', 'publisher', 'collector', 'orbit-monitor'):
        try:
            services.stop(store, name)
        except Exception as error:
            errors.append(name + ': ' + clean_error(error))
    session = store.get('pilot_session') or {}
    session['stopped_at'] = time.time()
    store.set('pilot_session', session)
    if errors:
        raise RuntimeError('; '.join(errors))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('start', 'status', 'stop', 'configure-orbit'))
    parser.add_argument('--config', default=str(ROOT / 'config/local.json'))
    parser.add_argument('--data', default=os.environ.get('MISSION_SPOOL', str(Path.home() / 'autowalk-ai-data')))
    parser.add_argument('--orbit-config', help='Use a separate Orbit configuration file for configure-orbit.')
    args = parser.parse_args(argv)
    try:
        if args.command == 'configure-orbit':
            path = args.orbit_config
            if not path:
                local = read_json(args.config) if Path(args.config).exists() else {}
                path = local.get('orbit_config') or str(Path(args.config).resolve().parent / 'orbit.json')
                if not Path(path).is_absolute():
                    path = str(Path(args.config).resolve().parent / path)
            configure_orbit(path)
            return 0
        store = Store(args.data)
        if args.command == 'start':
            start(store, args.config)
        elif args.command == 'stop':
            try:
                stop(store)
            finally:
                subprocess.run(['bash', str(ROOT / 'STOP_MODEL.sh'), '--data', str(store.root)], check=True)
        else:
            report = status(store, configuration(args.config))
            print(json.dumps(report, indent=2, sort_keys=True))
            return 0 if report['armed_for_capture'] else 2
        return 0
    except (Exception, KeyboardInterrupt) as error:
        print('PILOT STOPPED: ' + clean_error(error), file=sys.stderr, flush=True)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
