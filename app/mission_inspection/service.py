"""Unattended operation: the pipeline starts at boot and stays up without anyone logged in.

Two layers.

``boot``     Started by Docker's restart policy every time the Core I/O powers
             up. Holds the Docker rights: runs the model broker and keeps one
             unprivileged ``session`` alive, restarting it with a delay when it
             ends. Reads the Core I/O payload credential (or a saved robot
             account) and hands it to the session through a pipe; it is never
             written to a log, an argument list or the environment.
``session``  Runs as the ordinary ``spot`` user. Recovers what a power cut
             interrupted, starts collector, worker and publisher, watches
             them, and ends when one of them stops or the robot goes silent, so
             that the boot layer can begin a fresh session.

A robot that is switched off simply means: wait, then try again.
"""
import json
import os
import pwd
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from .util import atomic_json, clean_error, read_json, utcnow

PAYLOAD_CREDENTIAL = Path('/opt/payload_credentials/payload_guid_and_secret')
SERVICES = ('collector', 'publisher', 'worker')
STALE_POLL = 180            # seconds without a successful robot poll before a session is renewed
RETRY_LIMIT = 2             # attempts for a photo whose reading was cut off by a power loss
BACKOFF = (10, 20, 40, 80, 120)


def write_status(data_root, layer, state, **detail):
    detail.update(layer=layer, state=state, at=time.time(), at_utc=utcnow(), pid=os.getpid())
    try:
        atomic_json(Path(data_root) / ('service-%s-status.json' % layer), detail)
    except OSError:
        pass


def reachable(host, port=443, timeout=3.0):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# ---------------------------------------------------------------- credentials

def payload_credential(path=PAYLOAD_CREDENTIAL):
    """{'payload_guid', 'payload_secret'} from the Core I/O's own credential file, or None."""
    try:
        lines = [line.strip() for line in Path(path).read_text().splitlines() if line.strip()]
    except OSError:
        return None
    if len(lines) < 2 or not all(0 < len(v) <= 512 for v in lines[:2]):
        return None
    return {'payload_guid': lines[0], 'payload_secret': lines[1]}


def saved_account(path, robot=None):
    """A robot account saved by SAVE_ROBOT_ACCOUNT (0600 file on the encrypted /data volume), or None."""
    path = Path(path)
    try:
        info = path.lstat()
        if not path.is_file() or path.is_symlink() or info.st_mode & 0o077 or info.st_size > 4096:
            return None
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict) or not all(isinstance(value.get(k), str) and value[k] for k in ('username', 'password')):
        return None
    if robot and value.get('robot') not in (None, robot):
        return None
    return {'username': value['username'], 'password': value['password']}


def credential_sources(config_dir, robot, order=None):
    """Usable credentials in the order they are tried: [(name, credential)]."""
    found = []
    for name in order or ('payload', 'account'):
        cred = payload_credential() if name == 'payload' else saved_account(Path(config_dir) / 'robot_account.json', robot)
        if cred:
            found.append((name, cred))
    return found


# ---------------------------------------------------------------- session (unprivileged)

def auto_recover(store):
    """Make the queue safe to resume after a power cut or a stopped worker.

    A photo whose reading was interrupted is queued again, at most RETRY_LIMIT
    attempts in total; after that it stays blocked for a person to look at.
    A latched worker stop is cleared and recorded.
    """
    from .util import lock
    summary = {'interrupted': 0, 'requeued': [], 'left_blocked': [], 'halt_cleared': None}
    with lock(store.root / 'worker.lock'):
        summary['interrupted'] = store.recover_interrupted()
        for job in store.jobs(100000):
            if job['state'] != 'blocked' or job.get('result') is not None:
                continue
            error = job.get('error') or ''
            interrupted = ('Previous worker exited' in error or 'deadline' in error.lower()
                           or 'guard' in error.lower() or 'memory' in error.lower())
            if not interrupted:
                continue
            if int(job.get('attempts') or 0) < RETRY_LIMIT:
                store.retry(job['id'])
                summary['requeued'].append(job['id'])
            else:
                summary['left_blocked'].append(job['id'])
        halt = store.get('worker_halt')
        if halt:
            summary['halt_cleared'] = halt
            store.set('worker_halt', None)
    if summary['interrupted'] or summary['requeued'] or summary['halt_cleared']:
        store.event('automatic_recovery', dict(summary, at=utcnow()))
    return summary


