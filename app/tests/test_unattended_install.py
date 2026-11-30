import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('unattended_installer_test', ROOT / 'install_unattended.py')
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class InstallerFlowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.application = self.base / 'application'
        (self.application / 'config').mkdir(parents=True)
        self.spool = self.base / 'spool'; self.spool.mkdir()
        self.etc = self.base / 'etc'; self.etc.mkdir()
        self.release = self.base / 'release'; self.release.mkdir()
        self.units = self.base / 'units'; self.units.mkdir()
        self.local = {'source': 'daq', 'robot': '192.168.50.3', 'username': 'spotadmin',
                      'epoch': 'test', 'legacy_root': str(self.base / 'reader'),
                      'password': 'must-never-copy-to-public-config', 'api_token': 'also-secret'}
        (self.application / 'config/local.json').write_text(json.dumps(self.local))
        runtime = {'schema': 'project-gauge-ai/model-runtime/1', 'image_id': 'sha256:' + 'a' * 64}
        (self.application / 'config/model_runtime.json').write_text(json.dumps(runtime))
        self.account = SimpleNamespace(pw_name='spot', pw_uid=os.geteuid(), pw_gid=os.getegid(), pw_dir=str(self.base))
        self.args = SimpleNamespace(source=str(self.base), application=str(self.application), spool=str(self.spool),
                                    user='spot', rotate_credentials=False, enable_now=True, readiness_timeout=30)

    def test_full_setup_reaches_live_readiness_and_excludes_unknown_secret_fields(self):
        calls = []
        def cmd(args, check=True):
            calls.append(args)
            return SimpleNamespace(returncode=3 if 'is-active' in args else 0)
        original_write = installer.write
        def write(path, data, mode=0o644, uid=0, gid=0):
            path = Path(path)
            if path.parent == Path('/etc/systemd/system'):
                path = self.units / path.name
            path.parent.mkdir(parents=True, exist_ok=True)
            return original_write(path, data, mode, self.account.pw_uid, self.account.pw_gid)
        def directory(path, mode=0o755, uid=0, gid=0):
            Path(path).mkdir(parents=True, exist_ok=True)
        with patch.object(installer, 'ETC', self.etc), patch.object(installer, 'RELEASE', self.release), \
             patch.object(installer, 'MODEL_DATA', self.base / 'modeldata'), \
             patch.object(installer.os, 'geteuid', return_value=self.account.pw_uid), \
             patch.object(installer.platform, 'system', return_value='Linux'), \
             patch.object(installer.platform, 'machine', return_value='aarch64'), \
             patch.object(installer.pwd, 'getpwnam', return_value=self.account), \
             patch.object(installer, 'verify_source', return_value={'files': {}}), \
             patch.object(installer, 'install_release') as freeze, \
             patch.object(installer, 'configure_robot', return_value='spot-serial') as credentials, \
             patch.object(installer, 'command', side_effect=cmd), patch.object(installer, 'write', side_effect=write), \
             patch.object(installer, 'directory', side_effect=directory), \
             patch.object(installer, 'as_user', return_value=SimpleNamespace(returncode=0, stdout='{"armed_for_capture":true}\n')), \
             patch('mission_inspection.model_service.DirectDocker'), \
             patch('mission_inspection.model_service.validate_runtime_image') as validate_image, \
             patch('mission_inspection.model_service.import_stopped_receipt') as migrate:
            # Privilege enforcement itself is covered by entry tests. The full
            # control-flow test substitutes only the privileged boundary calls.
            with patch.object(installer.os, 'geteuid', return_value=0), \
                 patch.object(self.account, 'pw_uid', self.spool.stat().st_uid):
                self.assertEqual(installer.install(self.args), 0)
        config = json.loads((self.etc / 'service.json').read_text())
        copied = (self.etc / 'application.json').read_text()
        self.assertNotIn('must-never-copy', copied)
        self.assertNotIn('also-secret', copied)
        self.assertEqual(len(config['credential_revision']), 32)
        self.assertEqual(config['robot_serial'], 'spot-serial')
        self.assertTrue(freeze.called and credentials.called and validate_image.called and migrate.called)
        self.assertTrue(any(x[:2] == ['systemctl', 'enable'] for x in calls))
        self.assertTrue((self.units / 'project-gauge-model-recovery.timer').exists())

    def test_inventory_tamper_rejected_before_sdk_or_service_execution(self):
        path = self.base / 'payload.py'; path.write_text('before')
        inventory = {'schema': 'project-gauge-ai/package/1', 'files': {'payload.py': hashlib.sha256(b'before').hexdigest()}}
        (self.base / 'PACKAGE_FILES.json').write_text(json.dumps(inventory))
        self.assertEqual(installer.verify_source(self.base), inventory)
        path.write_text('after')
        with self.assertRaisesRegex(ValueError, 'checksum'):
            installer.verify_source(self.base)

    def test_inventory_path_escape_rejected(self):
        (self.base / 'PACKAGE_FILES.json').write_text(json.dumps({'schema': 'project-gauge-ai/package/1',
                                                               'files': {'../secret': 'a' * 64}}))
        with self.assertRaisesRegex(ValueError, 'path'):
            installer.verify_source(self.base)

    def test_sdk_extract_uses_isolated_verified_stage_and_never_user_sdk(self):
        source = self.base / 'source'; source.mkdir()
        for name in ('service_entry.py', 'mission_inspection/unattended.py', 'INSTALL_BUNDLED_SDK.py'):
            path = source / name; path.parent.mkdir(parents=True, exist_ok=True); path.write_text('# fixture\n')
        inventory = {'files': {str(p.relative_to(source)): installer.sha(p) for p in source.rglob('*') if p.is_file()}}
        destination = self.base / 'new-release'
        def execute(command, **kwargs):
            self.assertEqual(command[:2], ['/usr/bin/python3', '-I'])
            self.assertTrue(command[2].endswith('/INSTALL_BUNDLED_SDK.py'))
            self.assertNotIn('PYTHONPATH', kwargs['env'])
            stage = Path(command[2]).parent
            (stage / '.sdk').mkdir()
            (stage / '.sdk/vendor.py').write_text('# pinned fixture SDK\n')
            return SimpleNamespace(returncode=0)
        with patch.object(installer.subprocess, 'run', side_effect=execute), \
             patch.object(installer.os, 'chown'), patch.object(installer.os, 'fchown'):
            installer.install_release(source, inventory, destination)
        self.assertTrue((destination / '.sdk/vendor.py').is_file())
        self.assertEqual((destination / 'service_entry.py').read_text(), '# fixture\n')
        self.assertEqual(destination.stat().st_mode & 0o777, 0o755)

    def test_active_install_rotation_requires_stop_before_prompt(self):
        with self.assertRaisesRegex(ValueError, 'Stop'):
            installer.reuse_running(self.local, self.application, self.spool, self.account,
                                    ['project-gauge-model.service'], rotate=True)

    def test_running_identical_install_reuses_health_without_credential_prompt(self):
        (self.etc / 'service.json').write_text(json.dumps({'release': str(self.release), 'spool': str(self.spool)}))
        (self.etc / 'application.json').write_text(json.dumps(self.local))
        (self.etc / 'model_runtime.json').write_bytes((self.application / 'config/model_runtime.json').read_bytes())
        with patch.object(installer, 'ETC', self.etc):
            for name, value in installer.unit_documents().items():
                (self.units / name).write_text(value)
        original_regular = installer.regular
        def checked(path):
            path = Path(path)
            if path.parent == Path('/etc/systemd/system'):
                return original_regular(self.units / path.name)
            value = original_regular(path)
            if path == self.etc / 'service.json':
                wrapped = Mock(wraps=value)
                wrapped.stat.return_value = SimpleNamespace(st_uid=0, st_mode=0o100644)
                return wrapped
            return value
        with patch.object(installer, 'ETC', self.etc), patch.object(installer, 'RELEASE', self.release), \
             patch.object(installer, 'regular', side_effect=checked), \
             patch.object(installer, 'as_user', return_value=SimpleNamespace(returncode=0, stdout='{}\n')) as status, \
             patch.object(installer, 'configure_robot') as credentials:
            self.assertEqual(installer.reuse_running(self.local, self.application, self.spool, self.account,
                                                    list(installer.UNIT_NAMES)), 0)
            status.assert_called_once()
            credentials.assert_not_called()
            changed = dict(self.local, epoch='new')
            with self.assertRaisesRegex(ValueError, 'configuration changed'):
                installer.reuse_running(changed, self.application, self.spool, self.account,
                                        list(installer.UNIT_NAMES))


if __name__ == '__main__':
    unittest.main()
