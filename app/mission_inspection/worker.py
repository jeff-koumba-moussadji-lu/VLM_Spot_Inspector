"""Serial, explicitly enabled reader. A failed request opens a persistent circuit breaker.

Memory monitoring stops this package's child process, NOT an external model server.
An HTTP timeout/disconnect does not confirm server cancellation. No further requests
are sent until explicit operator recovery. This is not a certified robot safety monitor.
"""
import json
import datetime
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import ProxyHandler, build_opener
from .util import atomic_bytes, atomic_json, clean_error, confined, lock, memory, read_json, sha, utcnow

GIB = 1024**3


class ConfigurationError(RuntimeError):
    """Per-capture commissioning issue; does not imply a model request was sent."""
    pass


MAX_TIMEOUT = 600   # seconds for one photo, model stage included

def model_idle(url):
    parsed = urlparse(url)
    if parsed.scheme != 'http' or parsed.hostname not in ('127.0.0.1', 'localhost', '::1') or \
            parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError('Only a loopback HTTP model endpoint is accepted; tunnel a remote backend explicitly')
    base = url.rstrip('/')
    if base.endswith('/v1'):
        base = base[:-3]
    http = build_opener(ProxyHandler({}))
    try:
        with http.open(base + '/health', timeout=8) as response:
            health = json.load(response)
        with http.open(base + '/slots', timeout=8) as response:
            slots = json.load(response)
    except urllib.error.HTTPError as error:
        body = clean_error(error.read(8192).decode('utf-8', 'replace'))
        raise RuntimeError('Readiness HTTP %s: %s' % (error.code, body)) from error
    if health.get('status') != 'ok' or not isinstance(slots, list) or not slots:
        raise RuntimeError('Model is not ready; no request submitted')
    if any(not isinstance(slot, dict) or slot.get('is_processing') is not False for slot in slots):
        raise RuntimeError('Model slot busy or unknown; no request submitted')
    return {'health': health, 'slots': slots}


def matching_bindings(job, mapping):
    """Return only reviewed selectors that identify this captured action.

    The count is significant. An ambiguous commissioned selector must never
    become permission to fall back to a different reader silently.
    """
    metadata = job['metadata']
    def matches_binding(x):
        if x.get('approved') is not True or not str(x.get('approved_by', '')).strip():
            return False
        if x.get('channel') != metadata.get('channel'):
            return False
        # Stable Orbit element identity takes precedence over human-readable names.
        if x.get('orbit_site_element_uuid'):
            return x['orbit_site_element_uuid'] == metadata.get('orbit_site_element_uuid')
        if x.get('group_name') and x['group_name'] != metadata.get('group_name'):
            return False
        if metadata.get('provenance') == 'live_daq_store' and not x.get('group_name') and x.get('globally_unique_action') is not True:
            return False
        return bool(x.get('action_name')) and x['action_name'] == metadata.get('action_name')
    return [x for x in mapping.get('bindings', []) if matches_binding(x)]


def resolve_element(job, mapping):
    if job['mode'] == 'replay':
        return job['metadata'].get('element_id')
    matches = matching_bindings(job, mapping)
    if len(matches) != 1:
        raise ConfigurationError('Live action/channel has no unique reviewed binding; image retained')
    return matches[0].get('element_id')


READERS = ('legacy', 'general', 'auto', 'gauge')
SOFT_FAILURE_LIMIT = 3
# The worker starts a photo only with this much memory free: the 1.5 GiB guard + the reader's own peak (0.37-0.41 GiB
# measured on 2026-12-09 photos) + a margin. On a Core I/O shared with other extensions free memory drops to 0.9-1.1
# GiB while the robot walks and is 2.2-2.5 GiB at rest (OC-RBT671-07-00, 2026-12-09/10), so photos wait during the
# walk and are read when the robot is at rest instead of being stopped by the guard half-way.
START_HEADROOM_GIB = 2.1
# A Core I/O whose free memory never reaches 2.1 GiB (more extensions than 07-00) would never read. After
# START_FALLBACK_AFTER seconds of waiting the worker starts at START_FALLBACK_GIB: the guard + the reader's usual peak.
# A photo that still crosses the guard is simply read again later (1.6.5), so the worst case is a retry, never a
# robot short of memory. Below START_FALLBACK_GIB STATUS says the robot has too little memory for the reader.
START_FALLBACK_GIB = 1.95
START_FALLBACK_AFTER = 3600   # longer than a mission walk, during which free memory is low on any shared robot


def gauge_entry(job, registry):
    """The approved gauge calibration for this captured action, or None.

    Two approved entries for one capture are a configuration fault: the image is
    retained and nothing is read, exactly as for an ambiguous reviewed binding.
    """
    from .gauge_registry import matching
    found = matching(job['metadata'], registry or {'gauges': []})
    if len(found) > 1:
        raise ConfigurationError('Multiple approved gauge calibrations match this capture; image retained')
    return found[0] if found else None