def requeue_soft(store):
    """Photos set aside by a deadline or the memory guard get their second (last) attempt."""
    again = []
    for job in store.jobs(500):
        error = (job.get('error') or '').lower()
        if (job['state'] == 'blocked' and job.get('result') is None and int(job.get('attempts') or 0) < RETRY_LIMIT
                and ('deadline' in error or 'guard' in error or 'memory' in error)):
            store.retry(job['id'])
            again.append(job['id'])
    if again:
        store.event('automatic_retry', {'jobs': again, 'at': utcnow()})
    return again


def session(store, cfg, credential_fd, poll=5.0, clock=time.time, sleep=time.sleep):
    """One supervised run of collector, publisher and worker. Returns the reason it ended."""
    from . import operations, services
    stop = {'flag': False}

    def on_signal(signum, frame):
        stop['flag'] = True

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    with os.fdopen(credential_fd, 'r') as pipe:
        credentials = json.loads(pipe.readline(8192))
    root = store.root

    def stop_all():
        for name in ('live',) + tuple(reversed(SERVICES)):
            try:
                services.stop(store, name)
            except Exception as error:
                print('stop %s: %s' % (name, clean_error(error)), flush=True)

    reason = 'stopped'
    try:
        stop_all()   # nothing from an earlier session may still be running
        recovered = auto_recover(store)
        write_status(root, 'session', 'starting', recovered=recovered)
        operations.start(store, cfg, credentials=credentials)
        del credentials
        started = clock()
        last_retry = started
        write_status(root, 'session', 'running', since=started)
        while not stop['flag']:
            sleep(poll)
            if clock() - last_retry > 120:
                last_retry = clock()
                requeue_soft(store)
            state = services.status(store)
            down = [n for n in SERVICES if not (state.get(n) or {}).get('running_identity_verified')]
            if 'worker' in down and state.get('worker_halt'):
                reason = 'worker_stopped: %s' % clean_error(str((state['worker_halt'] or {}).get('reason')))[:160]
                break
            if down:
                reason = 'process_ended: ' + ', '.join(down)
                break
            collector = state.get('collector_status') or {}
            last = collector.get('last_poll') or collector.get('at')
            if isinstance(last, (int, float)) and clock() - last > STALE_POLL:
                reason = 'robot_silent_for_%ds' % int(clock() - last)
                break
            write_status(root, 'session', 'running', since=started, collector=collector.get('phase') or collector.get('state'),
                         worker=(state.get('worker_status') or {}).get('state'))
    except Exception as error:
        reason = 'start_failed: ' + clean_error(error)[:300]
    finally:
        stop_all()
        write_status(root, 'session', 'ended', reason=reason)
    print('SESSION ENDED: %s' % reason, flush=True)
    return reason


# ---------------------------------------------------------------- boot (holds Docker rights)

def demote(uid, gid, groups):
    def apply():
        os.setgroups(groups)
        os.setgid(gid)
        os.setuid(uid)
        os.umask(0o077)
    return apply


