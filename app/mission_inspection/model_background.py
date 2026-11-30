"""Keep the guarded model supervisor alive when the deployment SSH connection closes.

A detached process owns a private PTY for the lifetime of the existing model
supervisor. Sudo is authenticated inside that PTY, so its short-lived credential
cache and subsequent renewal refer to the same terminal. The password is passed
once through an anonymous pipe and a private sudo stdin pipe, never the PTY,
command line, environment, or a saved file. No privileged Python process runs.
"""
import argparse
import errno
import getpass
import json
import os
import platform
import pty
import re
import select
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

from .services import start_ticks
from .util import atomic_json, clean_error, lock, read_json, utcnow

MODULE = 'mission_inspection.model_background'
SECRET_LIMIT = 4096


def paths(data, background_id):
    if not re.fullmatch(r'[a-f0-9]{32}', background_id):
        raise ValueError('Invalid background launch identity')
    root = Path(data).resolve() / 'model'
    run = root / 'background' / background_id
    return root, run, run / 'controller.json'


def owned_keeper(record):
    """A saved PID alone never establishes ownership or readiness."""
    pid = record.get('pid')
    ticks = record.get('start_ticks')
    if (not isinstance(pid, int) or pid <= 1 or not isinstance(ticks, int) or ticks <= 0 or
            start_ticks(pid) != ticks):
        return False
    try:
        args = Path('/proc/%s/cmdline' % pid).read_bytes().split(b'\0')
        return (MODULE.encode() in args and b'--daemon' in args and
                str(record['background_id']).encode() in args)
    except (OSError, KeyError):
        return False


def readiness(data, record, now=None):
    root, _, controller_path = paths(data, record['background_id'])
    if not owned_keeper(record):
        return False
    now = time.time() if now is None else now
    if not isinstance(record.get('heartbeat'), (float, int)) or not 0 <= now - record['heartbeat'] <= 10:
        return False
    try:
        controller, model = read_json(controller_path), read_json(root / 'state.json')
    except (OSError, ValueError):
        return False
    return bool(controller.get('background_id') == record['background_id'] and
                controller.get('state') == 'ready' and controller.get('run_id') and
                controller.get('run_id') == model.get('run_id') and
                model.get('state') == 'ready' and model.get('gpu_layer_offload_verified') is True and
                record.get('state') == 'running')


def read_secret(fd):
    try:
        with os.fdopen(fd, 'rb') as source:
            data = source.read(SECRET_LIMIT + 1)
        if not data or len(data) > SECRET_LIMIT:
            raise ValueError('Invalid credential input')
        payload = json.loads(data.decode('utf-8'))
        password = payload.get('password') if isinstance(payload, dict) else None
        if not isinstance(password, str) or not password or '\n' in password or '\r' in password:
            raise ValueError('Invalid credential input')
        return password
    except (UnicodeError, json.JSONDecodeError):
        raise ValueError('Invalid credential input') from None


def authenticate(password, runner=subprocess.run):
    """Authenticate on this controlling PTY without writing a secret to it."""
    secret = (password + '\n').encode('utf-8')
    try:
        result = runner(['sudo', '-S', '-p', '', '-v'], input=secret,
                        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                        timeout=30, check=False)
        if result.returncode != 0:
            # Neither sudo's diagnostics nor a malformed response can reveal a
            # password supplied through stdin in the saved console log.
            raise RuntimeError('Core I/O sudo authentication failed. No model was started.')
        checked = runner(['sudo', '-n', '-v'], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                         timeout=10, check=False)
        if checked.returncode != 0:
            raise RuntimeError('Sudo renewal inside the private terminal failed. No model was started.')
    except subprocess.TimeoutExpired:
        raise RuntimeError('Core I/O sudo authentication timed out. No model was started.') from None
    finally:
        secret = b''
        password = None


def controller(data, background_id, password, startup_timeout, supervisor_factory=None,
               authenticator=authenticate):
    """Run inside the private PTY. Keep every Docker operation in the old guard."""
    from .model_service import Supervisor
    root, _, state_path = paths(data, background_id)
    factory = supervisor_factory or Supervisor
    supervisor = None
    state = {'background_id': background_id, 'state': 'authenticating', 'at': utcnow()}

    def save():
        state['at'] = utcnow()
        atomic_json(state_path, state)

    def interrupted(signum, frame):
        if supervisor is not None and supervisor.cleaning:
            return
        raise KeyboardInterrupt('Background model stop requested')

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, interrupted)
    try:
        save()
        authenticator(password)
        password = None
        state['state'] = 'starting'
        save()
        supervisor = factory(data)

        def ready(instance):
            state.update(state='ready', run_id=instance.record['run_id'])
            save()

        final = supervisor.start(startup_timeout, ready_callback=ready)
        state.update(state='stopped', run_id=final.get('run_id'),
                     stop_confirmed=final.get('stop_confirmed', False))
        save()
        return 0
    except BaseException as error:
        # Authorization errors are intentionally generic. The model supervisor
        # already sanitizes and records its operational failures and cleanup.
        state.update(state='failed', error=clean_error(error))
        save()
        print('BACKGROUND MODEL STOP:', state['error'], flush=True)
        return 1
    finally:
        password = None


