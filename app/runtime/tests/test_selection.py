import fcntl
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('runtime_selection', ROOT / 'SELECT_RUNTIME.py')
selection = importlib.util.module_from_spec(spec)
spec.loader.exec_module(selection)
SCHEMA = 'project-gauge-ai/model-runtime/1'
IMAGE_A = 'sha256:' + 'a' * 64
IMAGE_B = 'sha256:' + 'b' * 64
IMAGE_C = 'sha256:' + 'c' * 64


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.temporary')
    temporary.write_text(json.dumps(value, sort_keys=True) + '\n')
    os.replace(str(temporary), str(path))


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.target = self.root / 'app'
        self.spool = self.root / 'spool'
        self.config = self.target / 'config/model_runtime.json'
        self.receipt = self.root / 'build-results/runtime_receipt.json'
        self.backup = self.receipt.parent / 'selection_backup.json'
        self.containers = {}
        self.docker = SimpleNamespace(inspect=Mock(side_effect=lambda name, missing_ok: self.containers.get(name)))
        self.model = SimpleNamespace(NAME='gauge-autowalk-model-v2', ORIGINAL='inspection-vlm',
            RUNTIME_SCHEMA=SCHEMA, atomic_json=write_json, read_runtime_selection=self.read_config,
            validate_runtime_image=Mock(return_value={'Id': IMAGE_A}))
        self.set_receipt(IMAGE_A)

    def set_receipt(self, image_id):
        write_json(self.receipt, {'schema': 'project-gauge-ai/runtime-build/1', 'image_id': image_id})

    def read_config(self, path):
        if not path.exists():
            return None
        value = json.loads(path.read_text())
        if not isinstance(value, dict) or set(value) != {'schema', 'image_id'} or value['schema'] != SCHEMA:
            raise RuntimeError('Unsupported runtime configuration; preserved')
        return value

    def run_select(self, restore=False):
        return selection.select(self.target, self.spool, self.receipt, restore,
                                model=self.model, docker=self.docker)

    def test_select_and_restore_absent_config_without_modifying_spool_data(self):
        self.spool.mkdir()
        data = self.spool / 'queued-and-halt.fixture'
        data.write_bytes(b'queued photographs and existing worker halt')
        self.run_select()
        chosen = {'schema': SCHEMA, 'image_id': IMAGE_A}
        self.assertEqual(self.read_config(self.config), chosen)
        self.assertEqual(json.loads(self.backup.read_text()), {'previous': None, 'selected': chosen})
        self.model.validate_runtime_image.assert_called_once_with(self.docker, IMAGE_A)
        self.run_select(restore=True)
        self.assertFalse(self.config.exists())
        self.assertEqual(data.read_bytes(), b'queued photographs and existing worker halt')

    def test_second_candidate_keeps_original_restore_target(self):
        self.run_select()
        self.set_receipt(IMAGE_B)
        self.run_select()
        self.assertEqual(self.read_config(self.config)['image_id'], IMAGE_B)
        self.assertIsNone(json.loads(self.backup.read_text())['previous'])
        self.run_select(restore=True)
        self.assertFalse(self.config.exists())

    def test_restore_prior_selected_runtime_validates_that_image(self):
        previous = {'schema': SCHEMA, 'image_id': IMAGE_C}
        selected = {'schema': SCHEMA, 'image_id': IMAGE_A}
        write_json(self.config, selected)
        write_json(self.backup, {'previous': previous, 'selected': selected})
        self.run_select(restore=True)
        self.assertEqual(self.read_config(self.config), previous)
        self.model.validate_runtime_image.assert_called_once_with(self.docker, IMAGE_C)

    def test_invalid_image_does_not_create_selection_or_backup(self):
        self.model.validate_runtime_image.side_effect = RuntimeError('Wrong architecture or missing runtime provenance')
        with self.assertRaisesRegex(RuntimeError, 'Wrong architecture'):
            self.run_select()
        self.assertFalse(self.config.exists())
        self.assertFalse(self.backup.exists())

    def test_active_helper_or_original_container_preserves_selection(self):
        for name in (self.model.NAME, self.model.ORIGINAL):
            with self.subTest(container=name):
                self.containers = {name: {'State': {'Running': True, 'Restarting': False}}}
                with self.assertRaisesRegex(RuntimeError, 'container is active'):
                    self.run_select()
                self.assertFalse(self.config.exists())
                self.assertFalse(self.backup.exists())
        self.model.validate_runtime_image.assert_not_called()

    def test_every_model_and_worker_lock_blocks_selection_before_mutation(self):
        for relative in selection.LOCKS:
            with self.subTest(lock=relative):
                path = self.spool / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open('a+') as held:
                    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    with self.assertRaisesRegex(RuntimeError, 'active'):
                        self.run_select()
                self.assertFalse(self.config.exists())
                self.assertFalse(self.backup.exists())
        self.docker.inspect.assert_not_called()

    def test_unrecognized_and_other_valid_config_are_preserved_byte_for_byte(self):
        for value in ({'custom_operator_setting': 'preserve me'},
                      {'schema': SCHEMA, 'image_id': IMAGE_C}):
            with self.subTest(config=value):
                write_json(self.config, value)
                before = self.config.read_bytes()
                with self.assertRaises((RuntimeError, ValueError)):
                    self.run_select()
                self.assertEqual(self.config.read_bytes(), before)
                self.assertFalse(self.backup.exists())

    def test_restore_refuses_to_overwrite_a_later_operator_selection(self):
        self.run_select()
        write_json(self.config, {'schema': SCHEMA, 'image_id': IMAGE_C})
        before = self.config.read_bytes()
        with self.assertRaisesRegex(ValueError, 'changed since'):
            self.run_select(restore=True)
        self.assertEqual(self.config.read_bytes(), before)

    def test_failed_second_selection_restores_prior_config_and_backup(self):
        self.run_select()
        previous_config, previous_backup = self.config.read_bytes(), self.backup.read_bytes()
        self.set_receipt(IMAGE_B)
        for after_rename in (False, True):
            with self.subTest(after_rename=after_rename):
                def fail_new_config(path, value):
                    if path == self.config and value.get('image_id') == IMAGE_B:
                        if after_rename:
                            write_json(path, value)
                        raise OSError('simulated config persistence failure')
                    write_json(path, value)
                self.model.atomic_json = fail_new_config
                with self.assertRaisesRegex(OSError, 'persistence failure'):
                    self.run_select()
                self.assertEqual(self.config.read_bytes(), previous_config)
                self.assertEqual(self.backup.read_bytes(), previous_backup)
        self.model.atomic_json = write_json
        self.run_select(restore=True)
        self.assertFalse(self.config.exists())

    def test_first_selection_failure_after_rename_removes_new_config_and_backup(self):
        def fail_after_config_rename(path, value):
            write_json(path, value)
            if path == self.config:
                raise OSError('simulated post-rename failure')
        self.model.atomic_json = fail_after_config_rename
        with self.assertRaisesRegex(OSError, 'post-rename failure'):
            self.run_select()
        self.assertFalse(self.config.exists())
        self.assertFalse(self.backup.exists())

    def test_incomplete_rollback_is_reported_and_other_backup_is_restored(self):
        self.run_select()
        previous_backup = self.backup.read_bytes()
        self.set_receipt(IMAGE_B)
        normal_restore = selection.restore_bytes
        def fail_after_config_rename(path, value):
            write_json(path, value)
            if path == self.config:
                raise OSError('simulated persistence failure')
        def fail_config_restore(path, data):
            if path == self.config:
                raise OSError('simulated rollback disk failure')
            normal_restore(path, data)
        self.model.atomic_json = fail_after_config_rename
        with patch.object(selection, 'restore_bytes', side_effect=fail_config_restore):
            with self.assertRaisesRegex(RuntimeError, 'restoration is incomplete'):
                self.run_select()
        self.assertEqual(self.backup.read_bytes(), previous_backup)


if __name__ == '__main__':
    unittest.main()
