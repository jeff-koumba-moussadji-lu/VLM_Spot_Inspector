import contextlib
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('pilot_installer', Path(__file__).parents[1] / 'INSTALL_ON_COREIO.py')
installer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(installer)


def fixture(root, real_services=False):
    package, target, spool, legacy = [root / name for name in ('package', 'target', 'spool', 'legacy')]
    for path in (package, target, spool, legacy):
        path.mkdir()
    (target / 'config').mkdir()
    (target / 'config/local.json').write_text(json.dumps({'source': 'daq', 'legacy_root': str(legacy)}))
    (target / '.sdk').mkdir()
    (target / '.sdk/preserved').write_bytes(b'installed sdk')
    (spool / 'captures.db').write_bytes(b'queued captures fixture')
    util = b'def marker():\n    return "verified old utility"\n'
    services = (b'_stopped = set()\n'
                b'def owned_running(record):\n    return bool(record.get("active")) and record.get("name") not in _stopped\n'
                b'def stop(store, name):\n    _stopped.add(name)\n'
                b'    (store.root / "collector-was-stopped").write_text(name)\n')
    if real_services:
        application = Path(__file__).parents[1] / 'mission_inspection'
        util = (application / 'util.py').read_bytes()
        services = (application / 'services.py').read_bytes()
    files = {'mission_inspection/util.py': (util, util, 0o644),
             'mission_inspection/services.py': (services, services, 0o644),
             'mission_inspection/worker.py': (b'VALUE = 1\n', b'VALUE = 2\n', 0o644),
             'PILOT_START.sh': (None, b'#!/bin/sh\necho pilot\n', 0o755)}
    manifest = {'schema': 'project-gauge-ai/pilot-install/1', 'files': {}}
    for name, (old, new, mode) in files.items():
        source = package / name
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(new)
        source.chmod(mode)
        if old is not None:
            dest = target / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(old)
            dest.chmod(mode)
        manifest['files'][name] = {'before': [installer.digest(old) if old is not None else None],
                                   'after': installer.digest(new), 'mode': mode}
    (package / 'PILOT_MANIFEST.json').write_text(json.dumps(manifest))
    return package, target, spool, manifest


