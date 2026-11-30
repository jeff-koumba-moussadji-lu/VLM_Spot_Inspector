"""Immutable local runtime selection tests; no Docker or model is launched."""
import copy
import json
import os
import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mission_inspection.model_service import (
    IMAGE_FALLBACK, MODEL_ARGS, RUNTIME_LABELS, RUNTIME_SCHEMA, WEIGHT_FILES,
    Supervisor, create_args, read_runtime_selection, validate_runtime_image,
)
from tests.test_model_service import FakeDocker, ORIGINAL_ID, original


IMAGE = 'sha256:' + '9' * 64


class RuntimeDocker(FakeDocker):
    def __init__(self):
        super().__init__()
        self.image = {'Id': IMAGE, 'Os': 'linux', 'Architecture': 'arm64',
                      'Config': {'Labels': dict(RUNTIME_LABELS), 'Env': ['PASSWORD=private-do-not-copy']}}

    def call(self, *args, **kwargs):
        if args[:2] == ('image', 'inspect'):
            self.calls.append(args)
            return SimpleNamespace(stdout=json.dumps([self.image]), returncode=0)
        return super().call(*args, **kwargs)


class RuntimeSelectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = self.root / 'config' / 'model_runtime.json'
        self.config.parent.mkdir()
        self.weights = self.root / 'models'
        self.weights.mkdir()
        for name in WEIGHT_FILES:
            (self.weights / name).write_bytes(b'GGUF' + struct.pack('<I', 3) + b'\0' * 24)
        weights_patch = patch('mission_inspection.model_service.WEIGHTS_FALLBACK', str(self.weights))
        weights_patch.start()
        self.addCleanup(weights_patch.stop)
        self.docker = RuntimeDocker()

    def selection(self):
        value = {'schema': RUNTIME_SCHEMA, 'image_id': IMAGE}
        self.config.write_text(json.dumps(value))
        return value

    def supervisor(self):
        return Supervisor(self.root / 'data', docker=self.docker,
                          sampler=lambda: {'MemAvailable': 4 * 1024 ** 3},
                          getter=lambda path: {'status': 'ok'} if path == '/health'
                          else [{'is_processing': False, 'n_ctx': 2048}],
                          check_port=lambda: None, runtime_config_path=self.config)

    def test_absent_selection_keeps_default_and_does_not_create_file(self):
        self.assertIsNone(read_runtime_selection(self.config, docker=self.docker))
        self.assertFalse(self.config.exists())
        self.assertEqual(self.docker.calls, [])
        with patch('mission_inspection.model_service.RUNTIME_CONFIG_PATH', self.config):
            self.assertIsNone(read_runtime_selection())

    def test_valid_selection_can_be_reused_by_activation_script(self):
        value = self.selection()
        self.assertEqual(read_runtime_selection(self.config, docker=self.docker), value)
        self.assertEqual(self.docker.calls, [('image', 'inspect', IMAGE)])
        validated = validate_runtime_image(self.docker, IMAGE)
        self.assertEqual(validated['Id'], IMAGE)
        self.assertNotIn('private-do-not-copy', json.dumps(validated))

    def test_malformed_or_ambiguous_selection_never_falls_back(self):
        for value in ('not JSON', 'null', '[]', '{}',
                      json.dumps({'schema': 'other', 'image_id': IMAGE}),
                      json.dumps({'schema': RUNTIME_SCHEMA, 'image_id': IMAGE, 'command': 'private'}),
                      json.dumps({'schema': RUNTIME_SCHEMA, 'image_id': IMAGE_FALLBACK}),
                      json.dumps({'schema': RUNTIME_SCHEMA, 'image_id': 'sha256:123'}),
                      json.dumps({'schema': RUNTIME_SCHEMA, 'image_id': None})):
            with self.subTest(value=value):
                self.config.write_text(value)
                with self.assertRaises(RuntimeError):
                    read_runtime_selection(self.config, docker=self.docker)
        self.assertEqual(self.docker.calls, [])

    def test_oversized_and_nonregular_selections_are_rejected_without_opening_them(self):
        self.config.write_bytes(b' ' * 8193)
        with self.assertRaisesRegex(RuntimeError, '8 KiB'):
            read_runtime_selection(self.config)
        self.config.unlink()
        self.config.mkdir()
        with self.assertRaisesRegex(RuntimeError, 'regular JSON'):
            read_runtime_selection(self.config)
        self.config.rmdir()
        os.mkfifo(str(self.config))
        with self.assertRaisesRegex(RuntimeError, 'regular JSON'):
            read_runtime_selection(self.config)

    def test_symlink_and_broken_symlink_are_not_treated_as_absent(self):
        target = self.root / 'selection.json'
        target.write_text(json.dumps({'schema': RUNTIME_SCHEMA, 'image_id': IMAGE}))
        self.config.symlink_to(target)
        with self.assertRaisesRegex(RuntimeError, 'ordinary file'):
            read_runtime_selection(self.config)
        target.unlink()
        with self.assertRaisesRegex(RuntimeError, 'ordinary file'):
            read_runtime_selection(self.config)

    def test_symlink_config_directory_is_rejected(self):
        self.config.parent.rmdir()
        external = self.root / 'external'
        external.mkdir()
        self.config.parent.symlink_to(external, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, 'ordinary file'):
            read_runtime_selection(self.config)

    def test_selected_image_must_match_immutable_id_architecture_and_all_labels(self):
        base = copy.deepcopy(self.docker.image)
        invalid = [dict(base, Architecture='amd64'), dict(base, Os='windows'),
                   dict(base, Id='sha256:' + '8' * 64), dict(base, Config={})]
        for key in RUNTIME_LABELS:
            info = copy.deepcopy(base)
            info['Config']['Labels'][key] = 'incorrect'
            invalid.append(info)
        for info in invalid:
            with self.subTest(info=info):
                self.docker.image = info
                with self.assertRaises(RuntimeError):
                    validate_runtime_image(self.docker, IMAGE)
        self.assertTrue(all(call[:2] == ('image', 'inspect') for call in self.docker.calls))

    def test_selected_image_without_original_uses_existing_readonly_weights(self):
        receipt = {}
        args = create_args(None, 'd' * 32, docker=self.docker,
                           source_receipt=receipt, selected_image_id=IMAGE)
        self.assertEqual(args[-len(MODEL_ARGS)-1], IMAGE)
        self.assertEqual(self.docker.calls, [('image', 'inspect', IMAGE)])
        self.assertEqual(args[args.index('--pull')+1], 'never')
        self.assertEqual(args[args.index('--mount')+1],
                         'type=bind,src=%s,dst=/models,readonly' % self.weights)
        self.assertEqual(receipt['model_source'], 'selected_local_image_and_weights')
        self.assertEqual(receipt['runtime_selection']['image_id'], IMAGE)
        self.assertNotIn(IMAGE_FALLBACK, args)
        self.assertNotIn('PASSWORD=private-do-not-copy', args)

    def test_selected_image_with_stopped_original_preserves_existing_mounts_and_gpu_settings(self):
        old = original()
        before = copy.deepcopy(old)
        receipt = {}
        args = create_args(old, 'd' * 32, docker=self.docker,
                           source_receipt=receipt, selected_image_id=IMAGE)
        self.assertEqual(args[-len(MODEL_ARGS)-1], IMAGE)
        self.assertNotIn(old['Image'], args)
        self.assertEqual(args[args.index('--volumes-from')+1], ORIGINAL_ID + ':ro')
        self.assertEqual(args[args.index('--user')+1], old['Config']['User'])
        self.assertEqual(args[args.index('--runtime')+1], 'nvidia')
        self.assertIn('NVIDIA_VISIBLE_DEVICES=all', args)
        self.assertEqual(old, before)
        self.assertEqual(receipt['model_source'], 'selected_image_existing_container')
        self.assertEqual(receipt['image_id'], IMAGE)

    def test_running_or_restarting_original_cannot_be_overridden(self):
        for state in ({'Running': True, 'Restarting': False}, {'Running': False, 'Restarting': True}):
            old = original()
            old['State'] = state
            with self.subTest(state=state), self.assertRaisesRegex(RuntimeError, 'already be stopped'):
                create_args(old, 'd' * 32, docker=self.docker, selected_image_id=IMAGE)
        self.assertEqual(self.docker.calls, [])

    def test_invalid_explicit_selection_fails_before_retiring_previous_helper(self):
        self.selection()
        self.docker.image['Config']['Labels'] = {}
        supervisor = self.supervisor()
        supervisor.path.write_text('{"preserve_previous_record":true}')
        before = supervisor.path.read_bytes()
        with patch.object(supervisor, '_retire_previous') as retire:
            with self.assertRaisesRegex(RuntimeError, 'required version'):
                supervisor.start()
        retire.assert_not_called()
        self.assertEqual(supervisor.path.read_bytes(), before)
        self.assertEqual(self.docker.calls, [('image', 'inspect', IMAGE)])

    def test_defaults_keep_original_or_fallback_without_requiring_new_labels(self):
        args = create_args(original(), 'd' * 32, docker=self.docker)
        self.assertEqual(args[-len(MODEL_ARGS)-1], original()['Image'])
        self.assertEqual(self.docker.calls, [])
        self.docker.image['Config']['Labels'] = {}
        receipt = {}
        args = create_args(None, 'd' * 32, docker=self.docker, source_receipt=receipt)
        self.assertEqual(args[-len(MODEL_ARGS)-1], IMAGE)
        self.assertEqual(self.docker.calls, [('image', 'inspect', IMAGE_FALLBACK)])
        self.assertEqual(receipt['model_source'], 'local_image_and_weights')

    def test_valid_labels_do_not_bypass_observed_flash_attention_readiness(self):
        self.selection()
        self.docker.logs = ('offloaded 37/37 layers to GPU\nclip_ctx: CLIP using CUDA0 backend\n'
                            'warmup: flash attention is disabled')
        supervisor = self.supervisor()
        reached_ready = []
        with self.assertRaisesRegex(RuntimeError, 'Vision acceleration profile unavailable'):
            supervisor.start(ready_callback=lambda _: reached_ready.append(True))
        self.assertEqual(reached_ready, [])
        self.assertFalse(self.docker.current['State']['Running'])
        self.assertFalse(supervisor.record['attention_evidence']['verified'])
        self.assertEqual(supervisor.record['image_id'], IMAGE)
        self.assertTrue(supervisor.record['stop_confirmed'])

    def test_selected_image_full_lifecycle_records_selection_and_uses_existing_guards(self):
        self.selection()
        self.docker.original = None
        supervisor = self.supervisor()
        result = supervisor.start(ready_callback=lambda instance: instance.stop_threads.set())
        self.assertEqual(result['runtime_selection'], {'schema': RUNTIME_SCHEMA, 'image_id': IMAGE})
        self.assertEqual(result['runtime_image_labels'], RUNTIME_LABELS)
        self.assertTrue(result['runtime_profile_verified'])
        self.assertTrue(result['attention_evidence']['verified'])
        self.assertTrue(result['stop_confirmed'])


if __name__ == '__main__':
    unittest.main()