def select_reader(job, mapping, reader='legacy'):
    """Select a reader without assigning a physical identity to unknown photos."""
    if reader not in READERS:
        raise ValueError('Unsupported reader mode')
    if reader == 'gauge':
        return 'gauge'
    if reader == 'general':
        return 'general'
    if reader == 'legacy':
        return 'legacy'
    if job['mode'] == 'replay':
        return 'legacy' if job['metadata'].get('element_id') else 'general'
    matches = matching_bindings(job, mapping)
    if len(matches) > 1:
        raise ConfigurationError('Multiple reviewed bindings match this capture; image retained')
    return 'legacy' if matches else 'general'


def prepare(store, job, legacy_root, mapping, attempt_dir, strategy, reader='legacy', gauges=None, assist=False,
            budget=None):
    source = Path(legacy_root).resolve()
    selected = select_reader(job, mapping, reader)
    if selected == 'gauge':
        return prepare_gauge(store, job, source, attempt_dir, strategy, gauges, assist, budget)
    element = None
    asset = None
    if selected == 'legacy':
        element = resolve_element(job, mapping)
        registry = read_json(source / 'config/assets.json')
        matched = [a for a in registry['assets'] if a.get('element_id') == element]
        if not element or len(matched) != 1:
            raise ConfigurationError('Capture element_id is not uniquely configured in the existing reader')
        asset = matched[0]
    workspace = attempt_dir / 'workspace'
    (workspace / 'config').mkdir(parents=True)
    receipts = {}
    for name in (('runtime.json', 'profiles.json') if selected == 'legacy' else ('runtime.json',)):
        data = (source / 'config' / name).read_bytes()
        atomic_bytes(workspace / 'config' / name, data)
        receipts[name] = sha(data)
    # Only the selected registry entry is copied; no ground-truth/evaluation files are copied.
    if asset is not None:
        atomic_json(workspace / 'config/assets.json', {'assets': [asset]})
        receipts['asset'] = sha(json.dumps(asset, sort_keys=True).encode())
    if asset is not None and asset.get('reference_image'):
        old = confined(source, asset['reference_image'])
        dest = confined(workspace, asset['reference_image'])
        data = old.read_bytes()
        atomic_bytes(dest, data)
        receipts['reference_image'] = sha(data)
    if selected == 'legacy' and not (source / 'edge/hybrid.py').is_file():
        raise ConfigurationError('Commissioned reader implementation is missing')
    src = confined(store.root, job['image_path'])
    data = src.read_bytes()
    if sha(data) != job['image_sha256']:
        raise RuntimeError('Queued source checksum mismatch; do not infer on changed bytes')
    image = workspace / 'incoming' / (job['id'] + src.suffix)
    atomic_bytes(image, data)
    cap = {'capture_id': job['id'], 'element_id': element,
           'image': str(image.relative_to(workspace)),
           'action_name': job['metadata'].get('action_name'),
           'timestamp': job['metadata'].get('timestamp'),
           'timestamp_clock': job['metadata'].get('timestamp_clock', 'unknown'),
           'alignment_status': job['metadata'].get('alignment_status', 'NOT_REPORTED')}
    if selected == 'general':
        cap['identity_scope'] = 'source_capture'
        cap['physical_asset_identity'] = 'unverified'
    code = {}
    if selected == 'legacy':
        for p in sorted((source / 'edge').glob('*.py')):
            code[p.name] = sha(p.read_bytes())
    atomic_json(attempt_dir / 'provenance.json', {
        'source_mode': job['mode'], 'source_sha256': job['image_sha256'],
        'configuration_hashes': receipts, 'legacy_code_sha256': code,
        'strategy': strategy, 'reader': selected,
        'identity_scope': 'commissioned_element' if selected == 'legacy' else 'source_capture',
        'created_at': utcnow(), 'labels_used': False})
    request = {'legacy_root': str(source), 'workspace': str(workspace),
               'strategy': strategy, 'reader': selected, 'capture': cap}
    atomic_json(attempt_dir / 'request.json', request)
    return read_json(workspace / 'config/runtime.json')


def asset_context(store, job, wait=8.0, sleep=time.sleep):
    """What the mission recorded about this inspection point (Orbit asset id, custom metadata).

    The mission stores this as a metadata record of the same action, usually within a
    second of the photo. A short wait covers the case where it arrives just after.
    """
    meta = job['metadata']
    context = {'group_name': meta.get('group_name'), 'channel': meta.get('channel'), 'asset_id': None,
               'custom_metadata': [], 'element_id': None, 'orbit_mission_id': None}
    found = _asset_context(store, meta, context, wait, sleep)
    # another extension's capture at the same stop (thermal, acoustic): the PTZ photo is only its context picture
    channels = store.action_channels(meta.get('group_name'), meta.get('action_name')) \
        if hasattr(store, 'action_channels') else []
    found['companions'] = [c for c in channels if COMPANION.search(c)][:8]
    return found


