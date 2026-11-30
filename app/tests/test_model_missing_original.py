"""Local-image fallback regressions with fake Docker. No container is launched."""
import copy
import json
import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mission_inspection.model_service import (
    IMAGE_FALLBACK, MODEL_ARGS, NAME, ORIGINAL, OWNER_KEY, WEIGHT_FILES,
    Supervisor, create_args, local_model_source,
)

CID = 'a' * 64
IMAGE_ID = 'sha256:' + '9' * 64


class LocalDocker:
    def __init__(self):
        self.calls = []
        self.current = None
        self.original = None
        self.image = {'Id': IMAGE_ID, 'Os': 'linux', 'Architecture': 'arm64',
                      'Config': {'Env': ['PRIVATE_TOKEN=not-transferred'], 'User': 'root'}}

    def call(self, *args, **kwargs):
        self.calls.append(args)
        if args[:2] == ('image', 'inspect'):
            return SimpleNamespace(stdout=json.dumps([self.image]), returncode=0)
        if args[0] == 'create':
            label = args[args.index('--label') + 1]
            key, value = label.split('=', 1)
            self.current = {'Id': CID, 'Name': '/' + NAME, 'State': {'Running': False},
                            'Config': {'Labels': {key: value}}}
            return SimpleNamespace(stdout=CID, returncode=0)
        if args[0] == 'start':
            self.current['State']['Running'] = True
        elif args[0] == 'stop':
            self.current['State']['Running'] = False
        elif args[0] == 'logs':
            return SimpleNamespace(stdout=('offloaded 37/37 layers to GPU\n'
                                           'clip_ctx: CLIP using CUDA0 backend\n'
                                           'warmup: flash attention is enabled'), returncode=0)
        return SimpleNamespace(stdout='', returncode=0)

    def inspect(self, target, missing_ok=False):
        if target == ORIGINAL:
            if self.original is None and not missing_ok:
                raise RuntimeError('Missing original')
            return copy.deepcopy(self.original)
        if self.current and target in (NAME, CID):
            return copy.deepcopy(self.current)
        if missing_ok:
            return None
        raise RuntimeError('No such container')

    def renew(self):
        pass


class MissingOriginalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.weights = self.root / 'models'
        self.weights.mkdir()
        for filename in WEIGHT_FILES:
            (self.weights / filename).write_bytes(b'GGUF' + struct.pack('<I', 3) + b'\0' * 24)
        self.patcher = patch('mission_inspection.model_service.WEIGHTS_FALLBACK', str(self.weights))
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.docker = LocalDocker()

    def supervisor(self):
        return Supervisor(self.root / 'data', docker=self.docker,
                          sampler=lambda: {'MemAvailable': 4 * 1024 ** 3},
                          getter=lambda path: {'status': 'ok'} if path == '/health' else [{'is_processing': False, 'n_ctx': 2048}],
                          check_port=lambda: None)

    def test_fallback_uses_verified_immutable_image_readonly_weights_and_current_groups(self):
        receipt = {}
        with patch('mission_inspection.model_service.os.getuid', return_value=1000), \
             patch('mission_inspection.model_service.os.getgid', return_value=1000), \
             patch('mission_inspection.model_service.os.getgroups', return_value=[44, 1000, 44, 109]):
            command = create_args(None, 'e' * 32, docker=self.docker, source_receipt=receipt)
        self.assertEqual(self.docker.calls, [('image', 'inspect', IMAGE_FALLBACK)])
        self.assertEqual(command[-len(MODEL_ARGS)-1], IMAGE_ID)
        self.assertNotIn(IMAGE_FALLBACK, command)
        self.assertEqual(command[command.index('--pull')+1], 'never')
        self.assertEqual(command[command.index('--user')+1], '1000:1000')
        self.assertEqual(command[command.index('--runtime')+1], 'nvidia')
        self.assertEqual(command[command.index('--mount')+1],
                         'type=bind,src=%s,dst=/models,readonly' % self.weights)
        groups = [command[i+1] for i, value in enumerate(command) if value == '--group-add']
        self.assertEqual(groups, ['44', '109', '1000'])
        self.assertNotIn('--privileged', command)
        self.assertNotIn('--device', command)
        self.assertNotIn('PRIVATE_TOKEN=not-transferred', command)
        self.assertIsNone(receipt['original_container_id'])
        self.assertEqual(receipt['model_source'], 'local_image_and_weights')
        self.assertEqual(len(receipt['weights_validation']), 2)

    def test_missing_weight_fails_before_any_container_mutation(self):
        (self.weights / WEIGHT_FILES[1]).unlink()
        with self.assertRaisesRegex(RuntimeError, WEIGHT_FILES[1]):
            create_args(None, 'e' * 32, docker=self.docker)
        self.assertEqual(self.docker.calls, [])

    def test_empty_and_invalid_magic_or_version_weights_are_rejected(self):
        for invalid in (b'', b'not-a-gguf-file' * 4, b'GGUF' + struct.pack('<I', 90) + b'\0' * 24):
            with self.subTest(data=invalid):
                (self.weights / WEIGHT_FILES[0]).write_bytes(invalid)
                with self.assertRaises(RuntimeError):
                    local_model_source(self.docker)
        self.assertEqual(self.docker.calls, [])

    def test_unreadable_weight_fails_before_create(self):
        with patch('mission_inspection.model_service.os.access', return_value=False):
            with self.assertRaisesRegex(RuntimeError, 'unreadable'):
                local_model_source(self.docker)
        self.assertEqual(self.docker.calls, [])

    def test_external_symlink_is_rejected(self):
        external = self.root / 'outside.gguf'
        target = self.weights / WEIGHT_FILES[0]
        target.rename(external)
        target.symlink_to(external)
        with self.assertRaisesRegex(RuntimeError, 'inside the model directory'):
            local_model_source(self.docker)

    def test_image_must_be_linux_arm64_and_have_full_immutable_id(self):
        for changes in ({'Architecture': 'amd64'}, {'Os': 'windows'}, {'Architecture': None}, {'Id': '9c81a3d56be9'}):
            with self.subTest(changes=changes):
                self.docker.image = {'Id': IMAGE_ID, 'Os': 'linux', 'Architecture': 'arm64'}
                self.docker.image.update(changes)
                with self.assertRaises(RuntimeError):
                    create_args(None, 'e' * 32, docker=self.docker)
        self.assertFalse(any(c[0] == 'create' for c in self.docker.calls))

    def test_missing_original_full_lifecycle_preserves_existing_guard_and_cleanup(self):
        sup = self.supervisor()
        def ready(instance):
            self.assertTrue(instance.record['gpu_layer_offload_verified'])
            self.assertEqual(instance.record['image_id'], IMAGE_ID)
            self.assertEqual(instance.record['model_source'], 'local_image_and_weights')
            # Repeated checks must tolerate the absent old container.
            instance.check()
            instance.stop_threads.set()
        result = sup.start(ready_callback=ready)
        self.assertTrue(result['stop_confirmed'])
        self.assertEqual(result['state'], 'stopped')
        self.assertEqual([c for c in self.docker.calls if c[0] == 'stop'], [('stop', '-t', '5', CID)])

    def test_original_appearing_running_stops_only_owned_fallback(self):
        sup = self.supervisor()
        def ready(instance):
            self.docker.original = {'State': {'Running': True, 'Restarting': False}}
            instance.check()
        with self.assertRaisesRegex(RuntimeError, 'Original model became active'):
            sup.start(ready_callback=ready)
        self.assertFalse(self.docker.current['State']['Running'])
        self.assertTrue(self.docker.original['State']['Running'])
        self.assertEqual([c for c in self.docker.calls if c[0] == 'stop'], [('stop', '-t', '5', CID)])

    def test_inspection_permission_error_never_becomes_missing_original(self):
        sup = self.supervisor()
        with patch.object(self.docker, 'inspect', side_effect=RuntimeError('Docker permission denied')):
            with self.assertRaisesRegex(RuntimeError, 'permission denied'):
                sup.start()
        self.assertEqual(self.docker.calls, [])


if __name__ == '__main__':
    unittest.main()