class Boot(object):
    def __init__(self, kit, data, config, user='spot', model=True, python=None, clock=time.time, sleep=time.sleep):
        self.kit, self.data, self.config = Path(kit), Path(data), Path(config)
        self.user = pwd.getpwnam(user)
        self.model, self.python = model, python or sys.executable
        self.clock, self.sleep = clock, sleep
        self.stopping = False
        self.child = None
        self.failures = 0

    def _own(self, path):
        if os.geteuid() == 0:
            os.chown(str(path), self.user.pw_uid, self.user.pw_gid)

    def status(self, state, **detail):
        write_status(self.data, 'boot', state, failures=self.failures, **detail)
        self._own(self.data / 'service-boot-status.json')

    def start_broker(self):
        from . import vlm
        directory = self.data / 'vlm'
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(str(directory), 0o755)
        self._own(directory)
        broker = vlm.Broker(directory, uid=self.user.pw_uid, gid=self.user.pw_gid,
                            groups=os.getgrouplist(self.user.pw_name, self.user.pw_gid))
        thread = threading.Thread(target=broker.serve, args=(lambda: self.stopping,), name='model-broker', daemon=True)
        thread.start()
        return thread

    def run_session(self, name, credential):
        read_fd, write_fd = os.pipe()
        os.write(write_fd, json.dumps(credential).encode() + b'\n')
        os.close(write_fd)
        env = {'HOME': self.user.pw_dir, 'USER': self.user.pw_name, 'LOGNAME': self.user.pw_name,
               'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin', 'LANG': 'C.UTF-8',
               'PYTHONUNBUFFERED': '1', 'PYTHONNOUSERSITE': '1', 'PYTHONDONTWRITEBYTECODE': '1',
               'MISSION_SPOOL': str(self.data), 'PYTHONPATH': str(self.kit / '.sdk')}
        extra = {}
        if os.geteuid() == 0:
            groups = [g for g in os.getgrouplist(self.user.pw_name, self.user.pw_gid)]
            extra['preexec_fn'] = demote(self.user.pw_uid, self.user.pw_gid, groups)
        log = self.data / 'logs'
        log.mkdir(exist_ok=True)
        self._own(log)
        out = open(str(log / 'service-session.log'), 'ab')
        self._own(log / 'service-session.log')
        try:
            self.child = subprocess.Popen(
                [self.python, '-m', 'mission_inspection', '--data', str(self.data), 'service-session',
                 '--config', str(self.config), '--credential-fd', str(read_fd)],
                cwd=str(self.kit), env=env, pass_fds=(read_fd,), stdout=out, stderr=subprocess.STDOUT, **extra)
        finally:
            os.close(read_fd)
            out.close()
        self.status('session_running', credential=name, session_pid=self.child.pid)
        refreshed = self.clock()
        while self.child.poll() is None:
            if self.clock() - refreshed >= 30:      # keep STATUS from calling a healthy service stopped
                refreshed = self.clock()
                self.status('session_running', credential=name, session_pid=self.child.pid)
            if self.stopping:
                self.child.terminate()
                try:
                    self.child.wait(timeout=45)
                except subprocess.TimeoutExpired:
                    self.child.kill()
                break
            self.sleep(1.0)
        code = self.child.returncode
        self.child = None
        return code

    def loop(self):
        signal.signal(signal.SIGTERM, lambda *_: setattr(self, 'stopping', True))
        signal.signal(signal.SIGINT, lambda *_: setattr(self, 'stopping', True))
        cfg = read_json(self.config)
        robot = cfg['robot']
        broker = self.start_broker() if self.model and os.geteuid() == 0 else None
        order = None
        while not self.stopping:
            sources = credential_sources(self.config.parent, robot, order)
            if not sources:
                self.status('no_credential', detail='No payload credential and no saved robot account; run SAVE_ROBOT_ACCOUNT')
                self._wait(60)
                continue
            if not reachable(robot):
                self.status('waiting_for_robot', robot=robot)
                self._wait(10)
                continue
            name, credential = sources[0]
            began = self.clock()
            code = self.run_session(name, credential)
            lasted = self.clock() - began
            if self.stopping:
                break
            reason = self._last_reason()
            if lasted < 90:
                self.failures += 1
                # a credential the robot refuses must not be hammered: move on to the next source
                if len(sources) > 1 and ('authentication' in reason.lower() or 'credential' in reason.lower()
                                         or 'rejected' in reason.lower()):
                    order = [n for n, _ in sources[1:]] + [name]
            else:
                self.failures = 0
            delay = BACKOFF[min(self.failures, len(BACKOFF) - 1)]
            self.status('restarting', last_reason=reason, exit_code=code, lasted_seconds=round(lasted), retry_in=delay)
            self._wait(delay)
        self.status('stopped')
        if broker is not None:
            broker.join(timeout=60)

    def _last_reason(self):
        try:
            return str(read_json(self.data / 'service-session-status.json').get('reason') or '')
        except (OSError, ValueError):
            return ''

    def _wait(self, seconds):
        end = self.clock() + seconds
        while not self.stopping and self.clock() < end:
            self.sleep(1.0)


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description='Boot layer of the unattended inspection service')
    ap.add_argument('--kit', required=True)
    ap.add_argument('--data', required=True)
    ap.add_argument('--config', required=True)
    ap.add_argument('--user', default='spot')
    ap.add_argument('--python', default=None)
    ap.add_argument('--no-model', action='store_true')
    args = ap.parse_args(argv)
    Boot(args.kit, args.data, args.config, args.user, not args.no_model, args.python).loop()


if __name__ == '__main__':
    main()