def memory_gate(free_bytes, gate, now):
    """(start now?, the level in GiB, the new gate state). ``gate`` = {'since': time waiting began or None,
    'low': this robot never reaches START_HEADROOM_GIB at rest}."""
    gate = dict(gate or {'since': None, 'low': False})
    if free_bytes >= START_HEADROOM_GIB * GIB:
        return True, START_HEADROOM_GIB, {'since': None, 'low': False}
    level = START_FALLBACK_GIB if gate['low'] else START_HEADROOM_GIB
    if free_bytes >= level * GIB:
        return True, level, gate
    if gate['since'] is None:
        gate['since'] = now
    if not gate['low'] and now - gate['since'] >= START_FALLBACK_AFTER:
        gate['low'] = True
        return free_bytes >= START_FALLBACK_GIB * GIB, START_FALLBACK_GIB, gate
    return False, level, gate


# Channels of other inspection extensions. A stop that stores one of these is a thermal or acoustic inspection: its PTZ
# photo is the context picture, not an instrument (248 of 248 such stops in 26 missions of 4 robots, 3-5 Dec 2026,
# including 3 named OCR whose PTZ photo shows a wall, a whole skid or a cut-off drive).
COMPANION = re.compile(r'^spot-cam-ir|thermal|acoustic|leakq|sorama', re.I)
COMPANION_SETTLE = 20     # seconds a queued photo waits so the other captures of its stop are known


def _asset_context(store, meta, context, wait, sleep):
    deadline = time.monotonic() + max(0.0, wait)
    while True:
        for record in store.action_metadata(meta.get('group_name'), meta.get('action_name')):
            data = ((record.get('associated_metadata') or {}).get('metadata') or {}).get('data')
            if isinstance(data, dict) and ('asset_id' in data or 'custom_metadata' in data or 'element_id' in data):
                if isinstance(data.get('asset_id'), str) and data['asset_id'].strip():
                    context['asset_id'] = data['asset_id'].strip()[:200]
                if isinstance(data.get('custom_metadata'), list):
                    context['custom_metadata'] = data['custom_metadata'][:20]
                context['element_id'] = data.get('element_id') if isinstance(data.get('element_id'), str) else None
                context['orbit_mission_id'] = data.get('mission_id') if isinstance(data.get('mission_id'), str) else None
                return context
        if time.monotonic() >= deadline:
            return context
        sleep(1.0)


def prepare_gauge(store, job, source, attempt_dir, strategy, gauges, assist, budget=None):
    """Isolated workspace for the CPU gauge reader. No label or reference value is copied."""
    entry = gauge_entry(job, gauges)
    workspace = attempt_dir / 'workspace'
    (workspace / 'config').mkdir(parents=True)
    receipts = {}
    settings = {'calibration': entry.get('calibration') if entry else None,
                'instrument': entry.get('instrument') if entry else None,
                'display': entry.get('display') if entry else None,
                'selector': {key: entry.get(key) for key in ('action_name', 'channel', 'group_prefix', 'mission')}
                if entry else None}
    atomic_json(workspace / 'config/gauge.json', settings)
    receipts['gauge'] = sha(json.dumps(settings, sort_keys=True).encode())
    runtime = {}
    # the local model is requested through the broker directory; the reader works without it
    settings['vlm'] = {'enabled': bool(assist), 'dir': str(store.root / 'vlm')}
    settings['budget_seconds'] = budget
    # the asset table (what each inspection photographs) lives with the data, so upgrades keep it
    settings['asset_table'] = str(store.root / 'assets.csv')
    atomic_json(workspace / 'config/gauge.json', settings)
    src = confined(store.root, job['image_path'])
    data = src.read_bytes()
    if sha(data) != job['image_sha256']:
        raise RuntimeError('Queued source checksum mismatch; do not infer on changed bytes')
    image = workspace / 'incoming' / (job['id'] + src.suffix)
    atomic_bytes(image, data)
    cap = {'capture_id': job['id'], 'element_id': None, 'image': str(image.relative_to(workspace)),
           'action_name': job['metadata'].get('action_name'), 'timestamp': job['metadata'].get('timestamp'),
           'timestamp_clock': job['metadata'].get('timestamp_clock', 'unknown'),
           'alignment_status': job['metadata'].get('alignment_status', 'NOT_REPORTED'),
           'identity_scope': 'commissioned_action' if entry else 'source_capture',
           'physical_asset_identity': 'unverified'}
    cap['context'] = asset_context(store, job, wait=8.0 if job['mode'] == 'live' else 0.0)
    kit = Path(__file__).resolve().parents[1]
    code = {'mission_inspection/hybrid.py': sha(Path(__file__).with_name('hybrid.py').read_bytes()),
            'mission_inspection/gauge_adapter.py': sha(Path(__file__).with_name('gauge_adapter.py').read_bytes())}
    for p in sorted((kit / 'gauge_reader').glob('*.py')):
        code['gauge_reader/' + p.name] = sha(p.read_bytes())
    atomic_json(attempt_dir / 'provenance.json', {
        'source_mode': job['mode'], 'source_sha256': job['image_sha256'],
        'configuration_hashes': receipts, 'reader_code_sha256': code, 'legacy_code_sha256': {},
        'strategy': strategy, 'reader': 'gauge', 'language_model_assistant_permitted': bool(assist),
        'identity_scope': cap['identity_scope'], 'created_at': utcnow(), 'labels_used': False})
    atomic_json(attempt_dir / 'request.json', {'legacy_root': str(source), 'workspace': str(workspace),
                                               'strategy': strategy, 'reader': 'gauge', 'capture': cap,
                                               'vlm_assist': bool(assist), 'budget_seconds': budget})
    return runtime


