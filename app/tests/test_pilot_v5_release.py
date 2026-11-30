"""Cross-component generation and recovery contracts for the unattended release."""
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mission_inspection.store import Store
from mission_inspection.util import atomic_json
from mission_inspection.worker import pinned_model, run_child, work


class WorkerGenerationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / 'reader'
        atomic_json(self.source / 'config/runtime.json', {})
        self.store = Store(self.root / 'spool', disk_reserve=0)
        self.ident, _ = self.store.enqueue('captured-original', b'\xff\xd8\xfftest-pixels', {}, 'replay')
        self.args = SimpleNamespace(enable_inference=True, strategy='hybrid', timeout=240,
            reader='general', legacy_root=str(self.source), bindings=None, allow_live=False,
            watch=False, limit=1, model_state_root=str(self.root / 'model'), expected_model_run='a' * 32)

    def test_replaced_model_before_claim_leaves_capture_queued(self):
        with patch('mission_inspection.worker.memory', return_value={'MemAvailable': 8 * 1024 ** 3}), \
             patch('mission_inspection.worker.pinned_model', return_value=False), \
             patch('mission_inspection.worker.model_idle') as idle, \
             patch('mission_inspection.worker.run_child') as child:
            work(self.store, self.args)
        idle.assert_not_called()
        child.assert_not_called()
        self.assertEqual(self.store.job(self.ident)['state'], 'queued')
        self.assertEqual(self.store.job(self.ident)['attempts'], 0)
        self.assertEqual(self.store.get('worker_status')['state'], 'paused_model_generation')
        self.assertIsNone(self.store.get('worker_halt'))

    def test_model_replacement_after_preparation_blocks_without_submitting(self):
        with patch('mission_inspection.worker.memory', return_value={'MemAvailable': 8 * 1024 ** 3}), \
             patch('mission_inspection.worker.pinned_model', side_effect=[True, False]), \
             patch('mission_inspection.worker.model_idle', return_value={}), \
             patch('mission_inspection.worker.run_child') as child:
            with self.assertRaises(RuntimeError):
                work(self.store, self.args)
        child.assert_not_called()
        job = self.store.job(self.ident)
        self.assertEqual(job['state'], 'blocked')
        self.assertFalse(job['result']['child_started'])
        self.assertFalse(job['result']['model_generation_verified'])
        self.assertIsNotNone(self.store.get('worker_halt'))

    def test_model_replacement_during_return_cannot_be_recorded_as_success(self):
        returned = {'ok': True, 'worker_wall_seconds': .1,
                    'result': {'status': 'needs_review', 'candidate_value': 12.3}}
        with patch('mission_inspection.worker.memory', return_value={'MemAvailable': 8 * 1024 ** 3}), \
             patch('mission_inspection.worker.pinned_model', side_effect=[True, True, False]), \
             patch('mission_inspection.worker.model_idle', return_value={}), \
             patch('mission_inspection.worker.run_child', return_value=returned) as child:
            with self.assertRaises(RuntimeError):
                work(self.store, self.args)
        self.assertTrue(callable(child.call_args.kwargs['model_guard']))
        job = self.store.job(self.ident)
        self.assertEqual(job['state'], 'blocked')
        self.assertFalse(job['result']['ok'])
        self.assertEqual(job['result']['result']['candidate_value'], 12.3)
        self.assertFalse(job['result']['model_generation_verified'])
        self.assertEqual(job['result']['pinned_model_run_id'], 'a' * 32)
        self.assertIsNotNone(self.store.get('worker_halt'))
        self.assertEqual(self.store.publication_jobs(), [])

    def test_cheap_guard_requires_root_process_and_fresh_same_generation(self):
        record = {'run_id': 'a' * 32, 'state': 'ready', 'controller': {'pid': 42},
                  'last_check_at_epoch': time.time()}
        with patch('mission_inspection.model_service._trusted_record', return_value=record), \
             patch('mission_inspection.model_service.foreground_owned', return_value=True), \
             patch('mission_inspection.model_service.foreground_readiness') as http_check:
            self.assertTrue(pinned_model(self.args, lightweight=True))
            http_check.assert_not_called()
            record['run_id'] = 'b' * 32
            self.assertFalse(pinned_model(self.args, lightweight=True))
            record['run_id'] = 'a' * 32
            record['last_check_at_epoch'] = time.time() - 1000
            self.assertFalse(pinned_model(self.args, lightweight=True))

    def test_cheap_guard_rejects_unowned_root_record(self):
        record = {'run_id': 'a' * 32, 'state': 'ready', 'controller': {'pid': 42},
                  'last_check_at_epoch': time.time()}
        with patch('mission_inspection.model_service._trusted_record', return_value=record), \
             patch('mission_inspection.model_service.foreground_owned', return_value=False):
            self.assertFalse(pinned_model(self.args, lightweight=True))

    def test_generation_guard_stops_real_child_and_reports_unconfirmed_server_cancellation(self):
        attempt = self.root / 'active-child'
        attempt.mkdir()
        original_popen = subprocess.Popen
        children = []
        def launch_fixture(arguments, **options):
            # Exercise real process-group cleanup without contacting a model.
            process = original_popen([sys.executable, '-c', 'import time; time.sleep(30)'], **options)
            children.append(process)
            return process
        try:
            with patch('mission_inspection.worker.subprocess.Popen', side_effect=launch_fixture):
                with self.assertRaisesRegex(RuntimeError, 'server cancellation UNCONFIRMED'):
                    run_child(attempt, sampler=lambda: {'MemAvailable': 8 * 1024 ** 3},
                              model_guard=lambda: False)
            self.assertEqual(len(children), 1)
            self.assertIsNotNone(children[0].poll())
            self.assertNotEqual(children[0].returncode, 0)
        finally:
            for process in children:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)


if __name__ == '__main__':
    unittest.main()
