"""Ownership and lifecycle tests with fake Docker; never launches a container."""
import copy
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as N

from mission_inspection.model_service import (
    MIN_AVAILABLE, NAME, ORIGINAL, OWNER_KEY, Supervisor, create_args,
    gpu_proof, idle_slots, stop_owned, stop_model)
from mission_inspection.util import read_json, atomic_json

CID = 'a' * 64
ORIGINAL_ID = 'b' * 64


def original(running=False):
    return {'Id': ORIGINAL_ID, 'Image': 'sha256:' + 'c' * 64, 'Name': '/' + ORIGINAL,
            'State': {'Running': running, 'Restarting': False},
            'Config': {'User': '1000:1000', 'Env': ['NVIDIA_VISIBLE_DEVICES=all', 'PASSWORD=secret']},
            'Mounts': [{'Destination': '/models', 'Source': '/data/inspection/models'}],
            'HostConfig': {'Runtime': 'nvidia', 'GroupAdd': ['44']}}


class FakeDocker:
    def __init__(self, running=False, logs=('offloaded 37/37 layers to GPU\n'
                                          'clip_ctx: CLIP using CUDA0 backend\n'
                                          'warmup: flash attention is enabled'), fail_create=False):
        self.original = original(running)
        self.current = None
        self.calls = []
        self.logs = logs
        self.fail_create = fail_create
        self.renewals = 0

    def inspect(self, target, missing_ok=False):
        if target in (ORIGINAL, ORIGINAL_ID):
            return copy.deepcopy(self.original)
        if self.current and target in (NAME, self.current['Id']):
            return copy.deepcopy(self.current)
        if missing_ok:
            return None
        raise RuntimeError('Missing fake container')

    def call(self, *args, **kwargs):
        self.calls.append(args)
        if args[0] == 'create':
            label = args[args.index('--label') + 1]
            key, value = label.split('=', 1)
            self.current = {'Id': CID, 'Name': '/' + NAME, 'State': {'Running': False},
                            'Config': {'Labels': {key: value}}}
            if self.fail_create:
                raise subprocess.TimeoutExpired('fake create', 40)
            return N(stdout=CID, returncode=0)
        if args[0] == 'start':
            self.current['State']['Running'] = True
        elif args[0] == 'stop':
            self.current['State']['Running'] = False
        elif args[0] == 'rm':
            self.current = None
        elif args[0] == 'logs':
            return N(stdout=self.logs, returncode=0)
        return N(stdout='', returncode=0)

    def renew(self):
        self.renewals += 1


class ModelServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def supervisor(self, docker=None, **kwargs):
        return Supervisor(self.tmp.name, docker=docker or FakeDocker(),
                          sampler=kwargs.pop('sampler', lambda: {'MemAvailable': 4 * 1024 ** 3}),
                          getter=kwargs.pop('getter', lambda path: {'status': 'ok'} if path == '/health'
                                           else [{'is_processing': False, 'n_ctx': 2048}]),
                          check_port=kwargs.pop('check_port', lambda: None), **kwargs)

    def test_profile_has_no_download_or_copied_credentials(self):
        args = create_args(original(), 'd' * 32)
        self.assertIn('--pull', args)
        self.assertEqual(args[args.index('--pull') + 1], 'never')
        self.assertEqual(args[args.index('--restart') + 1], 'no')
        self.assertEqual(args[args.index('--volumes-from') + 1], ORIGINAL_ID + ':ro')
        self.assertEqual(args[args.index('--ctx-size') + 1], '2048')
        self.assertEqual(args[args.index('--image-max-tokens') + 1], '1024')
        self.assertNotIn('PASSWORD=secret', args)
        self.assertIn('NVIDIA_VISIBLE_DEVICES=all', args)

    def test_running_original_is_never_stopped(self):
        docker = FakeDocker(running=True)
        with self.assertRaises(RuntimeError):
            self.supervisor(docker).start()
        self.assertEqual(docker.calls, [])

    def test_occupied_port_prevents_create_and_stop(self):
        docker = FakeDocker()
        def occupied():
            raise RuntimeError('occupied')
        with self.assertRaises(RuntimeError):
            self.supervisor(docker, check_port=occupied).start()
        self.assertEqual(docker.calls, [])

    def test_ready_foreground_lifetime_stops_owned_on_exit(self):
        docker = FakeDocker()
        supervisor = self.supervisor(docker)
        def exit_after_ready(instance):
            self.assertEqual(read_json(instance.path)['state'], 'ready')
            self.assertTrue(read_json(instance.path)['gpu_layer_offload_verified'])
            instance.stop_threads.set()
        final = supervisor.start(ready_callback=exit_after_ready)
        self.assertTrue(final['stop_confirmed'])
        self.assertEqual(final['state'], 'stopped')
        stops = [x for x in docker.calls if x[0] == 'stop']
        self.assertEqual(stops, [('stop', '-t', '5', CID)])
        self.assertFalse(docker.original['State']['Running'])

    def test_current_startup_requires_positive_offload(self):
        docker = FakeDocker(logs='CPU only model loaded')
        with self.assertRaisesRegex(RuntimeError, 'GPU layer offload'):
            self.supervisor(docker).start()
        self.assertFalse(docker.current['State']['Running'])

    def test_last_zero_offload_does_not_pass(self):
        self.assertFalse(gpu_proof('offloaded 37/37 layers to GPU\noffloaded 0/37 layers to GPU'))
        self.assertTrue(gpu_proof('offloaded 37/37 layers to GPU'))

    def test_idle_requires_explicit_false_for_every_slot(self):
        self.assertFalse(idle_slots([]))
        self.assertFalse(idle_slots([{}]))
        self.assertFalse(idle_slots([{'is_processing': True}]))
        self.assertTrue(idle_slots([{'is_processing': False}]))

    def test_readiness_timeout_stops_only_owned(self):
        docker = FakeDocker()
        ticks = iter(range(1000))
        supervisor = self.supervisor(docker, clock=lambda: next(ticks), waiter=lambda _: None,
                                     getter=lambda _: {'status': 'loading'})
        with self.assertRaisesRegex(RuntimeError, 'startup deadline'):
            supervisor.start(startup_timeout=2)
        self.assertFalse(docker.current['State']['Running'])

    def test_create_timeout_recovers_owned_container_by_label(self):
        docker = FakeDocker(fail_create=True)
        supervisor = self.supervisor(docker)
        with self.assertRaises(subprocess.TimeoutExpired):
            supervisor.start()
        receipt = read_json(supervisor.path)
        self.assertEqual(receipt['container_id'], CID)
        self.assertTrue(receipt['stop_confirmed'])

    def test_memory_guard_persists_after_ready(self):
        docker = FakeDocker()
        memory = {'available': MIN_AVAILABLE + 1000000}
        supervisor = self.supervisor(docker, sampler=lambda: {'MemAvailable': memory['available']})
        def lower_after_ready(instance):
            memory['available'] = MIN_AVAILABLE - 1
            instance.guard_once()
            self.assertTrue(instance.guard_stop.is_set())
            self.assertFalse(docker.current['State']['Running'])
            instance.stop_threads.set()
        supervisor.start(ready_callback=lower_after_ready)
        self.assertTrue(read_json(supervisor.path)['guard_reasons'])

    def test_wrong_ownership_never_stops_container(self):
        docker = FakeDocker()
        docker.current = {'Id': CID, 'Name': '/' + NAME, 'State': {'Running': True},
                          'Config': {'Labels': {OWNER_KEY: 'other-run'}}}
        with self.assertRaises(RuntimeError):
            stop_owned(docker, {'container_id': CID, 'run_id': 'd' * 32})
        self.assertEqual(docker.calls, [])

    def test_existing_unknown_container_is_not_removed(self):
        docker = FakeDocker()
        docker.current = {'Id': CID, 'Name': '/' + NAME, 'State': {'Running': False}, 'Config': {}}
        with self.assertRaises(RuntimeError):
            self.supervisor(docker).start()
        self.assertFalse(any(x[0] in ('create', 'rm', 'stop') for x in docker.calls))

    def test_keyboard_interrupt_confirms_owned_stop(self):
        docker = FakeDocker()
        supervisor = self.supervisor(docker)
        def interrupt(_):
            raise KeyboardInterrupt('test terminal close')
        final = supervisor.start(ready_callback=interrupt)
        self.assertTrue(final['stop_confirmed'])
        self.assertFalse(docker.current['State']['Running'])

    def test_repeated_start_retires_only_previously_owned_stopped_helper(self):
        docker = FakeDocker()
        finish = lambda supervisor: supervisor.stop_threads.set()
        first = self.supervisor(docker).start(ready_callback=finish)
        second = self.supervisor(docker).start(ready_callback=finish)
        self.assertNotEqual(first['run_id'], second['run_id'])
        self.assertTrue((Path(self.tmp.name) / 'model' / ('retired-' + first['run_id'] + '.json')).exists())
        self.assertEqual([call for call in docker.calls if call[0] == 'rm'], [('rm', CID)])

    def test_original_restarted_does_not_get_stopped_by_supervisor(self):
        docker = FakeDocker()
        supervisor = self.supervisor(docker)
        def restart_original(instance):
            docker.original['State']['Running'] = True
            instance.check()
        with self.assertRaisesRegex(RuntimeError, 'Original model became active'):
            supervisor.start(ready_callback=restart_original)
        self.assertTrue(docker.original['State']['Running'])
        self.assertFalse(docker.current['State']['Running'])
        self.assertTrue(all(call[-1] == CID for call in docker.calls if call[0] == 'stop'))

    def test_stop_recovers_late_create_with_matching_label(self):
        docker = FakeDocker()
        docker.current = {'Id': CID, 'Name': '/' + NAME, 'State': {'Running': True},
                          'Config': {'Labels': {OWNER_KEY: 'd' * 32}}}
        path = Path(self.tmp.name) / 'model' / 'state.json'
        atomic_json(path, {'run_id': 'd' * 32, 'container_id': None})
        stop_model(self.tmp.name, docker)
        self.assertFalse(docker.current['State']['Running'])
        self.assertTrue(read_json(path)['stop_confirmed'])

    def test_stop_between_create_and_start_prevents_start(self):
        docker = FakeDocker()
        real_call = docker.call
        def call(*args, **kwargs):
            response = real_call(*args, **kwargs)
            if args[0] == 'create':
                stop_model(self.tmp.name, docker)
            return response
        docker.call = call
        with self.assertRaisesRegex(RuntimeError, 'Stop requested before'):
            self.supervisor(docker).start()
        self.assertFalse(any(call[0] == 'start' for call in docker.calls))
        self.assertFalse(docker.current['State']['Running'])

    def test_missing_run_label_and_receipt_never_count_as_owned(self):
        docker = FakeDocker()
        docker.current = {'Id': CID, 'Name': '/' + NAME, 'State': {'Running': True}, 'Config': {}}
        with self.assertRaises(RuntimeError):
            stop_owned(docker, {'container_id': CID})
        self.assertEqual(docker.calls, [])


if __name__ == '__main__':
    unittest.main()