def stop_child(proc):
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=4)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=4)
    except ProcessLookupError:
        pass


def pinned_model(args, require_idle=True, lightweight=False):
    """Bind an unattended worker to one root-owned model generation.

    The cheap check during a running child uses the trusted model receipt,
    process identity and heartbeat without competing for its HTTP slot.
    """
    root = getattr(args, 'model_state_root', None)
    expected = getattr(args, 'expected_model_run', None)
    if root is None and expected is None:
        return True
    if (not root or not isinstance(expected, str) or not re.fullmatch(r'[0-9a-f]{32}', expected)
            or not Path(root).is_absolute()):
        raise ValueError('Unattended worker requires an absolute model-state root and exact model run ID')
    from .model_service import _trusted_record, foreground_owned, foreground_readiness, FOREGROUND_FRESHNESS
    try:
        path = Path(root) / 'model/state.json'
        record = _trusted_record(path)
        if record.get('run_id') != expected or record.get('state') != 'ready' or not foreground_owned(record):
            return False
        age = time.time() - record.get('last_check_at_epoch', 0)
        if not 0 <= age <= FOREGROUND_FRESHNESS:
            return False
        if not lightweight and not foreground_readiness(root, require_idle=require_idle):
            return False
        current = _trusted_record(path)
        return (current.get('run_id') == expected and current.get('controller') == record.get('controller')
                and current.get('state') == 'ready' and foreground_owned(current))
    except (OSError, ValueError, RuntimeError, TypeError):
        return False


def run_child(attempt, timeout=240, min_available=int(1.5 * GIB), sampler=memory, model_guard=None):
    response = attempt / 'response.json'
    previous = None
    proc = None
    started = time.monotonic()
    env = os.environ.copy()
    # The inference child does not need robot credentials.
    for key in list(env):
        if key.startswith(('SPOT_', 'ORBIT_')) or key in ('BOSDYN_CLIENT_USERNAME', 'BOSDYN_CLIENT_PASSWORD'):
            env.pop(key, None)
    env.update(PYTHONNOUSERSITE='1', PYTHONDONTWRITEBYTECODE='1')
    bridge = Path(__file__).with_name('legacy_bridge.py')
    with (attempt / 'child.log').open('wb') as log, (attempt / 'telemetry.jsonl').open('w') as telemetry:
        try:
            proc = subprocess.Popen([sys.executable, str(bridge), str(attempt / 'request.json'), str(response)],
                                    stdout=log, stderr=subprocess.STDOUT, start_new_session=True, env=env)
            while proc.poll() is None:
                if model_guard is not None and not model_guard():
                    raise RuntimeError('Pinned model generation changed or lost ownership; server cancellation UNCONFIRMED')
                snapshot = sampler()
                sample = {'at': utcnow(), 'memory': snapshot}
                try:
                    parts = Path('/proc/stat').read_text().splitlines()[0].split()[1:9]
                    counts = [int(p) for p in parts]
                    total, idle = sum(counts), counts[3] + counts[4]
                    if previous and total > previous[0]:
                        sample['cpu_busy_percent'] = 100 * (1 - (idle - previous[1]) / (total - previous[0]))
                    previous = total, idle
                except (OSError, ValueError, IndexError):
                    pass
                telemetry.write(json.dumps(sample) + '\n')
                telemetry.flush()
                if snapshot.get('MemAvailable', 0) < min_available:
                    raise RuntimeError('Host RAM guard crossed; client stopped; server cancellation UNCONFIRMED')
                if time.monotonic() - started > timeout:
                    raise TimeoutError('Reader deadline exceeded; server cancellation UNCONFIRMED')
                time.sleep(0.5)
            if not response.exists():
                raise RuntimeError('Reader exited %s without a response; see child.log' % proc.returncode)
            answer = read_json(response)
            answer['worker_wall_seconds'] = time.monotonic() - started
            answer['child_exit_code'] = proc.returncode
            return answer
        finally:
            if proc is not None:
                stop_child(proc)


