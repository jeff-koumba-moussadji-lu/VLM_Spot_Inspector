import fcntl
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('diagnostic_patch_install', ROOT / 'APPLY_ON_COREIO.py')
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class PatchInstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.target, self.spool, self.package = root / 'app', root / 'spool', root / 'package'
        (self.target / 'mission_inspection').mkdir(parents=True)
        (self.target / 'config').mkdir()
        (self.target / 'config/runtime.json').write_bytes(b'private local config')
        (self.spool / 'model').mkdir(parents=True)
        (self.spool / 'worker_halt.json').write_bytes(b'preserve halt')
        (self.spool / 'queue.db').write_bytes(b'preserve queue')
        (self.package / 'payload/mission_inspection').mkdir(parents=True)
        self.source = self.target / 'mission_inspection/model_service.py'
        self.old = b'old = 1\n'
        self.source.write_bytes(self.old)
        self.manifest = {'files': {}}
        for relative in mod.FILES:
            data = b'new = 2\n' if relative.endswith('.py') else b'#!/bin/bash\nexit 0\n'
            (self.package / 'payload' / relative).write_bytes(data)
            before = [mod.digest(self.old)] if relative.endswith('model_service.py') else [None]
            self.manifest['files'][relative] = {'before': before, 'after': mod.digest(data)}
        self.save_manifest()
        self.root_patch = patch.object(mod, 'ROOT', self.package)
        self.root_patch.start()
        self.addCleanup(self.root_patch.stop)

    def save_manifest(self):
        (self.package / 'manifest.json').write_text(json.dumps(self.manifest))

    def assert_original_preserved(self):
        self.assertEqual(self.source.read_bytes(), self.old)
        self.assertFalse((self.target / 'DIAGNOSE_MODEL.sh').exists())
        self.assertFalse((self.target / 'mission_inspection/model_diagnostics.py').exists())
        self.assertFalse((self.target / 'mission_inspection/single_image_trial.py').exists())
        self.assertFalse((self.target / 'TRY_ONE_IMAGE.sh').exists())

    def test_install_idempotence_backup_and_state_preservation(self):
        mod.install(self.target, self.spool)
        mod.install(self.target, self.spool)
        for relative in mod.FILES:
            self.assertEqual((self.target / relative).read_bytes(), (self.package / 'payload' / relative).read_bytes())
        backups = list(self.target.glob('pre-runtime-selection-0.3.4-*'))
        self.assertEqual(len(backups), 1)
        self.assertEqual((backups[0] / 'mission_inspection/model_service.py').read_bytes(), self.old)
        self.assertEqual((self.target / 'config/runtime.json').read_bytes(), b'private local config')
        self.assertEqual((self.spool / 'worker_halt.json').read_bytes(), b'preserve halt')
        self.assertEqual((self.spool / 'queue.db').read_bytes(), b'preserve queue')

    def test_all_lifecycle_locks_refuse_install(self):
        for relative in mod.LOCKS:
            with self.subTest(relative=relative), (self.spool / relative).open('a+') as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaisesRegex(RuntimeError, 'lifecycle is active'):
                    mod.install(self.target, self.spool)
                self.assert_original_preserved()

    def test_unknown_source_or_new_file_is_preserved_without_partial_install(self):
        self.source.write_bytes(b'operator modification\n')
        with self.assertRaisesRegex(ValueError, 'Unrecognized local file'):
            mod.install(self.target, self.spool)
        self.assertEqual(self.source.read_bytes(), b'operator modification\n')

    def test_bad_checksum_and_symlink_refuse_before_install(self):
        p = self.package / 'payload/mission_inspection/model_service.py'
        original = p.read_bytes()
        p.write_bytes(original + b'# altered\n')
        with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
            mod.install(self.target, self.spool)
        self.assert_original_preserved()
        p.write_bytes(original)
        link = self.source
        self.source.unlink()
        link.symlink_to(p)
        with self.assertRaisesRegex(ValueError, 'ordinary path'):
            mod.install(self.target, self.spool)
        self.assertTrue(self.source.is_symlink())

    def test_write_failure_restores_prior_files_and_removes_created_files(self):
        real_write = mod.write_atomic
        def fail_after_model_rename(path, data, mode):
            real_write(path, data, mode)
            if path == self.source and data != self.old:
                raise OSError('simulated fsync failure after rename')
        with patch.object(mod, 'write_atomic', side_effect=fail_after_model_rename):
            with self.assertRaisesRegex(OSError, 'fsync failure'):
                mod.install(self.target, self.spool)
        self.assert_original_preserved()
        self.assertEqual((self.spool / 'worker_halt.json').read_bytes(), b'preserve halt')


if __name__ == '__main__':
    unittest.main()
