"""Manage only this package's unprivileged processes; no systemd/Docker/robot changes.

Credentials are handed to the collector once through an inherited anonymous pipe,
never command-line values, environment variables, or a saved credential file.
"""
import getpass
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from .util import atomic_json, lock, read_json


def start_ticks(pid):
    try:
        stat = Path('/proc/%d/stat' % pid).read_text()
        fields = stat[stat.rfind(')') + 2:].split()
        if fields[0] == 'Z':
            return None
        return int(fields[19])
    except (OSError, ValueError, IndexError):
        return None


def owned_running(record):
    pid = int(record.get('pid', -1))
    if pid <= 1 or start_ticks(pid) != record.get('start_ticks'):
        return False
    try:
        args = Path('/proc/%d/cmdline' % pid).read_bytes().split(b'\0')
        return record['service_id'].encode() in args and b'mission_inspection' in args
    except (OSError, KeyError):
        return False


def service_record(store, name):
    if name not in ('collector', 'worker', 'publisher', 'orbit-monitor', 'live'):
        raise ValueError('Only this package collector, worker, publisher, Orbit monitor and live service are managed')
    return store.root / ('service-' + name + '.json')


def launch(store, name, command, credentials=None, journal=False):
    path = service_record(store, name)
    with lock(store.root / ('service-' + name + '.lock')):
        if path.exists() and owned_running(read_json(path)):
            raise RuntimeError(name + ' is already running; no duplicate was started')
        service_id = uuid.uuid4().hex
        cmd = [sys.executable, '-m', 'mission_inspection', '--data', str(store.root)] + list(command)
        cmd += ['--service-id', service_id]
        read_fd = write_fd = None
        proc = None
        logdir = store.root / 'logs'; logdir.mkdir(exist_ok=True)
        log = logdir / (name + '-' + service_id[:12] + '.log')
        log_label = 'journal:project-gauge-pipeline.service' if journal else str(log)
        try:
            pass_fds = ()
            if credentials is not None:
                payload = json.dumps(credentials).encode() + b'\n'
                if len(payload) > 4096:
                    raise ValueError('Credential input too large')
                read_fd, write_fd = os.pipe()
                cmd += ['--credential-fd', str(read_fd)]
                pass_fds = (read_fd,)
            with (contextlib.nullcontext(None) if journal else log.open('ab', buffering=0)) as stream:
                proc = subprocess.Popen(cmd, cwd=str(Path(__file__).parents[1]),
                    stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
                    start_new_session=True, pass_fds=pass_fds)
            if read_fd is not None:
                os.close(read_fd); read_fd = None
                os.write(write_fd, payload)
                os.close(write_fd); write_fd = None
                payload = b''
            ticks = start_ticks(proc.pid)
            if ticks is None:
                raise RuntimeError('Child process identity unavailable in /proc; process stopped. See ' + log_label)
            record = {'pid': proc.pid, 'start_ticks': ticks, 'service_id': service_id,
                      'name': name, 'log': log_label, 'started_at': time.time(), 'command': list(command)}
            atomic_json(path, record)
            print('%s process launched: PID %s' % (name, proc.pid))
            print('Log:', log_label)
            print('Launch is NOT proof of connection/inference readiness. Check service status and log.')
            return record
        except BaseException:
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill(); proc.wait(timeout=5)
            raise
        finally:
            for fd in (read_fd, write_fd):
                if fd is not None:
                    os.close(fd)


def stop(store, name):
    path = service_record(store, name)
    with lock(store.root / ('service-' + name + '.lock')):
        if not path.exists():
            print('No managed', name, 'record. No process was signalled.'); return
        record = read_json(path)
        if not owned_running(record):
            print('Recorded process is no longer running with matching identity. No signal sent.'); return
        os.kill(record['pid'], signal.SIGTERM)
        for _ in range(40):
            if not owned_running(record):
                print(name, 'process stopped. No model or robot service was stopped.'); return
            time.sleep(.25)
        raise RuntimeError('Managed process did not exit promptly. No broad kill or service reset was attempted.')