def print_result(job, answer):
    r = answer.get('result', {})
    if isinstance(r.get('readings'), list):
        fields = '; '.join('%s=%s %s (%s)' % (
            field.get('label') or field.get('field_id') or 'reading',
            field.get('value') if field.get('status') == 'ok' and field.get('value') is not None else
            (field.get('candidate_value') if field.get('candidate_value') is not None else field.get('candidate_text')),
            field.get('unit') or '(unit unknown)', field.get('status', 'needs_review'))
            for field in r['readings'])
        print('%s | %s | %s | worker %.2fs' % (
            job['metadata'].get('action_name', job['id']), fields or 'no readable fields',
            r.get('status', 'error'), answer.get('worker_wall_seconds', 0)), flush=True)
        return
    print('%s | %s %s | %s | worker %.2fs' % (
        job['metadata'].get('action_name', job['id']),
        r.get('value') if r.get('status') == 'ok' and r.get('value') is not None else
        (r.get('candidate_value') if r.get('candidate_value') is not None else r.get('candidate_text')),
        r.get('unit') or '(unit unknown)',
        r.get('status', 'error'), answer.get('worker_wall_seconds', 0)), flush=True)


def _duration(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool) and
            math.isfinite(value) and value >= 0)


def result_envelope(answer, job, started, wall_started, timeout, child_started, error=None):
    """Persist source linkage and observed durations for successful and failed attempts.

    Worker wall time includes preparation and the child, excluding queue time.
    Model request time is the reader's client-side measurement, not GPU timing.
    Missing timing/confidence is unknown; it is never filled with a fabricated zero.
    """
    if not isinstance(answer, dict):
        answer = {'reader_response_diagnostic': answer} if answer is not None else {}
    answer.setdefault('ok', False)
    if error is not None:
        answer.update(ok=False, error=clean_error(error), server_cancellation_confirmed=False)
    row = answer.get('result')
    if not isinstance(row, dict):
        if row is not None:
            answer['reader_result_diagnostic'] = row
        row = {'status': 'error', 'value': None, 'candidate_value': None, 'unit': None,
               'reading_marks': [], 'marks_status': 'unavailable', 'annotation_status': 'unavailable',
               'confidence': None, 'confidence_basis': 'not_calibrated',
               'reasons': [answer.get('error') or 'Reader did not return a result']}
        answer['result'] = row
    elapsed = max(0.0, time.monotonic() - started)
    queue_wait = max(0.0, wall_started - job['created'])
    timing = row.get('timings') if isinstance(row.get('timings'), dict) else {}
    model_seconds = timing.get('vlm_seconds')
    metadata = job['metadata']
    answer.update(worker_wall_seconds=elapsed, queue_wait_seconds=queue_wait,
                  queue_wait_exceeded_300_seconds=queue_wait >= 300,
                  completed_at=utcnow(), attempt_deadline_seconds=timeout,
                  attempt_deadline_exceeded=elapsed > timeout,
                  inference_below_300_seconds=elapsed < 300,
                  child_started=child_started,
                  model_request_wall_seconds=model_seconds if _duration(model_seconds) else None,
                  model_timing_basis='reader_measured_client_request_wall_time' if _duration(model_seconds) else 'unavailable',
                  capture_timestamp=metadata.get('timestamp'),
                  capture_clock=metadata.get('timestamp_clock', 'unknown'),
                  source_capture={'capture_id': job['id'], 'attempt': job['attempts'],
                                  'original_image_path': job['image_path'],
                                  'original_image_sha256': job['image_sha256'],
                                  'metadata': metadata})
    answer['capture_to_result_seconds'] = None
    answer['capture_to_result_below_300_seconds'] = None
    try:
        captured = datetime.datetime.fromisoformat(metadata['timestamp'].replace('Z', '+00:00'))
        if captured.tzinfo is not None and answer['capture_clock'] in ('local_utc', 'orbit_api_utc'):
            lag = time.time() - captured.timestamp()
            if lag >= 0:
                answer['capture_to_result_seconds'] = lag
                answer['capture_to_result_below_300_seconds'] = lag < 300
    except (KeyError, ValueError, TypeError, AttributeError):
        pass
    return answer


def reuse_live_result(store, job):
    """Finish a collected photo with the live service's reading of the very same bytes.

    The robot can both store a plain photo of an inspection and send it to the live
    service. When the bytes are identical, reading it again would only cost time and
    could give a second, slightly different value. Only an exact checksum match is
    reused; a near-identical photo is read normally (and the miss is recorded).
    """
    source = store.live_result_for(job['image_sha256'])
    if source is None or not isinstance(source.get('result'), dict):
        nearby = store.recent_live_jobs(job['created'])
        if nearby:
            store.event('live_reuse_miss', {
                'job': job['id'], 'image_sha256': job['image_sha256'],
                'live_jobs': [{'job': other['id'], 'image_sha256': other['image_sha256'], 'state': other['state'],
                               'created_seconds_apart': round(other['created'] - job['created'], 1)}
                              for other in nearby[:5]]})
        return False
    import copy
    answer = copy.deepcopy(source['result'])
    answer['source_capture'] = {'capture_id': job['id'], 'attempt': job['attempts'],
                                'original_image_path': job['image_path'],
                                'original_image_sha256': job['image_sha256'], 'metadata': job['metadata']}
    answer['capture_timestamp'] = job['metadata'].get('timestamp')
    answer['capture_clock'] = job['metadata'].get('timestamp_clock', 'unknown')
    answer['result_reused_from'] = {'job': source['id'], 'service': 'live',
                                    'reason': 'Identical image bytes were already read by the live service',
                                    'at': utcnow()}
    row = answer.get('result') or {}
    if row.get('source_sha256') not in (None, job['image_sha256']):
        return False
    store.finish(job['id'], 'done', answer)
    store.event('live_result_reused', {'job': job['id'], 'from': source['id']})
    print_result(job, answer)
    return True