def pump(child, master, log, record, record_path, controller_path, wait_interval=.5,
         pending_signal=None):
    """Drain the private terminal until its child exits, independent of SSH."""
    pending_signal = [] if pending_signal is None else pending_signal

    def stop_requested(signum, frame):
        pending_signal.append(signum)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, stop_requested)
    status = None
    terminal_open = True
    last_saved = 0.0
    try:
        while status is None:
            # controller.json is first written only after the controller has
            # installed its cleanup-aware signal handlers. Defer a cancellation
            # across the small fork/startup window instead of losing it.
            if pending_signal and controller_path.exists():
                pending_signal.clear()
                try:
                    os.kill(child, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            if terminal_open:
                available, _, _ = select.select([master], [], [], wait_interval)
                if available:
                    try:
                        chunk = os.read(master, 65536)
                    except OSError as error:
                        if error.errno != errno.EIO:
                            raise
                        chunk = b''
                    if chunk:
                        log.write(chunk)
                        log.flush()
                    else:
                        terminal_open = False
            else:
                time.sleep(wait_interval)
            waited, result = os.waitpid(child, os.WNOHANG)
            if waited == child:
                status = result
            now = time.time()
            if now - last_saved >= 1:
                record.update(state='running', heartbeat=now)
                atomic_json(record_path, record)
                last_saved = now
    finally:
        if status is None:
            # Do not kill the guard or leave the model unmanaged after a logging
            # error. Let the existing supervisor stop its owned container.
            try:
                os.kill(child, signal.SIGTERM)
            except ProcessLookupError:
                pass
            _, status = os.waitpid(child, 0)
        try:
            os.close(master)
        except OSError:
            pass
        exit_code = os.WEXITSTATUS(status) if os.WIFEXITED(status) else 128 + os.WTERMSIG(status)
        record.update(state='exited', heartbeat=time.time(), exited_at=utcnow(), exit_code=exit_code)
        if controller_path.exists():
            final = read_json(controller_path)
            record['controller_state'] = final.get('state')
            record['error'] = final.get('error')
        atomic_json(record_path, record)
    return exit_code


def daemon(data, background_id, credential_fd, startup_timeout):
    root, run, controller_path = paths(data, background_id)
    run.mkdir(parents=True, exist_ok=True, mode=0o700)
    secret = read_secret(credential_fd)
    with lock(root / 'background-supervisor.lock'):
        record_path = root / 'background.json'
        record = {'background_id': background_id, 'pid': os.getpid(),
                  'start_ticks': start_ticks(os.getpid()), 'state': 'starting',
                  'heartbeat': time.time(), 'log': str(run / 'console.log'),
                  'controller_file': str(controller_path), 'started_at': utcnow()}
        atomic_json(record_path, record)
        pending_signal = []
        def defer_stop(signum, frame):
            pending_signal.append(signum)
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, defer_stop)
        # Flush pre-fork buffers so terminal output is neither duplicated nor
        # accidentally delivered to the launcher's former SSH terminal.
        sys.stdout.flush()
        sys.stderr.flush()
        with (run / 'console.log').open('ab', buffering=0) as log:
            child, master = pty.fork()
            if child == 0:
                try:
                    # A cancellation received just before fork must not start
                    # a model. Controller next installs its own handler.
                    if pending_signal:
                        os._exit(130)
                    code = controller(data, background_id, secret, startup_timeout)
                except BaseException:
                    code = 1
                finally:
                    secret = None
                os._exit(code)
            secret = None
            record['controller_pid'] = child
            return pump(child, master, log, record, record_path, controller_path,
                        pending_signal=pending_signal)


