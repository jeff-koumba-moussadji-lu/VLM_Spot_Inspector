"""Foreground service ownership, restart requests and privilege boundaries."""
import copy
import json
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import patch

from mission_inspection import model_service as m
from mission_inspection.util import atomic_json, read_json
from test_model_service import FakeDocker, CID

BOOT = 'a1234567-1234-1234-1234-123456789012'
SERVICE = 'b' * 32
RUN = 'c' * 32
IMAGE = 'sha256:' + 'd' * 64


def owner():
    return {'pid': 4321, 'start_ticks': 55, 'boot_id': BOOT, 'service_id': SERVICE}


def observed():
    return dict(owner(), uid=0, effective_uid=0,
                arguments=[b'python3', b'-m', b'mission_inspection.model_service', b'start', b'--unattended'])


def ready():
    return {'controller_kind': m.FOREGROUND_KIND, 'controller': owner(), 'state': 'ready',
            'run_id': RUN, 'last_check_at_epoch': 100., 'runtime_profile_verified': True,
            'gpu_layer_offload_verified': True, 'attention_evidence': {'verified': True}}


class ForegroundTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_direct_docker_has_no_sudo_or_caller_environment(self):
        with patch.object(m.os, 'geteuid', return_value=0), \
                patch.object(m.subprocess, 'run', return_value=N(returncode=0, stdout='ok')) as run:
            docker = m.DirectDocker()
            docker.renew()
            docker.call('inspect', 'exact-id')
        args, kwargs = run.call_args
        self.assertEqual(args[0], ['/usr/bin/docker', '--host', 'unix:///var/run/docker.sock', 'inspect', 'exact-id'])
        self.assertEqual(kwargs['env'], {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'HOME': '/root'})
        self.assertNotIn('shell', kwargs)

    def test_direct_docker_refuses_unprivileged_caller(self):
        with patch.object(m.os, 'geteuid', return_value=1000):
            with self.assertRaises(RuntimeError):
                m.DirectDocker()

    def test_foreground_pid_reuse_uid_and_boot_are_not_readiness(self):
        for changed in ({'start_ticks': 56}, {'uid': 1000}, {'effective_uid': 1000},
                        {'boot_id': BOOT.replace('a', 'f')}, {'arguments': [b'other']}):
            data = observed(); data.update(changed)
            with self.subTest(changed=changed), patch.object(m, '_proc_identity', return_value=data):
                self.assertFalse(m.foreground_owned(ready()))
        with patch.object(m, '_proc_identity', return_value=observed()):
            self.assertTrue(m.foreground_owned(ready()))

    def test_isolated_installed_entrypoint_argv_matches_real_unit_contract(self):
        args = [b'/usr/bin/python3', b'-I', os.fsencode(m.SERVICE_ENTRY), b'model', b'']
        regular = N(st_mode=stat.S_IFREG | 0o644, st_uid=0)
        directory = N(st_mode=stat.S_IFDIR | 0o755, st_uid=0)
        def info(path):
            return regular if path == m.SERVICE_ENTRY else directory
        with patch.object(Path, 'resolve', lambda path: path), patch.object(Path, 'lstat', info):
            self.assertTrue(m.model_process_arguments(args))
            self.assertFalse(m.model_process_arguments(args[:-2] + [b'runner']))
            self.assertFalse(m.model_process_arguments([b'/usr/bin/python3', b'-I', b'/tmp/service_entry.py', b'model']))
            regular.st_mode = stat.S_IFREG | 0o664
            self.assertFalse(m.model_process_arguments(args))

    def test_group_readable_state_is_complete_before_atomic_exposure(self):
        path = self.root / 'state.json'
        original = m.os.replace
        checked = []
        def expose(source, target):
            info = Path(source).stat()
            checked.append((stat.S_IMODE(info.st_mode), info.st_gid, json.loads(Path(source).read_text())))
            return original(source, target)
        with patch.object(m.os, 'replace', side_effect=expose):
            m.write_model_state(path, {'ready': True}, group_readable=True)
        self.assertEqual(checked, [(0o640, self.root.stat().st_gid, {'ready': True})])
        self.assertEqual(path.stat().st_gid, self.root.stat().st_gid)

    def test_readiness_requires_current_model_and_fresh_http(self):
        record = ready()
        def get(path):
            return {'status': 'ok'} if path == '/health' else [{'n_ctx': 2048, 'is_processing': False}]
        with patch.object(m, '_trusted_record', return_value=record), \
                patch.object(m, '_proc_identity', return_value=observed()):
            self.assertTrue(m.foreground_readiness(self.root, SERVICE, now=110, getter=get, require_idle=True))
            self.assertFalse(m.foreground_readiness(self.root, SERVICE, now=116, getter=get))
            self.assertFalse(m.foreground_readiness(self.root, 'e' * 32, now=110, getter=get))
            self.assertFalse(m.foreground_readiness(self.root, SERVICE, now=99, getter=get))
            record['attention_evidence']['verified'] = False
            self.assertFalse(m.foreground_readiness(self.root, SERVICE, now=110, getter=get))

    def test_busy_slot_allowed_for_health_but_not_reconciliation(self):
        def get(path):
            return {'status': 'ok'} if path == '/health' else [{'n_ctx': 2048, 'is_processing': True}]
        with patch.object(m, '_trusted_record', return_value=ready()), \
                patch.object(m, '_proc_identity', return_value=observed()):
            self.assertTrue(m.foreground_readiness(self.root, now=100, getter=get))
            self.assertFalse(m.foreground_readiness(self.root, now=100, getter=get, require_idle=True))

    def test_controller_change_during_http_invalidates_readiness(self):
        before, after = ready(), ready(); after['run_id'] = 'f' * 32
        with patch.object(m, '_trusted_record', side_effect=[before, after]), \
                patch.object(m, '_proc_identity', return_value=observed()):
            self.assertFalse(m.foreground_readiness(self.root, now=100, getter=lambda path:
                {'status': 'ok'} if path == '/health' else [{'n_ctx': 2048, 'is_processing': False}]))

    def _supervisor(self, docker):
        return m.Supervisor(self.root, docker=docker, foreground_controller=owner(),
                            sampler=lambda: {'MemAvailable': 4 * 1024 ** 3},
                            getter=lambda path: {'status': 'ok'} if path == '/health'
                            else [{'n_ctx': 2048, 'is_processing': False}], check_port=lambda: None,
                            restart_request_path=self.root / 'absent/requests/request.json')

    def test_foreground_ready_records_heartbeat_and_group_readable_state(self):
        supervisor = self._supervisor(FakeDocker())
        def finish(instance):
            state = read_json(instance.path)
            self.assertEqual(state['controller'], owner())
            self.assertEqual(state['controller_kind'], m.FOREGROUND_KIND)
            self.assertGreater(state['last_check_at_epoch'], 0)
            self.assertEqual(stat.S_IMODE(instance.path.stat().st_mode), 0o640)
            instance.stop_threads.set()
        with patch.object(m, 'read_runtime_selection', return_value={'image_id': IMAGE}), \
                patch.object(m, 'validate_runtime_image', return_value={'Id': IMAGE}), \
                patch.object(m, 'restart_request', return_value=None):
            state = supervisor.start(ready_callback=finish)
        self.assertTrue(state['stop_confirmed'])

    def test_orphan_requires_proved_dead_controller_and_matching_container(self):
        docker = FakeDocker()
        docker.current = {'Id': CID, 'Name': '/' + m.NAME, 'State': {'Running': True},
                          'Config': {'Labels': {m.OWNER_KEY: RUN}}}
        supervisor = self._supervisor(docker)
        prior = dict(ready(), container_id=CID)
        atomic_json(supervisor.path, prior)
        with patch.object(m, '_trusted_record', return_value=prior), \
                patch.object(m, 'controller_gone', return_value=False):
            with self.assertRaisesRegex(RuntimeError, 'death is unverified'):
                supervisor._recover_foreground_orphan()
        self.assertTrue(docker.current['State']['Running'])
        with patch.object(m, '_trusted_record', return_value=prior), \
                patch.object(m, 'controller_gone', return_value=True):
            supervisor._recover_foreground_orphan()
        self.assertFalse(docker.current['State']['Running'])
        self.assertTrue(read_json(supervisor.path)['orphan_controller_confirmed_dead'])
        self.assertEqual([x for x in docker.calls if x[0] == 'stop'], [('stop', '-t', '5', CID)])

    def test_orphan_label_mismatch_never_stops_container(self):
        docker = FakeDocker()
        docker.current = {'Id': CID, 'Name': '/' + m.NAME, 'State': {'Running': True},
                          'Config': {'Labels': {m.OWNER_KEY: 'e' * 32}}}
        supervisor = self._supervisor(docker)
        prior = dict(ready(), container_id=CID); atomic_json(supervisor.path, prior)
        with patch.object(m, '_trusted_record', return_value=prior), \
                patch.object(m, 'controller_gone', return_value=True):
            with self.assertRaises(RuntimeError):
                supervisor._recover_foreground_orphan()
        self.assertFalse(any(x[0] == 'stop' for x in docker.calls))

    def test_restart_request_is_bound_to_current_model_and_private_owner(self):
        parent = self.root / 'requests'; parent.mkdir(mode=0o700)
        path = parent / 'model-restart.json'
        value = {'schema': 'project-gauge-ai/model-restart/1', 'model_run_id': RUN,
                 'request_id': 'e' * 32, 'reason_class': 'worker_halt'}
        atomic_json(path, value)
        original_lstat = Path.lstat
        # The app file is real, private and owned by this test uid. Only the
        # privileged parent directory metadata is modeled on this non-root host.
        def info(p):
            actual = original_lstat(p)
            if p == self.root:
                fields = list(actual); fields[4] = 0
                return os.stat_result(fields)
            return actual
        with patch.object(Path, 'lstat', info):
            self.assertEqual(m.restart_request(path, RUN, service_uid=os.getuid()), value)
            self.assertIsNone(m.restart_request(path, 'f' * 32, service_uid=os.getuid()))
            os.chmod(path, 0o644)
            with self.assertRaises(RuntimeError):
                m.restart_request(path, RUN, service_uid=os.getuid())
            os.chmod(path, 0o600)
            value['command'] = 'not permitted'; atomic_json(path, value)
            with self.assertRaises(RuntimeError):
                m.restart_request(path, RUN, service_uid=os.getuid())

    def test_restart_request_saved_before_supervisor_stops(self):
        supervisor = self._supervisor(FakeDocker())
        supervisor.record = dict(ready(), container_id=CID)
        request = {'schema': 'project-gauge-ai/model-restart/1', 'model_run_id': RUN,
                   'request_id': 'e' * 32, 'reason_class': 'worker_halt'}
        with patch.object(m, 'restart_request', return_value=request):
            with self.assertRaisesRegex(RuntimeError, 'recovery requested'):
                supervisor.check()
        self.assertEqual(read_json(supervisor.path)['restart_request'], request)

    def test_stopped_receipt_migration_is_live_verified_and_sanitized(self):
        old, new = self.root / 'old', self.root / 'new'
        (old / 'model').mkdir(parents=True); (new / 'model').mkdir(parents=True)
        record = dict(ready(), container_id=CID, unexpected_secret='do-not-copy')
        atomic_json(old / 'model/state.json', record)
        docker = FakeDocker()
        docker.current = {'Id': CID, 'Name': '/' + m.NAME, 'State': {'Running': False},
                          'Config': {'Labels': {m.OWNER_KEY: RUN}}}
        with patch.object(m.os, 'geteuid', return_value=0), \
                patch.object(m, 'protected_directory', side_effect=lambda path: Path(path)):
            result = m.import_stopped_receipt(old, new, docker=docker)
        saved = read_json(new / 'model/state.json')
        self.assertTrue(result['imported'])
        self.assertEqual(saved['container_id'], CID)
        self.assertNotIn('unexpected_secret', saved)
        self.assertNotIn('controller', saved)
        self.assertEqual(stat.S_IMODE((new / 'model/state.json').stat().st_mode), 0o640)
        self.assertEqual(docker.calls, [])

    def test_receipt_migration_never_changes_running_or_unowned_container(self):
        old, new = self.root / 'old', self.root / 'new'
        (old / 'model').mkdir(parents=True); (new / 'model').mkdir(parents=True)
        atomic_json(old / 'model/state.json', dict(ready(), container_id=CID))
        for running, label in ((True, RUN), (False, 'f' * 32)):
            docker = FakeDocker()
            docker.current = {'Id': CID, 'Name': '/' + m.NAME, 'State': {'Running': running},
                              'Config': {'Labels': {m.OWNER_KEY: label}}}
            with self.subTest(running=running, label=label), \
                    patch.object(m.os, 'geteuid', return_value=0), \
                    patch.object(m, 'protected_directory', side_effect=lambda path: Path(path)):
                with self.assertRaises(RuntimeError):
                    m.import_stopped_receipt(old, new, docker=docker)
            self.assertFalse((new / 'model/state.json').exists())
            self.assertEqual(docker.calls, [])

    def test_existing_root_receipt_preserved_without_import(self):
        old, new = self.root / 'old', self.root / 'new'
        (new / 'model').mkdir(parents=True)
        previous = dict(ready(), container_id=CID)
        atomic_json(new / 'model/state.json', previous)
        docker = FakeDocker()
        docker.current = {'Id': CID, 'Name': '/' + m.NAME, 'State': {'Running': False},
                          'Config': {'Labels': {m.OWNER_KEY: RUN}}}
        with patch.object(m.os, 'geteuid', return_value=0), \
                patch.object(m, 'protected_directory', side_effect=lambda path: Path(path)), \
                patch.object(m, '_trusted_record', return_value=previous):
            self.assertFalse(m.import_stopped_receipt(old, new, docker=docker)['imported'])
        self.assertEqual(read_json(new / 'model/state.json'), previous)

    def test_low_root_disk_prevents_new_run_or_container(self):
        docker = FakeDocker()
        supervisor = self._supervisor(docker)
        supervisor.disk_sampler = lambda path: N(free=m.MIN_MODEL_DISK_FREE - 1)
        with patch.object(m, 'read_runtime_selection', return_value={'image_id': IMAGE}):
            with self.assertRaisesRegex(RuntimeError, '1 GiB reserve'):
                supervisor.start()
        self.assertIsNone(supervisor.out)
        self.assertEqual(docker.calls, [])
        failure = read_json(supervisor.root / 'disk_failure.json')
        self.assertEqual(failure['filesystem_path'], str(supervisor.root))
        self.assertEqual(failure['free_bytes'], m.MIN_MODEL_DISK_FREE - 1)
        self.assertFalse(failure['evidence_deleted'])

    def test_running_root_disk_pressure_stops_only_owned_model(self):
        docker = FakeDocker()
        supervisor = self._supervisor(docker)
        free = [m.MIN_MODEL_DISK_FREE]
        supervisor.disk_sampler = lambda path: N(free=free[0])
        def pressure(instance):
            self.assertEqual(read_json(instance.path)['state'], 'ready')
            free[0] = m.MIN_MODEL_DISK_FREE - 1
        with patch.object(m, 'read_runtime_selection', return_value={'image_id': IMAGE}), \
                patch.object(m, 'validate_runtime_image', return_value={'Id': IMAGE}), \
                patch.object(m, 'restart_request', return_value=None):
            with self.assertRaisesRegex(RuntimeError, '1 GiB reserve'):
                supervisor.start(ready_callback=pressure)
        final = read_json(supervisor.path)
        self.assertTrue(final['stop_confirmed'])
        self.assertEqual(final['state'], 'stopped')
        self.assertEqual(final['disk_failure']['free_bytes'], m.MIN_MODEL_DISK_FREE - 1)
        self.assertEqual([call for call in docker.calls if call[0] == 'stop'], [('stop', '-t', '5', CID)])
        self.assertFalse(docker.original['State']['Running'])
        self.assertTrue((supervisor.out / 'disk_failure.json').is_file())

    def test_unknown_root_disk_space_fails_closed(self):
        supervisor = self._supervisor(FakeDocker())
        def unavailable(path):
            raise OSError('filesystem unavailable')
        supervisor.disk_sampler = unavailable
        with self.assertRaisesRegex(RuntimeError, 'could not be measured'):
            supervisor.require_disk('startup_preflight')
        self.assertIsNone(read_json(supervisor.root / 'disk_failure.json')['free_bytes'])


if __name__ == '__main__':
    unittest.main()
