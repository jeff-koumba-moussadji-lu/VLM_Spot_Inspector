import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from mission_inspection import single_image_trial as trial
from mission_inspection.store import Store
from mission_inspection.util import atomic_json
from mission_inspection.worker import ConfigurationError


class SingleImageTrialTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / 'spool', disk_reserve=0)
        self.source = self.root / 'reader'
        (self.source / 'config').mkdir(parents=True)
        (self.source / 'state').mkdir()
        atomic_json(self.source / 'config/runtime.json', {'existing_vlm': {'url': 'http://127.0.0.1:8080/v1'}})
        self.config = self.root / 'local.json'
        atomic_json(self.config, {'legacy_root': str(self.source), 'strategy': 'hybrid', 'timeout': 230})
        model = self.store.root / 'model'
        model.mkdir()
        atomic_json(model / 'background.json', {'background_id': 'a' * 32})
        self.model = {'run_id': 'b' * 32, 'runtime_profile_verified': True,
                      'gpu_layer_offload_verified': True,
                      'attention_evidence': {'verified': True, 'requested_mode': 'auto'}}
        atomic_json(model / 'state.json', self.model)
        self.halt = {'reason': 'previous uncertain cancellation'}
        self.store.set('worker_halt', self.halt)
        self.ready = patch.object(trial, 'readiness', return_value=True)
        self.idle = patch.object(trial, 'model_idle', return_value={'health': {'status': 'ok'},
            'slots': [{'id': 0, 'n_ctx': 2048, 'is_processing': False}]})
        self.ready_mock, self.idle_mock = self.ready.start(), self.idle.start()
        self.addCleanup(self.ready.stop)
        self.addCleanup(self.idle.stop)

    def image(self, key='queued', state='queued'):
        job, _ = self.store.enqueue(key, b'\xff\xd8\xff\xd9', {'action_name': 'capture'}, 'live')
        with self.store.connection() as db:
            db.execute('UPDATE jobs SET created=?,state=? WHERE id=?', (time.time() - 60, state, job))
        return job

    def finish_worker(self, store, args):
        job = store.claim(['live'], settle=5)
        store.set('worker_status', {'state': 'processing', 'job': job['id'], 'service_id': args.service_id})
        store.finish(job['id'], 'done', {'ok': True, 'result': {'status': 'needs_review'}})
        store.set('worker_status', {'state': 'idle', 'returned_this_session': 1, 'service_id': args.service_id})

    def test_owned_model_and_fresh_profile_required_before_circuit_reset(self):
        self.image()
        self.ready_mock.return_value = False
        with patch.object(trial, 'work') as work:
            with self.assertRaisesRegex(RuntimeError, 'background model readiness'):
                trial.run_trial(self.store, self.config)
            self.assertEqual(self.store.get('worker_halt'), self.halt)
            work.assert_not_called()
        self.ready_mock.return_value = True
        self.idle_mock.return_value['slots'] *= 4
        with self.assertRaisesRegex(RuntimeError, 'one idle slot'):
            trial.run_trial(self.store, self.config)
        self.assertEqual(self.store.get('worker_halt'), self.halt)

    def test_missing_attention_evidence_preserves_halt(self):
        self.image()
        self.model['attention_evidence']['verified'] = False
        atomic_json(self.store.root / 'model/state.json', self.model)
        with self.assertRaisesRegex(RuntimeError, 'vision-attention evidence'):
            trial.run_trial(self.store, self.config)
        self.assertEqual(self.store.get('worker_halt'), self.halt)
        self.idle_mock.assert_not_called()

    def test_empty_or_failed_only_queue_preserves_halt_and_never_retries(self):
        failed = self.image(state='blocked')
        with patch.object(trial, 'work') as work:
            with self.assertRaisesRegex(RuntimeError, 'No eligible saved image'):
                trial.run_trial(self.store, self.config)
            work.assert_not_called()
        self.assertEqual(self.store.get('worker_halt'), self.halt)
        self.assertEqual(self.store.job(failed)['state'], 'blocked')

    def test_trial_uses_config_and_one_normal_worker_without_retrying_failed_jobs(self):
        queued, failed = self.image(), self.image('failed', 'blocked')
        observed = []
        def work(store, args):
            observed.append(args)
            self.assertIsNone(store.get('worker_halt'))
            self.assertEqual(store.job(queued)['state'], 'queued')
            self.assertEqual(store.job(failed)['state'], 'blocked')
            self.finish_worker(store, args)
        with patch.object(trial, 'work', side_effect=work):
            self.assertEqual(trial.run_trial(self.store, self.config), 0)
        args = observed[0]
        self.assertEqual(args.legacy_root, str(self.source))
        self.assertEqual((args.reader, args.strategy, args.timeout), ('auto', 'hybrid', 230))
        self.assertEqual(args.limit, 1)
        self.assertFalse(args.watch)
        self.assertTrue(args.allow_live)
        self.assertTrue(args.enable_inference)
        self.assertFalse(args.resume_configuration)
        self.assertTrue(args.service_id.startswith('trial-'))
        self.assertEqual(self.store.job(failed)['attempts'], 0)

    def test_worker_return_without_result_is_failure(self):
        self.image()
        def paused(store, args):
            store.set('worker_status', {'state': 'paused', 'reason': 'Less than 2 GiB'})
        with patch.object(trial, 'work', side_effect=paused):
            with self.assertRaisesRegex(RuntimeError, 'did not complete one result'):
                trial.run_trial(self.store, self.config)

    def test_other_workers_completion_does_not_count_as_trial_success(self):
        self.image()
        def other_status(store, args):
            store.set('worker_status', {'state': 'idle', 'returned_this_session': 1, 'service_id': 'another-worker'})
        with patch.object(trial, 'work', side_effect=other_status):
            with self.assertRaisesRegex(RuntimeError, 'did not complete one result'):
                trial.run_trial(self.store, self.config)

    def test_real_worker_configuration_block_is_not_a_returned_image(self):
        job = self.image()
        with patch('mission_inspection.worker.memory', return_value={'MemAvailable': 8 * 1024 ** 3}), \
                patch('mission_inspection.worker.model_idle', return_value={'health': {'status': 'ok'}, 'slots': []}), \
                patch('mission_inspection.worker.prepare', side_effect=ConfigurationError('fixture missing binding')):
            self.assertEqual(trial.main(['--config', str(self.config), '--spool', str(self.store.root)]), 1)
        self.assertEqual(self.store.job(job)['state'], 'blocked')
        self.assertEqual(self.store.get('worker_status')['returned_this_session'], 0)
        self.assertIsNone(self.store.job(job)['result'])

    def test_config_error_and_wrong_endpoint_precede_reset(self):
        self.image()
        cfg = json.loads(self.config.read_text())
        cfg['timeout'] = 300
        atomic_json(self.config, cfg)
        with self.assertRaisesRegex(ValueError, 'at most 240'):
            trial.run_trial(self.store, self.config)
        self.assertEqual(self.store.get('worker_halt'), self.halt)
        cfg['timeout'] = 240
        atomic_json(self.config, cfg)
        atomic_json(self.source / 'config/runtime.json', {'existing_vlm': {'url': 'http://127.0.0.1:8081/v1'}})
        with self.assertRaisesRegex(ValueError, 'owned local model'):
            trial.run_trial(self.store, self.config)
        self.assertEqual(self.store.get('worker_halt'), self.halt)

    def test_new_interrupted_jobs_stay_blocked_and_are_not_retried(self):
        self.image()
        interrupted = self.image('interrupted', 'processing')
        def work(store, args):
            self.assertEqual(store.job(interrupted)['state'], 'blocked')
            self.finish_worker(store, args)
        with patch.object(trial, 'work', side_effect=work):
            trial.run_trial(self.store, self.config)
        self.assertEqual(self.store.job(interrupted)['attempts'], 0)


if __name__ == '__main__':
    unittest.main()