class PilotInstallTests(unittest.TestCase):
    def test_known_upgrade_preserves_configuration_sdk_and_queue(self):
        with tempfile.TemporaryDirectory() as td:
            package, target, spool, manifest = fixture(Path(td))
            config = (target / 'config/local.json').read_bytes()
            result = installer.install(target, spool, package)
            self.assertTrue(result['changed'])
            self.assertEqual((target / 'mission_inspection/worker.py').read_bytes(), b'VALUE = 2\n')
            self.assertEqual((target / 'config/local.json').read_bytes(), config)
            self.assertEqual((target / '.sdk/preserved').read_bytes(), b'installed sdk')
            self.assertEqual((spool / 'captures.db').read_bytes(), b'queued captures fixture')
            backup = Path(result['backup'])
            self.assertEqual((backup / 'mission_inspection/worker.py').read_bytes(), b'VALUE = 1\n')
            self.assertEqual(json.loads((backup / 'PILOT_MANIFEST.json').read_text()), manifest)
            self.assertEqual(json.loads((backup / 'transaction.json').read_text())['state'], 'complete')

    def test_idempotent_upgrade_does_not_touch_running_services(self):
        with tempfile.TemporaryDirectory() as td:
            package, target, spool, _ = fixture(Path(td))
            installer.install(target, spool, package)
            (spool / 'service-worker.json').write_text(json.dumps({'active': True, 'name': 'worker'}))
            with patch.object(installer, 'upgrade_locks', side_effect=AssertionError('must not acquire')):
                result = installer.install(target, spool, package)
            self.assertFalse(result['changed'])

    def test_check_installed_is_read_only_for_pending_upgrade(self):
        with tempfile.TemporaryDirectory() as td:
            package, target, spool, _ = fixture(Path(td))
            before = sorted(str(path) for path in Path(td).rglob('*'))
            result = installer.install(target, spool, package, check_only=True)
            self.assertFalse(result['installed'])
            self.assertEqual(before, sorted(str(path) for path in Path(td).rglob('*')))

    def test_unknown_local_changes_refused_before_stopping_collector(self):
        with tempfile.TemporaryDirectory() as td:
            package, target, spool, _ = fixture(Path(td))
            (target / 'mission_inspection/worker.py').write_text('LOCAL_EDIT = True\n')
            (spool / 'service-collector.json').write_text(json.dumps({'active': True, 'name': 'collector'}))
            with self.assertRaisesRegex(ValueError, 'Unknown local changes'):
                installer.install(target, spool, package)
            self.assertFalse((spool / 'collector-was-stopped').exists())
            self.assertFalse(list(target.glob('pre-pilot-*')))

    def test_source_checksum_failure_has_no_mutations(self):
        with tempfile.TemporaryDirectory() as td:
            package, target, spool, _ = fixture(Path(td))
            (package / 'mission_inspection/worker.py').write_text('TAMPERED = True\n')
            with self.assertRaisesRegex(ValueError, 'checksum'):
                installer.install(target, spool, package)
            self.assertFalse(list(target.glob('pre-pilot-*')))
            self.assertEqual((target / 'mission_inspection/worker.py').read_bytes(), b'VALUE = 1\n')

    def test_destination_symlink_refused(self):
        with tempfile.TemporaryDirectory() as td:
            package, target, spool, _ = fixture(Path(td))
            path = target / 'mission_inspection/worker.py'
            path.unlink()
            path.symlink_to(package / 'mission_inspection/worker.py')
            with self.assertRaisesRegex(ValueError, 'Symbolic link'):
                installer.install(target, spool, package)
            self.assertTrue(path.is_symlink())

    def test_protected_manifest_path_refused(self):
        with tempfile.TemporaryDirectory() as td:
            package, target, spool, manifest = fixture(Path(td))
            manifest['files']['config/local.json'] = manifest['files']['mission_inspection/worker.py']
            (package / 'PILOT_MANIFEST.json').write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, 'Protected'):
                installer.install(target, spool, package)

    def test_missing_config_is_not_treated_as_fresh_install(self):
        with tempfile.TemporaryDirectory() as td:
            package, target, spool, _ = fixture(Path(td))
            (target / 'config/local.json').unlink()
            with self.assertRaisesRegex(ValueError, 'Required file'):
                installer.install(target, spool, package)

    def test_active_worker_publisher_and_monitor_refused(self):
        for name in ('worker', 'publisher', 'orbit-monitor'):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as td:
                package, target, spool, _ = fixture(Path(td))
                (spool / ('service-' + name + '.json')).write_text(json.dumps({'active': True, 'name': name}))
                with self.assertRaisesRegex(RuntimeError, 'active; no source files changed'):
                    installer.install(target, spool, package)
                self.assertFalse(list(target.glob('pre-pilot-*')))

    def test_active_model_lifecycle_lock_refused(self):
        with tempfile.TemporaryDirectory() as td:
            package, target, spool, _ = fixture(Path(td))
            lock = spool / 'model/supervisor.lock'
            lock.parent.mkdir()
            with lock.open('a+') as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaisesRegex(RuntimeError, 'STOP_MODEL.sh'):
                    installer.install(target, spool, package)
            self.assertFalse(list(target.glob('pre-pilot-*')))

    def test_real_managed_collector_stops_while_lifecycle_lock_is_held(self):
        with tempfile.TemporaryDirectory() as td:
            package, target, spool, _ = fixture(Path(td), real_services=True)
            service_id = uuid.uuid4().hex
            child = subprocess.Popen([sys.executable, '-c',
                                      'import os,time,json; '
                                      'print(json.dumps({"proc":os.readlink("/proc/self")}), flush=True); time.sleep(60)',
                                      'mission_inspection', service_id], stdout=subprocess.PIPE, text=True)
            try:
                proc_id = json.loads(child.stdout.readline())['proc']
                self.assertTrue(proc_id.isdigit())
                old_services = installer.existing_services

                @contextlib.contextmanager
                def namespace_services(prepared):
                    with old_services(prepared) as services:
                        # Some executor hosts mount host /proc inside a nested
                        # PID namespace. Map only this real child's proc address;
                        # retain actual stat/cmdline reads and ownership checks.
                        original_path = services.Path

                        def child_path(value):
                            text = str(value)
                            prefix = '/proc/%d/' % child.pid
                            if text.startswith(prefix):
                                text = '/proc/' + proc_id + '/' + text[len(prefix):]
                            return original_path(text)

                        services.Path = child_path
                        yield services

                prepared = installer.prepare(package, target)
                with namespace_services(prepared) as services:
                    ticks = services.start_ticks(child.pid)
                    self.assertIsInstance(ticks, int)
                    record = {'pid': child.pid, 'start_ticks': ticks,
                              'service_id': service_id, 'name': 'collector'}
                    self.assertTrue(services.owned_running(record))
                (spool / 'service-collector.json').write_text(json.dumps(record))
                original_kill, observed = os.kill, []

                def inspect_locked_signal(pid, signum):
                    self.assertEqual((pid, signum), (child.pid, signal.SIGTERM))
                    with (spool / 'service-collector.lock').open('a+') as handle:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    observed.append(pid)
                    original_kill(pid, signum)

                with patch.object(installer.os, 'kill', side_effect=inspect_locked_signal), \
                        patch.object(installer, 'existing_services', side_effect=namespace_services):
                    result = installer.install(target, spool, package)
                self.assertTrue(result['collector_stopped'])
                self.assertEqual(observed, [child.pid])
                self.assertEqual(child.wait(timeout=5), -signal.SIGTERM)
            finally:
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=5)
                child.stdout.close()

    def test_rollback_before_and_after_rename_restores_originals(self):
        for after_rename in (False, True):
            with self.subTest(after_rename=after_rename), tempfile.TemporaryDirectory() as td:
                package, target, spool, _ = fixture(Path(td))
                original = installer.write_atomic
                failed = [False]

                def fail_once(path, data, mode):
                    if path == target / 'mission_inspection/worker.py' and data == b'VALUE = 2\n' and not failed[0]:
                        failed[0] = True
                        if after_rename:
                            original(path, data, mode)
                        raise OSError('injected write failure')
                    original(path, data, mode)

                with patch.object(installer, 'write_atomic', side_effect=fail_once), \
                        self.assertRaisesRegex(OSError, 'injected'):
                    installer.install(target, spool, package)
                self.assertEqual((target / 'mission_inspection/worker.py').read_bytes(), b'VALUE = 1\n')
                self.assertFalse((target / 'PILOT_START.sh').exists())
                backup = next(target.glob('pre-pilot-*'))
                transaction = json.loads((backup / 'transaction.json').read_text())
                self.assertEqual(transaction['state'], 'rolled_back')
                self.assertIn('mission_inspection/worker.py', transaction['applied'])


if __name__ == '__main__':
    unittest.main()
