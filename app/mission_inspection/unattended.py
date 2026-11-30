"""Unprivileged continuous pilot runner; the model has a separate privileged unit.

Capture/publication survive model faults. A failed inference is never retried;
only a new owned, healthy model generation can permit the next queued image.
"""
import json
import hashlib
import os
from pathlib import Path
import signal
import socket
from datetime import datetime
import time
import uuid

from . import services
from .credentials import robot_credentials
from .storage_health import maintenance_tick
from .util import atomic_json, clean_error, lock, read_json, utcnow

SERVICE_NAMES = ('collector', 'publisher', 'worker')
RESTART_REQUEST = Path('/run/project-gauge-ai/requests/model-restart.json')


def boot_id():
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def controller_owned(record):
    try:
        pid = int(record['pid'])
        if record['boot_id'] != boot_id() or services.start_ticks(pid) != record['start_ticks']:
            return False
        command = Path('/proc/%d/cmdline' % pid).read_bytes().split(b'\0')
        return (str(Path(record['release']) / 'service_entry.py').encode() in command and
                b'run' in command and Path('/proc/%d' % pid).stat().st_uid == record['uid'])
    except (KeyError, ValueError, OSError):
        return False


def model_snapshot(config, require_idle=False):
    from .model_service import foreground_readiness
    root = Path(config['model_state_root'])
    try:
        before = read_json(root / 'model/state.json')
    except (OSError, ValueError):
        return {'ready': False, 'reason': 'Model state is not yet available'}
    if not foreground_readiness(root, require_idle=require_idle):
        return {'ready': False, 'reason': 'Root-owned foreground model is not freshly ready',
                'state': before.get('state'), 'last_run_id': before.get('run_id'),
                'last_error': clean_error(before['error']) if before.get('error') else None,
                'guard_reasons': before.get('guard_reasons', []),
                'memory_failure': before.get('memory_failure'),
                'disk_failure': before.get('disk_failure'),
                'diagnostic_command': 'sudo journalctl -u project-gauge-model.service -n 100 --no-pager'}
    record = read_json(root / 'model/state.json')
    if record.get('run_id') != before.get('run_id') or record.get('state') != 'ready':
        return {'ready': False, 'reason': 'Model generation changed during readiness verification'}
    return {'ready': True, 'run_id': record['run_id'], 'image_id': record.get('image_id'),
            'state': record.get('state'), 'controller': record.get('controller'),
            'vision_cuda_attention_observed': True}


