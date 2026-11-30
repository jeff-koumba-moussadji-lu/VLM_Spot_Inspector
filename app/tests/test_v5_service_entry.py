"""Service entry security and privilege-boundary regression tests (no systemd writes)."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from mission_inspection import credentials, model_service, store as store_module

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('v5_entry_under_test', ROOT / 'service_entry.py')
entry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(entry)
install_spec = importlib.util.spec_from_file_location('v5_install_entry_tests', ROOT / 'install_unattended.py')
installer = importlib.util.module_from_spec(install_spec)
install_spec.loader.exec_module(installer)


class ServiceEntryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.release = self.root / 'release'
        self.release.mkdir()
        (self.release / 'mission_inspection').mkdir()
        for relative in ('service_entry.py', 'mission_inspection/unattended.py'):
            (self.release / relative).write_text('# fixture\n')
        self.app = self.root / 'application.json'
        self.runtime = self.root / 'runtime.json'
        self.app.write_text('{}')
        self.runtime.write_text('{}')
        self.config_path = self.root / 'service.json'
        self.config = {'schema': 'project-gauge-ai/unattended/1', 'release': str(self.release),
                       'service_user': 'spot', 'application_config': str(self.app),
                       'runtime_config': str(self.runtime), 'model_state_root': '/var/lib/project-gauge-ai',
                       'stored_robot_credentials': '/etc/project-gauge-ai/robot.json',
                       'robot_credential_file': '/run/project-gauge-ai/robot.json',
                       'robot': '192.0.2.3', 'spool': str(self.root / 'spool')}
        self.config_path.write_text(json.dumps(self.config))
        self.user = SimpleNamespace(pw_uid=1234, pw_gid=1234)
        self.original_path = list(sys.path)
        self.addCleanup(lambda: sys.path.__setitem__(slice(None), self.original_path))

    @contextlib.contextmanager
    def root_owned_fixture(self):
        original = Path.stat
        fixture_root = self.root
        def trusted_stat(path, *args, **kwargs):
            info = original(path, *args, **kwargs)
            mode = info.st_mode
            # Fixture ancestors such as /tmp are not the production /opt tree.
            # Retain real permission bits inside the fixture to test unsafe modes.
            if path != fixture_root and fixture_root not in path.parents:
                mode &= ~0o022
            values = list(info)
            values[0], values[4] = mode, 0
            return os.stat_result(values)
        with patch.object(Path, 'stat', trusted_stat), patch.object(entry, 'ROOT', self.release):
            yield

    def test_root_owned_matching_release_config_is_accepted(self):
        with self.root_owned_fixture():
            self.assertEqual(entry.load_config(self.config_path), self.config)

    def test_mismatched_release_and_non_spot_account_are_rejected(self):
        for key, value in (('release', '/opt/another-release'), ('service_user', 'root')):
            changed = dict(self.config, **{key: value})
            self.config_path.write_text(json.dumps(changed))
            with self.root_owned_fixture(), self.assertRaises(ValueError):
                entry.load_config(self.config_path)

    def test_symlink_application_config_is_rejected(self):
        alias = self.root / 'application-link.json'
        alias.symlink_to(self.app)
        changed = dict(self.config, application_config=str(alias))
        self.config_path.write_text(json.dumps(changed))
        with self.root_owned_fixture(), self.assertRaisesRegex(ValueError, 'symbolic links'):
            entry.load_config(self.config_path)

    def test_group_writable_code_parent_is_rejected(self):
        self.release.chmod(0o770)
        with self.root_owned_fixture(), self.assertRaisesRegex(ValueError, 'not group/world-writable'):
            entry.load_config(self.config_path)

    def test_unprivileged_model_entry_does_not_call_model(self):
        with patch.object(entry, 'load_config', return_value=self.config), \
                patch.object(entry.os, 'geteuid', return_value=1234), \
                patch.object(model_service, 'main') as model, patch.dict(os.environ, {}, clear=False):
            with self.assertRaisesRegex(ValueError, 'privileged supervisor'):
                entry.main(['model'])
        model.assert_not_called()

    def test_root_model_entry_uses_fixed_unattended_profile_and_trusted_import_paths(self):
        with patch.object(entry, 'ROOT', self.release), \
                patch.object(entry, 'load_config', return_value=self.config), \
                patch.object(entry.os, 'geteuid', return_value=0), \
                patch.object(model_service, 'main', return_value=0) as model, \
                patch.dict(os.environ, {'PYTHONPATH': '/untrusted/code'}, clear=False):
            self.assertEqual(entry.main(['model']), 0)
            self.assertEqual(os.environ['PYTHONPATH'], str(self.release / '.sdk'))
            self.assertEqual(sys.path[:2], [str(self.release), str(self.release / '.sdk')])
        model.assert_called_once_with(['start', '--unattended', '--data', '/var/lib/project-gauge-ai',
                                       '--runtime-config', str(self.runtime)])

    def test_status_entry_requires_spot_uid_and_never_runs_pipeline(self):
        from mission_inspection import unattended
        fake_store = object()
        report = {'armed_for_capture': False, 'phase': 'waiting_for_model'}
        output = io.StringIO()
        with patch.object(entry, 'load_config', return_value=self.config), \
                patch.object(entry.pwd, 'getpwnam', return_value=self.user), \
                patch.object(entry.os, 'geteuid', return_value=1234), \
                patch.object(store_module, 'Store', return_value=fake_store), \
                patch.object(unattended, 'status', return_value=report) as status, \
                patch.object(unattended, 'run') as run, patch.dict(os.environ, {}, clear=False), \
                contextlib.redirect_stdout(output):
            self.assertEqual(entry.main(['status']), 2)
        status.assert_called_once_with(fake_store, self.config)
        run.assert_not_called()
        self.assertEqual(json.loads(output.getvalue()), report)
        with patch.object(entry, 'load_config', return_value=self.config), \
                patch.object(entry.pwd, 'getpwnam', return_value=self.user), \
                patch.object(entry.os, 'geteuid', return_value=0), patch.dict(os.environ, {}, clear=False):
            with self.assertRaisesRegex(ValueError, 'spot service account'):
                entry.main(['status'])

    def test_credential_staging_requires_root_and_fixed_private_destination(self):
        secret = {'schema': credentials.SCHEMA, 'robot': self.config['robot'],
                  'username': 'robot-user', 'password': 'PRIVATE-CANARY', 'robot_serial': 'serial'}
        output = io.StringIO()
        with patch.object(entry.os, 'geteuid', return_value=0), \
                patch.object(entry.pwd, 'getpwnam', return_value=self.user), \
                patch.object(entry, 'private_directory') as directory, \
                patch.object(credentials, 'robot_credentials', return_value=secret) as read, \
                patch.object(credentials, 'write_private_json') as write, contextlib.redirect_stdout(output):
            entry.stage_credentials(self.config)
        read.assert_called_once_with('/etc/project-gauge-ai/robot.json', owner_uid=0, expected_robot='192.0.2.3')
        write.assert_called_once_with(Path('/run/project-gauge-ai/robot.json'), secret, 1234, 1234)
        self.assertNotIn('PRIVATE-CANARY', output.getvalue())
        self.assertEqual(directory.call_args_list[0].args, ('/run/project-gauge-ai', 0, 1234, 0o750))
        with patch.object(entry.os, 'geteuid', return_value=1234), \
                patch.object(credentials, 'robot_credentials') as read:
            with self.assertRaisesRegex(ValueError, 'fixed root setup helper'):
                entry.stage_credentials(self.config)
        read.assert_not_called()
        with patch.object(entry.os, 'geteuid', return_value=0), \
                patch.object(entry.pwd, 'getpwnam', return_value=self.user), \
                patch.object(entry, 'private_directory'), \
                patch.object(credentials, 'robot_credentials', return_value=secret), \
                patch.object(credentials, 'write_private_json') as write:
            with self.assertRaisesRegex(ValueError, 'Unexpected runtime credential destination'):
                entry.stage_credentials(dict(self.config, robot_credential_file='/tmp/credential.json'))
        write.assert_not_called()

    def test_secret_file_rejects_world_readable_hardlinks_and_wrong_robot(self):
        path = self.root / 'robot-private.json'
        document = {'schema': credentials.SCHEMA, 'robot': '192.0.2.3', 'username': 'user',
                    'password': 'PRIVATE-CANARY', 'robot_serial': 'serial'}
        path.write_text(json.dumps(document))
        path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, '0600'):
            credentials.robot_credentials(path)

        path.chmod(0o600)
        with self.assertRaisesRegex(ValueError, 'another robot'):
            credentials.robot_credentials(path, expected_robot='192.0.2.4')
        linked = self.root / 'linked.json'
        os.link(path, linked)
        with self.assertRaisesRegex(ValueError, '0600'):
            credentials.robot_credentials(path)

    def test_secret_reader_rejects_symlink_and_fifo_without_blocking(self):
        original = self.root / 'original.json'
        original.write_text('{}')
        original.chmod(0o600)
        link = self.root / 'symlink.json'
        link.symlink_to(original)
        with self.assertRaisesRegex(ValueError, 'symbolic links'):
            credentials.robot_credentials(link)
        fifo = self.root / 'credential-pipe'
        os.mkfifo(fifo, 0o600)
        with self.assertRaisesRegex(ValueError, 'ordinary private'):
            credentials.robot_credentials(fifo)

    def test_private_write_is_atomic_mode600_and_readable_by_expected_owner(self):
        path = self.root / 'fresh-private.json'
        document = {'schema': credentials.SCHEMA, 'robot': '192.0.2.3', 'username': 'user',
                    'password': 'PRIVATE-CANARY', 'robot_serial': 'serial'}
        credentials.write_private_json(path, document, os.geteuid(), os.getegid())
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(credentials.robot_credentials(path), document)
        self.assertEqual(list(self.root.glob('.credential-*')), [])

    def test_saved_credential_is_reused_without_password_prompt(self):
        document = {'schema': credentials.SCHEMA, 'robot': '192.0.2.3', 'username': 'user',
                    'password': 'PRIVATE-CANARY', 'robot_serial': 'serial'}
        (self.root / 'robot.json').write_text('fixture existence only')
        prompt = Mock(side_effect=AssertionError('No prompt permitted'))
        validator = Mock(return_value='serial')
        output = io.StringIO()
        with patch.object(installer, 'ETC', self.root), \
                patch.object(credentials, 'robot_credentials', return_value=document), \
                patch.object(credentials, 'write_private_json') as write, contextlib.redirect_stdout(output):
            serial = installer.configure_robot({'robot': '192.0.2.3', 'username': 'user'}, self.user,
                                                validator=validator, password_getter=prompt)
        self.assertEqual(serial, 'serial')
        validator.assert_called_once_with('192.0.2.3', 'user', 'PRIVATE-CANARY')
        prompt.assert_not_called()
        write.assert_not_called()
        self.assertNotIn('PRIVATE-CANARY', output.getvalue())

    def test_failed_rotation_preserves_existing_secret_bytes(self):
        path = self.root / 'robot.json'
        old = b'previous private credential bytes'
        path.write_bytes(old)
        with patch.object(installer, 'ETC', self.root):
            with self.assertRaisesRegex(RuntimeError, 'credential validation failed'):
                installer.configure_robot({'robot': '192.0.2.3', 'username': 'user'}, self.user, rotate=True,
                    validator=Mock(side_effect=RuntimeError('PRIVATE-CANARY response body')),
                    password_getter=lambda prompt: 'PRIVATE-CANARY')
        self.assertEqual(path.read_bytes(), old)

    def test_systemd_privileges_are_split_and_no_secret_environment_is_declared(self):
        units = installer.unit_documents()
        model = units['project-gauge-model.service']
        pipeline = units['project-gauge-pipeline.service']
        timer = units['project-gauge-model-recovery.timer']
        self.assertIn('User=root\nGroup=spot', model)
        self.assertIn('StartLimitIntervalSec=1800', model)
        self.assertIn('StartLimitBurst=3', model)
        self.assertIn('User=spot\nGroup=spot', pipeline)
        self.assertNotIn('User=root', pipeline)
        self.assertIn('ExecStartPre=+/usr/bin/python3 -I ', pipeline)
        self.assertIn('NoNewPrivileges=true', pipeline)
        self.assertIn('WatchdogSec=120', pipeline)
        self.assertIn('Unit=project-gauge-model.service', timer)
        for content in units.values():
            self.assertNotIn('PRIVATE-CANARY', content)
            self.assertNotIn('EnvironmentFile=', content)
            self.assertNotIn('PASSWORD=', content)
            self.assertNotIn('TOKEN=', content)

    def test_validation_failure_does_not_save_or_expose_password(self):
        output = io.StringIO()
        with patch.object(installer, 'ETC', self.root), \
                patch.object(credentials, 'write_private_json') as write, contextlib.redirect_stdout(output):
            with self.assertRaises(Exception) as caught:
                installer.configure_robot({'robot': '192.0.2.3', 'username': 'user'}, self.user,
                    validator=Mock(side_effect=RuntimeError('PRIVATE-CANARY response body')),
                    password_getter=lambda prompt: 'PRIVATE-CANARY')
        write.assert_not_called()
        self.assertNotIn('PRIVATE-CANARY', str(caught.exception))
        self.assertNotIn('PRIVATE-CANARY', output.getvalue())


if __name__ == '__main__':
    unittest.main()