def resume_configuration_jobs(store):
    """Caller must hold worker.lock. Resume only proven pre-request blocks.

    Old interrupted jobs, HTTP failures, completed results, and manual retries
    never satisfy this marker. This does not clear the persistent circuit.
    """
    resumed = []
    for job in store.jobs(100000):
        marker = store.get('configuration_blocked:' + job['id'])
        if (job['state'] == 'blocked' and job['result'] is None and isinstance(marker, dict)
                and marker.get('inference_submitted') is False
                and marker.get('attempt') == job['attempts']
                and marker.get('error') == job['error']):
            store.retry(job['id'])
            resumed.append(job['id'])
    if resumed:
        store.event('configuration_resumed', {'jobs': resumed, 'inference_previously_submitted': False})
    return resumed


def work(store, args):
    if not args.enable_inference:
        raise RuntimeError('Inference is off by default. Add --enable-inference only for a supervised test.')
    if args.strategy not in ('fast', 'hybrid'):
        raise ValueError('Unsupported strategy')
    if not _duration(args.timeout) or not 0 < args.timeout <= MAX_TIMEOUT:
        raise ValueError('Whole-attempt timeout must be positive and at most %d seconds' % MAX_TIMEOUT)
    reader = getattr(args, 'reader', 'legacy')
    if reader not in READERS:
        raise ValueError('Unsupported reader mode')
    gauge = reader == 'gauge'
    source = Path(args.legacy_root).resolve()
    if reader == 'legacy' and not (source / 'edge/hybrid.py').is_file():
        raise RuntimeError('Installed standalone-v2 reader not found; nothing changed')
    # The CPU gauge reader needs neither the earlier reader installation nor a model.
    has_runtime = (source / 'config/runtime.json').is_file()
    runtime = read_json(source / 'config/runtime.json') if has_runtime or not gauge else {}
    url = runtime.get('existing_vlm', {}).get('url', 'http://127.0.0.1:8080/v1')
    mapping = read_json(args.bindings) if args.bindings else {'bindings': []}
    gauges = None
    assist_wanted = bool(gauge and getattr(args, 'vlm_assist', False))
    if gauge:
        from .gauge_registry import load as load_gauges
        # Fail at start on a broken registry; it is read again for every image so that an
        # approval made between two captures applies to the next one.
        gauges = load_gauges(args.gauges) if getattr(args, 'gauges', None) else {'gauges': []}
    allowed = ['replay'] + (['live', 'ncb'] if args.allow_live else [])
    generation_pinned = (not gauge) and (getattr(args, 'model_state_root', None) is not None or
                                         getattr(args, 'expected_model_run', None) is not None)
    completed, attempted, soft_failures = 0, 0, 0
    paused_for_memory = False
    mem_gate = {'since': None, 'low': False}
    inference_lock = source / 'state/inference.lock'
    if gauge and not (source / 'state').is_dir():
        inference_lock = store.root / 'gauge-inference.lock'
    service_id = getattr(args, 'service_id', None)

    def status(state, **detail):
        now = time.time()
        detail.update(state=state, service_id=service_id, reader=reader,
                      at=now, last_poll=now, failed=(state == 'halted'))
        store.set('worker_status', detail)

    with lock(store.root / 'worker.lock'), lock(inference_lock):
        status('starting')
        if store.recover_interrupted():
            store.set('worker_halt', {'reason': 'Interrupted work recovered as blocked; explicit review needed'})
        halt = store.get('worker_halt')
        if halt:
            status('halted', reason=halt.get('reason', 'Persistent worker circuit is open'))
            raise RuntimeError('Persistent worker circuit is open: %s. See README recovery.' % halt)
        if getattr(args, 'resume_configuration', False):
            resumed = resume_configuration_jobs(store)
            if resumed:
                print('Resumed %s configuration-only blocked capture(s).' % len(resumed), flush=True)
        while args.watch or attempted < args.limit:
            storage = store.get('storage_health') or {}
            if storage.get('pause_new_work') is True:
                status('paused_storage', reason='Storage pressure: new inference waits; captured evidence is preserved',
                       free_bytes=storage.get('free_bytes'), minimum_free_bytes=storage.get('minimum_free_bytes'))
                if args.watch:
                    time.sleep(5)
                    continue
                return
            # A disabled/pressured model never prevents the separate collector from queuing data.
            free = memory().get('MemAvailable', 0)
            was_low = mem_gate['low']
            enough, start_gib, mem_gate = memory_gate(free, mem_gate, time.monotonic())
            if mem_gate['low'] and not was_low:
                # this Core I/O does not reach 2.1 GiB free at rest: it starts photos at the lower level from now on
                store.event('low_memory_robot', {'free_gib': round(free / GIB, 2), 'start_gib': start_gib})
            if not enough:
                reason = ('Waiting for %.2f GiB free (other extensions busy)' % start_gib if not mem_gate['low']
                          else 'Too little memory for the reader: waiting for %.2f GiB free' % start_gib)
                status('paused', reason=reason)
                if not paused_for_memory:
                    print('Worker waiting: less than %.2f GiB available before starting an image.' % start_gib,
                          flush=True)
                paused_for_memory = True
                if args.watch:
                    time.sleep(5)
                    continue
                return
            if generation_pinned and not pinned_model(args):
                status('paused_model_generation', reason='Waiting for this worker\'s exact owned model generation; no image claimed',
                       expected_model_run=getattr(args, 'expected_model_run', None))
                if args.watch:
                    time.sleep(5)
                    continue
                return
            model_required = (not gauge) and (args.strategy == 'hybrid' or reader in ('general', 'auto'))
            if model_required:
                try:
                    model_idle(url)
                except Exception as error:
                    status('paused', reason=clean_error(error), inference_submitted_by_this_check=False)
                    if args.watch:
                        time.sleep(5)
                        continue
                    raise
            paused_for_memory = False
            status('ready', model_required=model_required)
            job = store.claim(allowed, settle=COMPANION_SETTLE if args.allow_live else 0)
            if job is None:
                if args.watch:
                    status('idle', returned_this_session=completed, attempted_this_session=attempted)
                    time.sleep(2)
                    continue
                break
            if job['mode'] == 'live' and reuse_live_result(store, job):
                completed += 1
                continue
            attempt = store.root / 'attempts' / job['id'] / str(job['attempts'])
            started, wall_started = time.monotonic(), time.time()
            attempted += 1
            child_started = False
            attempt_created = False
            answer = None
            try:
                attempt.mkdir(parents=True, exist_ok=False)
                attempt_created = True
                status('processing', job=job['id'])
                assist = False
                # The local model is started on demand by its broker, which also checks free memory.
                assist = assist_wanted
                try:
                    if gauge and getattr(args, 'gauges', None):
                        try:
                            gauges = load_gauges(args.gauges)
                        except (OSError, ValueError) as registry_error:
                            raise ConfigurationError('Gauge registry cannot be read (%s); image retained'
                                                     % clean_error(registry_error))
                    prepare(store, job, source, mapping, attempt, args.strategy, reader=reader,
                            gauges=gauges, assist=assist,
                            budget=max(30.0, args.timeout - (time.monotonic() - started) - 20.0))
                except ConfigurationError as config_error:
                    failure = result_envelope(None, job, started, wall_started, args.timeout, False, config_error)
                    failure['inference_submitted'] = False
                    atomic_json(attempt / 'failure.json', failure)
                    store.finish(job['id'], 'blocked', error=clean_error(config_error))
                    store.set('configuration_blocked:' + job['id'], {
                        'attempt': job['attempts'], 'inference_submitted': False,
                        'error': clean_error(config_error), 'at': utcnow()})
                    store.event('configuration_required', {'job': job['id'], 'error': clean_error(config_error)})
                    continue
                remaining = args.timeout - (time.monotonic() - started)
                if remaining <= 0:
                    raise TimeoutError('Attempt deadline exhausted during preparation; no model request submitted')
                if generation_pinned:
                    if not pinned_model(args):
                        raise RuntimeError('Pinned model generation changed during preparation; no model request submitted')
                    provenance = read_json(attempt / 'provenance.json')
                    provenance['pinned_model_run_id'] = args.expected_model_run
                    atomic_json(attempt / 'provenance.json', provenance)
                    remaining = args.timeout - (time.monotonic() - started)
                    if remaining <= 0:
                        raise TimeoutError('Attempt deadline exhausted during model ownership checks; no request submitted')
                child_started = True
                child_options = {'timeout': remaining}
                if generation_pinned:
                    child_options['model_guard'] = lambda: pinned_model(args, require_idle=False, lightweight=True)
                answer = run_child(attempt, **child_options)
                if generation_pinned and not pinned_model(args):
                    raise RuntimeError('Pinned model generation was not confirmed after inference; returned diagnostics preserved')
                if not isinstance(answer, dict) or type(answer.get('ok')) is not bool:
                    raise RuntimeError('Reader response lacks a boolean completion outcome')
                answer['child_wall_seconds'] = answer.get('worker_wall_seconds')
                if time.monotonic() - started > args.timeout:
                    raise TimeoutError('Whole-attempt deadline exceeded; returned diagnostics preserved')
                if answer['ok'] and not isinstance(answer.get('result'), dict):
                    raise RuntimeError('Successful reader response lacks a result object')
                answer = result_envelope(answer, job, started, wall_started, args.timeout, child_started)
                if generation_pinned:
                    answer.update(pinned_model_run_id=args.expected_model_run, model_generation_verified=True)
                row = answer['result']
                # Only the worker may create a spool-relative annotation pointer.
                # Child-provided paths must pass the isolated-output check below.
                supplied_pointer = row.pop('marked_image_path', None)
                if row.get('marked_image'):
                    marked = confined(attempt / 'workspace', row['marked_image'])
                    output = (attempt / 'workspace' / 'output').resolve()
                    if output not in marked.parents:
                        raise RuntimeError('Annotated image must belong to this attempt output directory')
                    if marked.is_file():
                        row['marked_image_path'] = str(marked.relative_to(store.root))
                    else:
                        row.pop('marked_image', None)
                        row.pop('marked_image_path', None)
                        row.pop('marked_image_sha256', None)
                        row['marks_status'] = 'unavailable'
                        row['annotation_status'] = 'unavailable'
                        row.setdefault('reasons', []).append('Declared annotation file is missing; original image is retained')
                elif supplied_pointer or row.get('annotation_status') == 'available':
                    row.pop('marked_image_sha256', None)
                    row['marks_status'] = 'unavailable'
                    row['annotation_status'] = 'unavailable'
                    row.setdefault('reasons', []).append('No annotation in this attempt output; original image is retained')
                if row.get('source_sha256') not in (None, job['image_sha256']):
                    raise RuntimeError('Reader source hash differs from queued original')
                row['source_sha256'] = job['image_sha256']

                # Always preserve the response before interpreting its status.
                atomic_json(attempt / 'worker_response.json', answer)
                if not answer.get('ok'):
                    error = clean_error(answer.get('error') or answer.get('result', {}).get('reasons') or 'Reader error')
                    store.finish(job['id'], 'error', answer, error)
                    soft_failures += 1
                    if gauge and soft_failures < SOFT_FAILURE_LIMIT:
                        # A CPU-only reader holds no model state: one bad image must not stop the
                        # mission's remaining readings. Repeated failures still open the circuit.
                        store.event('gauge_reader_error', {'job': job['id'], 'error': error,
                                                           'consecutive_failures': soft_failures,
                                                           'image_retried': False})
                        print('READER ERROR (image kept, not retried):', attempt, flush=True)
                        continue
                    store.set('worker_halt', {'job': job['id'], 'reason': error,
                                             'server_cancellation_confirmed': False})
                    status('halted', job=job['id'], reason=error)
                    print('WORKER HALTED. Image and error response retained:', attempt, flush=True)
                    return
                store.finish(job['id'], 'done', answer)
                completed += 1
                soft_failures = 0
                print_result(job, answer)
                if memory().get('MemAvailable', 0) < int(1.5 * GIB):
                    # other extensions are using the memory: the result is kept, the next photo waits for room
                    store.event('post_result_memory_low', {'job': job['id']})
                    status('paused', reason='Post-result RAM guard; returned result preserved')
            except BaseException as error:
                # A request could already be at the model. Never automatically resubmit it.
                detail = clean_error(error)
                answer = result_envelope(answer, job, started, wall_started, args.timeout, child_started, detail)
                if generation_pinned:
                    answer.update(pinned_model_run_id=args.expected_model_run, model_generation_verified=False)
                if attempt_created:
                    atomic_json(attempt / 'failure.json', answer)
                else:
                    store.event('attempt_storage_failed', {'job': job['id'], 'attempt': job['attempts'],
                                                          'error': detail, 'existing_files_preserved': True})
                if store.job(job['id'])['state'] == 'processing':
                    try:
                        json.dumps(answer, allow_nan=False)
                    except (ValueError, TypeError):
                        answer = None
                    store.finish(job['id'], 'blocked', answer, detail)
                guard_stop = 'ram guard' in detail.lower()
                if not guard_stop:
                    # a memory-guard stop is the Core I/O being busy, not a reader fault: it never halts the worker
                    soft_failures += 1
                if guard_stop and gauge:
                    store.event('gauge_reader_interrupted', {'job': job['id'], 'error': detail,
                                                             'consecutive_failures': soft_failures,
                                                             'image_retried': 'when memory allows'})
                    status('paused', reason=detail, job=job['id'])
                    time.sleep(30 if args.watch else 0)
                    continue
                if (gauge and isinstance(error, (RuntimeError, TimeoutError, OSError, ValueError))
                        and soft_failures < SOFT_FAILURE_LIMIT):
                    # Deadline or memory guard during a CPU-only read: the image stays blocked and is
                    # not retried; the worker waits and carries on with the next capture.
                    store.event('gauge_reader_interrupted', {'job': job['id'], 'error': detail,
                                                             'consecutive_failures': soft_failures,
                                                             'image_retried': False})
                    status('paused', reason=detail, job=job['id'])
                    time.sleep(15 if args.watch else 0)
                    continue
                store.set('worker_halt', {'job': job['id'], 'reason': detail,
                                         'server_cancellation_confirmed': False})
                status('halted', job=job['id'], reason=detail)
                raise
        status('idle', returned_this_session=completed, attempted_this_session=attempted)
        print('WORKER SESSION COMPLETE:', completed, 'returned results from', attempted,
              'attempted images. Accuracy not scored.', flush=True)