def launch(data, startup_timeout=240, password_getter=getpass.getpass):
    root = Path(data).resolve() / 'model'
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    record_path = root / 'background.json'
    with lock(root / 'background-launch.lock'):
        if record_path.exists():
            prior = read_json(record_path)
            if owned_keeper(prior):
                if readiness(data, prior):
                    print('BACKGROUND MODEL READY | existing guarded model reused')
                    print('Log:', prior['log'])
                    return prior
                raise RuntimeError('A background model launch is already active. Inspect ' + prior.get('log', str(record_path)))
        password = password_getter('Core I/O sudo password (private pipe, not saved): ')
        if not password or '\n' in password or '\r' in password:
            raise ValueError('A single-line Core I/O sudo password is required')
        payload = json.dumps({'password': password}).encode('utf-8')
        password = None
        if len(payload) > SECRET_LIMIT:
            raise ValueError('Credential input exceeds supported size')
        background_id = uuid.uuid4().hex
        _, run, controller_path = paths(data, background_id)
        run.mkdir(parents=True, exist_ok=False, mode=0o700)
        read_fd, write_fd = os.pipe()
        proc = None
        env = os.environ.copy()
        for name in list(env):
            if name.startswith(('SPOT_', 'ORBIT_')) or name in ('BOSDYN_CLIENT_USERNAME', 'BOSDYN_CLIENT_PASSWORD', 'SUDO_ASKPASS'):
                env.pop(name, None)
        try:
            command = [sys.executable, '-u', '-m', MODULE, '--daemon',
                       '--data', str(Path(data).resolve()), '--background-id', background_id,
                       '--credential-fd', str(read_fd), '--startup-timeout', str(startup_timeout)]
            with (run / 'launcher.log').open('ab', buffering=0) as log:
                proc = subprocess.Popen(command, cwd=str(Path(__file__).resolve().parents[1]),
                                        stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                        start_new_session=True, pass_fds=(read_fd,), env=env)
            os.close(read_fd)
            read_fd = None
            os.write(write_fd, payload)
            os.close(write_fd)
            write_fd = None
            payload = b''
            print('Loading the background model with its RAM guard. Log:', run / 'console.log', flush=True)
            deadline = time.monotonic() + startup_timeout + 75
            last_notice = time.monotonic()
            while time.monotonic() < deadline:
                record = read_json(record_path) if record_path.exists() else {}
                current = record.get('background_id') == background_id
                if current and readiness(data, record):
                    print('BACKGROUND MODEL READY | GPU offload verified | RAM guard active', flush=True)
                    print('The model continues after SSH disconnect. Stop it with bash STOP_MODEL.sh.', flush=True)
                    return record
                if controller_path.exists():
                    state = read_json(controller_path)
                    if state.get('state') in ('failed', 'stopped'):
                        raise RuntimeError(state.get('error') or 'Model stopped during startup')
                if proc.poll() is not None:
                    raise RuntimeError('Background model launcher exited. See ' + str(run / 'launcher.log'))
                if time.monotonic() - last_notice >= 20:
                    print('Waiting for current model readiness. Log:', run / 'console.log', flush=True)
                    last_notice = time.monotonic()
                time.sleep(.5)
            raise RuntimeError('Background startup deadline exceeded. Inspect ' + str(run / 'console.log'))
        except BaseException:
            # The Popen handle still refers to our exact child, so no stale PID
            # lookup is involved. Its keeper forwards TERM to the guarded child.
            if proc is not None and proc.poll() is None:
                proc.terminate()
                print('Background startup interrupted. Guarded cleanup requested. Check STATUS.sh.', flush=True)
            raise
        finally:
            payload = b''
            for fd in (read_fd, write_fd):
                if fd is not None:
                    os.close(fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data', default=os.environ.get('MISSION_SPOOL', str(Path.home() / 'autowalk-ai-data')))
    parser.add_argument('--startup-timeout', type=int, default=240)
    parser.add_argument('--daemon', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--background-id', help=argparse.SUPPRESS)
    parser.add_argument('--credential-fd', type=int, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    os.umask(0o077)
    if platform.system() != 'Linux' or platform.machine().lower() not in ('aarch64', 'arm64'):
        parser.error('Run this on the ARM64 Core I/O')
    if os.geteuid() == 0:
        parser.error('Run as the normal spot user. Only Docker uses sudo.')
    if not 30 <= args.startup_timeout <= 600:
        parser.error('Startup timeout must be between 30 and 600 seconds')
    try:
        if args.daemon:
            if args.credential_fd is None:
                raise ValueError('Private credential pipe required')
            return daemon(args.data, args.background_id, args.credential_fd, args.startup_timeout)
        launch(args.data, args.startup_timeout)
        return 0
    except (Exception, KeyboardInterrupt) as error:
        print('BACKGROUND MODEL STOP:', clean_error(error), flush=True)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