def configuration_fingerprint(config):
    """Pin nonsecret protected settings; never hash a password into an export."""
    values = {'service': config}
    application = read_json(config['application_config'])
    for key, path in [('application', config['application_config']), ('runtime', config['runtime_config']),
                      ('bindings', application.get('bindings'))]:
        if path:
            values[key] = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    legacy = Path(application.get('legacy_root', '/nonexistent'))
    for relative in ('config/runtime.json', 'config/assets.json', 'config/profiles.json'):
        path = legacy / relative
        if path.is_file():
            values['reader:' + relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    if (legacy / 'edge').is_dir():
        for path in sorted((legacy / 'edge').rglob('*.py')):
            values['reader:' + str(path.relative_to(legacy))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashlib.sha256(json.dumps(values, sort_keys=True, allow_nan=False).encode()).hexdigest()


def service_check(store, name, now=None):
    now = time.time() if now is None else now
    path = services.service_record(store, name)
    record = read_json(path) if path.exists() else {}
    raw = store.get(name + '_status') or {}
    raw = raw if raw.get('service_id') == record.get('service_id') else {}
    stamp = raw.get('last_poll')
    age = now - stamp if type(stamp) in (int, float) else None
    fresh = age is not None and 0 <= age <= (260 if name == 'worker' and raw.get('state') == 'processing' else 90)
    alive = bool(record and services.owned_running(record))
    if name == 'worker':
        ready = fresh and raw.get('state') in ('ready', 'idle', 'processing')
    else:
        ready = fresh and raw.get('connected') is True and raw.get('first_poll') is not None
    return {'owned_alive': alive, 'ready': bool(alive and ready and not raw.get('failed')),
            'service_id': record.get('service_id'), 'fresh': fresh,
            'heartbeat_age_seconds': age, 'state': raw.get('state') or raw.get('phase'),
            'reason': raw.get('reason') or raw.get('error'), 'log': record.get('log')}


def status(store, config):
    now = time.time()
    raw = store.get('unattended_status') or {}
    controller = raw.get('controller') or {}
    stamp = raw.get('last_poll')
    fresh = type(stamp) in (int, float) and 0 <= now - stamp <= 30
    controller_ok = controller_owned(controller)
    try:
        config_ok = (controller.get('configuration_fingerprint') == configuration_fingerprint(config) and
                     controller.get('release') == config['release'] and
                     controller.get('uid') == config['service_uid'])
    except (OSError, ValueError, KeyError):
        config_ok = False
    try:
        model = model_snapshot(config)
    except Exception as error:
        model = {'ready': False, 'reason': clean_error(error)}
    checks = {name: service_check(store, name, now) for name in SERVICE_NAMES}
    for name, check in checks.items():
        path = services.service_record(store, name)
        record = read_json(path) if path.exists() else {}
        check['configuration_pinned'] = record.get('deployment_release') == config['release']
        if name == 'worker':
            check['configuration_pinned'] = bool(check['configuration_pinned'] and
                                                 record.get('model_run_id') == model.get('run_id'))
        check['ready'] = bool(check['ready'] and check['configuration_pinned'])
    storage = store.get('storage_health') or {}
    halt = store.get('worker_halt')
    armed = bool(fresh and controller_ok and config_ok and model['ready'] and not halt and
                 not storage.get('pause_new_work') and all(x['ready'] for x in checks.values()))
    from .pilot import delivery_counts
    return {'schema': 'project-gauge-ai/unattended-status/1', 'at': utcnow(),
            'session_id': controller.get('session_id'),
            'deployment_release': controller.get('release'),
            'configuration_fingerprint': controller.get('configuration_fingerprint'),
            'armed_for_capture': armed, 'controller_alive': controller_ok,
            'controller_fresh': bool(fresh), 'phase': raw.get('phase'),
            'configuration_pinned': config_ok,
            'model': model, 'services': checks, 'storage': storage,
            'worker_halt': halt, 'recovery': store.get('unattended_recovery'),
            'retry_policy': store.get('unattended_retries', {}),
            'queue': store.summary(), 'publication_queue': store.publication_summary(),
            'delivery': delivery_counts(store),
            'orbit': {'required_for_local_operation': False,
                      'state': 'not_checked_from_this_host',
                      'basis': 'Spot native synchronization carries the associated artifacts; use separate Orbit proof'},
            'qualification': 'Armed health is not measured reading accuracy, latency, or Orbit delivery',
            'last_error': raw.get('last_error')}


class Runner:
    def __init__(self, store, config, clock=time.time, model_reader=model_snapshot):
        self.store, self.config, self.clock, self.model_reader = store, config, clock, model_reader
        self.local = read_json(config['application_config'])
        if self.local.get('source') != 'daq':
            raise ValueError('Unattended operation requires the original robot DAQ source')
        self.controller = {'pid': os.getpid(), 'start_ticks': services.start_ticks(os.getpid()),
                           'boot_id': boot_id(), 'uid': os.geteuid(), 'release': config['release'],
                           'session_id': uuid.uuid4().hex,
                           'configuration_fingerprint': configuration_fingerprint(config)}
        self.stopped = False
        self.last_error = None
        self.commands = self._commands()

    def _commands(self):
        cfg = self.local
        interval = cfg.get('interval', 5)
        timeout = cfg.get('timeout', 240)
        if type(interval) not in (int, float) or not 1 <= interval <= 15:
            raise ValueError('Capture interval must be between one and fifteen seconds')
        if type(timeout) not in (int, float) or not 10 <= timeout <= 240:
            raise ValueError('Inference timeout must be between ten and 240 seconds')
        robot = self.config['robot']
        user = self.config['robot_username']
        if cfg.get('robot') != robot:
            raise ValueError('Robot configuration changed; run the one-time setup again')
        collector = ['collect', '--robot', robot, '--username', user, '--epoch', cfg['epoch'],
                     '--start-now', '--interval', str(interval), '--discover-daq-files',
                     '--expected-robot-serial', self.config['robot_serial']]
        publisher = ['publish-daq', '--robot', robot, '--username', user, '--watch',
                     '--expected-robot-serial', self.config['robot_serial']]
        worker = ['worker', '--enable-inference', '--allow-live', '--watch', '--reader', 'auto',
                  '--strategy', cfg.get('strategy', 'hybrid'), '--legacy-root', cfg['legacy_root'],
                  '--timeout', str(timeout)]
        if cfg.get('bindings'):
            worker += ['--bindings', cfg['bindings']]
        return {'collector': collector, 'publisher': publisher, 'worker': worker}

    def _record(self, name):
        path = services.service_record(self.store, name)
        return read_json(path) if path.exists() else None

    def _failure(self, name, record, reason):
        retry = self.store.get('unattended_retries', {})
        current = retry.get(name, {})
        marker = (record or {}).get('service_id') or 'launch-' + str(int(self.clock()))
        if current.get('observed_dead_service_id') == marker:
            return current
        now = self.clock()
        history = [x for x in current.get('failure_times', []) if 0 <= now - x < 3600]
        history.append(now)
        # Read-side startup outages keep a bounded five-minute retry. Worker
        # faults open a longer circuit; known bad credentials stop immediately.
        delay = min(300, 10 * 2 ** min(len(history) - 1, 5))
        long_circuit = name == 'worker' or 'Authentication failed' in str(reason)
        if long_circuit and len(history) >= 5:
            delay = max(delay, 3600 - (now - history[0]))
        current = {'observed_dead_service_id': marker, 'failure_times': history,
                   'next_start_at': now + delay, 'circuit_open': long_circuit and len(history) >= 5,
                   'last_reason': clean_error(reason),
                   'credential_revision': self.config.get('credential_revision')}
        if name in ('collector', 'publisher') and any(word in str(reason) for word in (
                'InvalidLoginError', 'TemporarilyLockedOutError', 'Robot rejected')):
            current.update(authentication_blocked=True, circuit_open=True,
                           action='Run one-time setup with --rotate-credentials; no automatic login retry')
        retry[name] = current
        self.store.set('unattended_retries', retry)
        self.store.event('unattended_component_backoff', {'component': name, 'delay_seconds': delay,
                                                        'reason': clean_error(reason)})
        return current

    def _ensure(self, name, allow_start=True, model=None):
        record = self._record(name)
        expected_command = list(self.commands[name])
        if name == 'worker':
            generation = (model or {}).get('run_id') or (record or {}).get('model_run_id')
            if generation:
                expected_command += ['--model-state-root', self.config['model_state_root'],
                                     '--expected-model-run', generation]
        if record and services.owned_running(record):
            if record.get('deployment_release') != self.config['release'] or record.get('command') != expected_command:
                raise RuntimeError('A different managed %s is active; it was not replaced' % name)
            raw = self.store.get(name + '_status') or {}
            stamp = raw.get('at') or raw.get('last_poll') or record.get('started_at')
            if isinstance(stamp, str):
                try:
                    stamp = datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp()
                except ValueError:
                    stamp = None
            if type(stamp) in (int, float) and self.clock() - stamp > (300 if name == 'worker' else 360):
                if name == 'worker' and not self.store.get('worker_halt'):
                    self.store.set('worker_halt', {'reason': 'Owned worker heartbeat exceeded its bounded deadline',
                                                  'job': raw.get('job'), 'server_cancellation_confirmed': False})
                services.stop(self.store, name)
                self._failure(name, record, 'Stale owned component stopped after bounded heartbeat deadline')
                return None
            return record
        retry = self.store.get('unattended_retries', {}).get(name, {})
        if (retry.get('authentication_blocked') and
                retry.get('credential_revision') != self.config.get('credential_revision')):
            retries = self.store.get('unattended_retries', {})
            retries[name] = {'observed_dead_service_id': (record or {}).get('service_id'),
                             'credential_revision': self.config.get('credential_revision'), 'next_start_at': 0}
            self.store.set('unattended_retries', retries)
            retry = retries[name]
        if record and retry.get('observed_dead_service_id') != record.get('service_id'):
            state = self.store.get(name + '_status') or {}
            retry = self._failure(name, record, state.get('reason') or state.get('error') or 'Component exited')
        if retry.get('authentication_blocked'):
            return None
        if not allow_start or self.clock() < retry.get('next_start_at', 0):
            return None
        secret = None
        if name in ('collector', 'publisher'):
            document = robot_credentials(self.config['robot_credential_file'], expected_robot=self.config['robot'])
            if document['robot_serial'] != self.config['robot_serial']:
                raise ValueError('Robot identity changed; stored credentials cannot silently retarget the pipeline')
            secret = {key: document[key] for key in ('username', 'password')}
        try:
            launched = services.launch(self.store, name, expected_command, credentials=secret, journal=True)
            launched['deployment_release'] = self.config['release']
            if model:
                launched['model_run_id'] = model['run_id']
                self.store.set('unattended_worker_model_run_id', model['run_id'])
            atomic_json(services.service_record(self.store, name), launched)
            return launched
        except Exception as error:
            self._failure(name, None, type(error).__name__)
            raise
        finally:
            secret = None

    def _recover_halt(self, model):
        halt = self.store.get('worker_halt')
        if not halt:
            return True
        worker = self._record('worker')
        if worker and services.owned_running(worker):
            return False
        recovery = self.store.get('unattended_recovery') or {}
        if not recovery or recovery.get('halt_fingerprint') != json.dumps(halt, sort_keys=True):
            recovery = {'halt_fingerprint': json.dumps(halt, sort_keys=True),
                        'failed_model_run_id': self.store.get('unattended_worker_model_run_id') or model.get('run_id'),
                        'created_at': self.clock(), 'request_written': False,
                        'failed_images_retried': False, 'phase': 'waiting_for_new_model'}
            self.store.set('unattended_recovery', recovery)
        old_run = recovery.get('failed_model_run_id')
        if model.get('ready') and model.get('run_id') == old_run and not recovery['request_written']:
            request = {'schema': 'project-gauge-ai/model-restart/1', 'model_run_id': old_run,
                       'request_id': uuid.uuid4().hex, 'reason_class': 'worker_halt'}
            atomic_json(RESTART_REQUEST, request)
            recovery.update(request_written=True, request_id=request['request_id'], requested_at=self.clock())
            self.store.set('unattended_recovery', recovery)
            return False
        if not model.get('ready') or model.get('run_id') == old_run:
            return False
        # New generation proof includes identity, GPU/FA, fresh heartbeat and
        # an idle model. Old in-flight jobs are blocked, never queued again.
        fresh = self.model_reader(self.config, require_idle=True)
        if not fresh.get('ready') or fresh.get('run_id') != model.get('run_id'):
            return False
        with lock(self.store.root / 'worker.lock'):
            if worker and services.owned_running(worker):
                return False
            blocked = self.store.recover_interrupted()
            self.store.event('unattended_halt_reconciled', {'at': utcnow(), 'previous_halt': halt,
                'previous_model_run_id': old_run, 'new_model_run_id': fresh['run_id'],
                'interrupted_jobs_preserved_as_blocked': blocked, 'failed_images_retried': False})
            self.store.set('worker_halt', None)
        recovery.update(phase='reconciled_new_model', resolved_at=self.clock(), new_model_run_id=fresh['run_id'])
        self.store.set('unattended_recovery', recovery)
        return True

    def tick(self):
        if configuration_fingerprint(self.config) != self.controller['configuration_fingerprint']:
            worker = self._record('worker')
            if (worker and worker.get('deployment_release') == self.config['release'] and
                    services.owned_running(worker)):
                raw = self.store.get('worker_status') or {}
                if raw.get('state') == 'processing' and not self.store.get('worker_halt'):
                    self.store.set('worker_halt', {'reason': 'Reader configuration changed during inference',
                                                  'job': raw.get('job'), 'server_cancellation_confirmed': False})
                services.stop(self.store, 'worker')
            raise RuntimeError('Protected service configuration changed; stop and rearm the pilot')
        health = maintenance_tick(self.store, self.config)
        try:
            model = self.model_reader(self.config)
        except Exception as error:
            model = {'ready': False, 'reason': clean_error(error)}
        # Capture and publication are independent of model readiness and Orbit.
        self._ensure('collector', allow_start=not health.get('pause_new_work'))
        self._ensure('publisher')
        worker = self._record('worker')
        if (worker and services.owned_running(worker) and model.get('ready') and
                worker.get('deployment_release') == self.config['release'] and
                worker.get('model_run_id') != model.get('run_id')):
            current = self.store.get('worker_status') or {}
            if current.get('state') == 'processing' and not self.store.get('worker_halt'):
                self.store.set('worker_halt', {'reason': 'Model generation changed while a worker request was active',
                                               'job': current.get('job'), 'server_cancellation_confirmed': False})
            services.stop(self.store, 'worker')
            self._failure('worker', worker, 'Worker replaced after root model generation changed')
        if worker and not services.owned_running(worker):
            with lock(self.store.root / 'worker.lock'):
                blocked = self.store.recover_interrupted()
                if blocked and not self.store.get('worker_halt'):
                    self.store.set('worker_halt', {'reason': 'Dead worker left an interrupted request',
                                                   'server_cancellation_confirmed': False})
        may_infer = self._recover_halt(model)
        self._ensure('worker', allow_start=bool(model.get('ready') and may_infer and
                                               not health.get('pause_new_work')), model=model if model.get('ready') else None)
        checks = {name: service_check(self.store, name, self.clock()) for name in SERVICE_NAMES}
        armed = bool(model.get('ready') and not self.store.get('worker_halt') and
                     not health.get('pause_new_work') and all(c['ready'] for c in checks.values()))
        current = {'schema': 'project-gauge-ai/unattended-runner/1', 'controller': self.controller,
                   'last_poll': self.clock(), 'at': utcnow(), 'phase': 'armed' if armed else 'recovering_or_waiting',
                   'armed': armed, 'model_run_id': model.get('run_id'), 'model_ready': model.get('ready'),
                   'services': checks, 'last_error': self.last_error}
        self.store.set('unattended_status', current)
        return current

    def stop(self):
        current = self.store.get('worker_status') or {}
        if current.get('state') == 'processing' and not self.store.get('worker_halt'):
            self.store.set('worker_halt', {'reason': 'Service stopped while an image request was active',
                                         'job': current.get('job'), 'server_cancellation_confirmed': False})
        for name in ('worker', 'publisher', 'collector'):
            record = self._record(name)
            if record and record.get('deployment_release') == self.config['release']:
                try:
                    services.stop(self.store, name)
                except Exception as error:
                    self.last_error = clean_error(error)
        self.store.set('unattended_status', {'controller': self.controller, 'last_poll': self.clock(),
                                            'phase': 'stopped', 'armed': False, 'last_error': self.last_error})


def run(store, config):
    runner = Runner(store, config)
    def stop_requested(signum, frame):
        runner.stopped = True
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, stop_requested)
    with lock(store.root / 'unattended.lock'):
        try:
            while not runner.stopped:
                try:
                    runner.tick()
                    runner.last_error = None
                except Exception as error:
                    runner.last_error = clean_error(error)
                    store.set('unattended_status', {'controller': runner.controller, 'last_poll': runner.clock(),
                              'phase': 'waiting_or_blocked', 'armed': False, 'last_error': runner.last_error})
                    print('PILOT WAITING:', runner.last_error, flush=True)
                notify_watchdog()
                for _ in range(10):
                    if runner.stopped:
                        break
                    time.sleep(.5)
        finally:
            runner.stop()
    return 0


def notify_watchdog():
    """Signal event-loop liveness, independently of measurement readiness."""
    target = os.environ.get('NOTIFY_SOCKET')
    if not target:
        return
    address = '\0' + target[1:] if target.startswith('@') else target
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.settimeout(1)
        sock.sendto(b'WATCHDOG=1', address)
