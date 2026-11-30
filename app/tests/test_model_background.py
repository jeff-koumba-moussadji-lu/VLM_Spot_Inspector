"""Detached terminal and credential regression tests. No sudo or Docker is run."""
import io
import json
import os
import signal
import pty
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mission_inspection.model_background import authenticate, read_secret, readiness, controller, pump
from mission_inspection.util import atomic_json


class ModelBackgroundTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ident = 'e' * 32

    def test_password_uses_sudo_stdin_and_never_command_or_terminal(self):
        calls = []
        secret = 'unit-test-private-password'
        def runner(command, **kwargs):
            calls.append((command, kwargs))
            self.assertNotIn(secret, repr(command))
            self.assertEqual(kwargs['stdout'], subprocess.DEVNULL)
            return SimpleNamespace(returncode=0)
        authenticate(secret, runner=runner)
        self.assertEqual(calls[0][0], ['sudo', '-S', '-p', '', '-v'])
        self.assertEqual(calls[0][1]['input'], (secret + '\n').encode())
        self.assertNotIn('input', calls[1][1])
        self.assertEqual(calls[1][0], ['sudo', '-n', '-v'])

    def test_rejected_auth_does_not_echo_sudo_diagnostics_or_run_model(self):
        secret = 'never-log-this'
        def bad(command, **kwargs):
            return SimpleNamespace(returncode=1, stderr=secret.encode())
        with self.assertRaises(RuntimeError) as caught:
            authenticate(secret, runner=bad)
        self.assertNotIn(secret, str(caught.exception))
        called = []
        def auth(_):
            authenticate(secret, runner=bad)
        before = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        try:
            with patch('sys.stdout', new_callable=io.StringIO) as output:
                code = controller(self.root, self.ident, secret, 30,
                                  supervisor_factory=lambda _: called.append(True), authenticator=auth)
                self.assertNotIn(secret, output.getvalue())
        finally:
            for sig, handler in before.items():
                signal.signal(sig, handler)
        self.assertEqual(code, 1)
        self.assertEqual(called, [])
        record = self.root / 'model/background' / self.ident / 'controller.json'
        self.assertNotIn(secret, record.read_text())

    def test_credential_pipe_is_consumed_closed_and_bounded(self):
        r, w = os.pipe()
        os.write(w, b'{"password":"fake-test"}')
        os.close(w)
        self.assertEqual(read_secret(r), 'fake-test')
        with self.assertRaises(OSError):
            os.fstat(r)
        r, w = os.pipe()
        os.write(w, b'x' * 4097)
        os.close(w)
        with self.assertRaises(ValueError):
            read_secret(r)

    def test_current_keeper_cannot_reuse_old_ready_model_record(self):
        root = self.root / 'model'
        atomic_json(root / 'background' / self.ident / 'controller.json',
                    {'background_id': self.ident, 'state': 'ready', 'run_id': 'new-run'})
        atomic_json(root / 'state.json',
                    {'state': 'ready', 'run_id': 'old-run', 'gpu_layer_offload_verified': True})
        rec = {'background_id': self.ident, 'state': 'running', 'heartbeat': 100}
        with patch('mission_inspection.model_background.owned_keeper', return_value=True):
            self.assertFalse(readiness(self.root, rec, now=100))
            atomic_json(root / 'state.json',
                        {'state': 'ready', 'run_id': 'new-run', 'gpu_layer_offload_verified': True})
            self.assertTrue(readiness(self.root, rec, now=100))
            self.assertFalse(readiness(self.root, rec, now=111))

    @unittest.skipUnless(hasattr(os, 'forkpty'), 'Linux PTY required')
    def test_cancel_during_authentication_reaps_controller_before_any_model_start(self):
        state = self.root / 'model/background' / self.ident / 'controller.json'
        rec = self.root / 'model/background.json'
        log_path = self.root / 'console.log'
        before = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        child, master = pty.fork()
        if child == 0:
            def authentication(_):
                time.sleep(10)
            def should_not_start(_):
                (self.root / 'incorrect-model-start').touch()
                raise AssertionError('Model started after cancellation')
            code = controller(self.root, self.ident, 'fake', 30,
                              supervisor_factory=should_not_start, authenticator=authentication)
            os._exit(code)
        try:
            with log_path.open('ab', buffering=0) as log:
                code = pump(child, master, log, {'background_id': self.ident}, rec, state,
                            wait_interval=.02, pending_signal=[signal.SIGTERM])
            self.assertEqual(code, 1)
            self.assertFalse((self.root / 'incorrect-model-start').exists())
            self.assertEqual(json.loads(rec.read_text())['state'], 'exited')
            with self.assertRaises(ChildProcessError):
                os.waitpid(child, os.WNOHANG)
        finally:
            for sig, handler in before.items():
                signal.signal(sig, handler)

    @unittest.skipUnless(hasattr(os, 'forkpty'), 'Linux PTY required')
    def test_private_terminal_survives_launcher_exit_and_sanitizes_logs(self):
        # A short-lived fake SSH launcher creates a detached keeper. Its PTY
        # controller authenticates through a mock runner then remains alive
        # until a local stop file appears. The actual daemon/pump are exercised.
        secret = 'fake-secret-no-output-83'
        package = str(Path(__file__).resolve().parents[1])
        driver = r'''
import json, os, subprocess, sys
from pathlib import Path
root, ident, package = sys.argv[1:]
code = r"""
import os, sys, time
from pathlib import Path
from types import SimpleNamespace
from mission_inspection import model_background as m
from mission_inspection.util import atomic_json
root, ident, fd = sys.argv[1:]
def fake_controller(data, background_id, password, timeout):
    _, run, state = m.paths(data, background_id)
    assert os.isatty(0) and os.isatty(1)
    assert os.getsid(0) == os.getpid()
    def sudo(command, **kwargs):
        assert os.isatty(os.open('/dev/tty', os.O_RDONLY))
        if '-S' in command:
            assert kwargs['input'] == (password + '\\n').encode()
        return SimpleNamespace(returncode=0)
    # Use the real authentication routine, with no privilege command.
    m.authenticate(password, runner=sudo)
    atomic_json(state, {'state':'ready', 'background_id':background_id, 'run_id':'fixture'})
    print('MODEL READY fixture transport only', flush=True)
    deadline = time.monotonic() + 10
    while not (Path(data)/'stop-fixture').exists() and time.monotonic() < deadline:
        (Path(data)/'alive').write_text(str(time.monotonic()))
        time.sleep(.05)
    print('Fixture controller stopped', flush=True)
    return 0
m.controller = fake_controller
os.umask(0o077)
sys.exit(m.daemon(root, ident, int(fd), 30))
"""
r,w = os.pipe()
log = (Path(root)/'driver.log').open('wb')
p = subprocess.Popen([sys.executable,'-u','-c',code,root,ident,str(r)],
    stdin=subprocess.DEVNULL,stdout=log,stderr=log,start_new_session=True,
    pass_fds=(r,),cwd=package)
os.close(r)
os.write(w,json.dumps({'password':'fake-secret-no-output-83'}).encode())
os.close(w)
print(p.pid,flush=True)
'''
        # Correct the embedded literal to one newline in the nested script.
        driver = driver.replace("password + '\\\\n'", "password + '\\n'")
        result = subprocess.run([sys.executable, '-c', driver, str(self.root), self.ident, package],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.strip().isdigit())
        alive = self.root / 'alive'
        deadline = time.monotonic() + 5
        while not alive.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        try:
            diagnostic = (self.root / 'driver.log').read_text()
            self.assertTrue(alive.exists(), diagnostic)
            old = alive.read_text()
            time.sleep(.2)
            self.assertNotEqual(alive.read_text(), old, diagnostic)
        finally:
            (self.root / 'stop-fixture').touch()
        rec = self.root / 'model/background.json'
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if rec.exists() and json.loads(rec.read_text()).get('state') == 'exited':
                break
            time.sleep(.05)
        self.assertEqual(json.loads(rec.read_text())['exit_code'], 0)
        log = (self.root / 'model/background' / self.ident / 'console.log').read_text()
        self.assertIn('MODEL READY fixture', log)
        for file in self.root.rglob('*'):
            if file.is_file():
                self.assertNotIn(secret, file.read_text(errors='replace'), str(file))


if __name__ == '__main__':
    unittest.main()