def status(store):
    out = {}
    for name in ('collector', 'worker', 'publisher', 'orbit-monitor', 'live'):
        path = service_record(store, name)
        if path.exists():
            row = read_json(path); row['running_identity_verified'] = owned_running(row); out[name] = row
    out['collector_status'] = store.get('collector_status')
    out['worker_status'] = store.get('worker_status')
    out['worker_halt'] = store.get('worker_halt')
    out['publisher_status'] = store.get('publisher_status')
    out['orbit-monitor_status'] = store.get('orbit-monitor_status')
    out['live_status'] = store.get('live_status')
    model_record = store.root / 'model/state.json'
    if model_record.exists():
        out['model_supervisor_saved_state'] = read_json(model_record)
    background = store.root / 'model/background.json'
    if background.exists():
        out['model_background_saved_state'] = read_json(background)
    return out


def start_capture(store, args):
    try:
        import bosdyn.client
    except ImportError as error:
        raise RuntimeError('Spot SDK missing. Run INSTALL_BUNDLED_SDK.sh, then CHECK_SDK.sh with the same interpreter.') from error
    username = args.username or os.environ.get('SPOT_USERNAME') or input('Spot ROBOT account username: ')
    password = getpass.getpass('Spot ROBOT account password (anonymous pipe only): ')
    command = ['collect', '--robot', args.robot, '--epoch', args.epoch, '--interval', str(args.interval)]
    if args.start_now:
        command.append('--start-now')
    if args.after_id is not None:
        command += ['--after-id', str(args.after_id)]
    if args.group:
        command += ['--group', args.group]
    try:
        return launch(store, 'collector', command, {'username': username, 'password': password})
    finally:
        password = None


def launch_or_reuse(store, name, command, credentials=None, journal=False):
    path = service_record(store, name)
    if path.exists():
        record = read_json(path)
        if owned_running(record):
            if record.get('command') != list(command):
                raise RuntimeError(name + ' runs with different configuration. STOP.sh before changing it.')
            print(name + ' is already running with the requested configuration.')
            return record
    if journal:
        return launch(store, name, command, credentials, journal=True)
    return launch(store, name, command, credentials)


def readiness(store, name, record, freshness=45):
    """Only this managed PID's successful check can make its service ready."""
    raw = store.get(name + '_status') or {}
    state = raw if raw.get('service_id') == record.get('service_id') else {}
    running = owned_running(record)
    last = state.get('last_poll')
    age = time.time() - last if isinstance(last, (int, float)) else None
    fresh = age is not None and 0 <= age <= freshness
    checked = state.get('first_poll') is not None and state.get('connected') is True
    return {'running': running, 'ready': bool(running and checked and fresh), 'state': state}


def await_readiness(store, name, record, timeout=60):
    deadline = time.monotonic() + timeout
    while True:
        check = readiness(store, name, record)
        state = check['state']
        if state.get('failed') or not check['running']:
            reason = state.get('error') or 'process exited before recording a successful check'
            raise RuntimeError('%s failed during %s: %s. Log: %s' % (
                name, state.get('phase', 'startup'), reason, record['log']))
        if check['ready']:
            return state
        if time.monotonic() >= deadline:
            raise RuntimeError('%s still awaiting %s; check STATUS.sh and %s' % (
                name, state.get('phase', 'first poll'), record['log']))
        time.sleep(0.25)


def await_worker_readiness(store, record, timeout=60):
    """Confirm this worker passed its local checks, without claiming a reading succeeded."""
    deadline = time.monotonic() + timeout
    while True:
        raw = store.get('worker_status') or {}
        state = raw if raw.get('service_id') == record.get('service_id') else {}
        if not owned_running(record) or state.get('failed') or state.get('state') == 'halted' or store.get('worker_halt'):
            raise RuntimeError('Worker did not become ready: %s. Log: %s' % (
                state.get('reason') or 'process exited or persistent halt present', record['log']))
        stamp = state.get('last_poll')
        if (state.get('state') in ('ready', 'processing', 'idle') and isinstance(stamp, (int, float))
                and 0 <= time.time() - stamp <= 300):
            return state
        if time.monotonic() >= deadline:
            raise RuntimeError('Worker is %s: %s. Log: %s' % (
                state.get('state', 'starting'), state.get('reason', 'waiting for checks'), record['log']))
        time.sleep(0.25)
