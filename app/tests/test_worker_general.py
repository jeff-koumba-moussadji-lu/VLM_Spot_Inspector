"""Worker integration tests. Model outputs below are synthetic transport fixtures."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mission_inspection.store import Store
from mission_inspection.util import atomic_json, lock, read_json
from mission_inspection.worker import (ConfigurationError, prepare, print_result,
    resume_configuration_jobs, select_reader, work)

PNG = (Path(__file__).parents[1] / 'examples/transport_fixture.png').read_bytes()


class GeneralWorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / 'spool', disk_reserve=0)
        self.source = self.root / 'reader'
        (self.source / 'config').mkdir(parents=True)
        atomic_json(self.source / 'config/runtime.json', {
            'existing_vlm': {'url': 'http://127.0.0.1:8080/v1'},
            'general_reader': {'ocr': 'off'}})

    def tearDown(self):
        self.tmp.cleanup()

    def enqueue(self, key='photo', mode='replay', **metadata):
        ident, _ = self.store.enqueue(key, PNG, dict(action_name='Photo action', **metadata), mode)
        return ident

    def arguments(self, **changes):
        args = dict(enable_inference=True, reader='auto', strategy='fast', legacy_root=str(self.source),
                    bindings=None, allow_live=False, limit=1, watch=False, timeout=240,
                    service_id='current-worker')
        args.update(changes)
        return SimpleNamespace(**args)

    def test_general_prepare_does_not_copy_unrelated_registry(self):
        atomic_json(self.source / 'config/assets.json', {'assets': [{'element_id': 'unrelated'}]})
        atomic_json(self.source / 'config/profiles.json', {'unrelated': {'expected_value': 999}})
        ident = self.enqueue()
        job = self.store.claim(['replay'])
        folder = self.root / 'attempt'
        folder.mkdir()
        prepare(self.store, job, self.source, {}, folder, 'hybrid', reader='general')
        request = read_json(folder / 'request.json')
        self.assertEqual(request['reader'], 'general')
        self.assertIsNone(request['capture']['element_id'])
        self.assertEqual(request['capture']['physical_asset_identity'], 'unverified')
        self.assertFalse((folder / 'workspace/config/assets.json').exists())
        self.assertFalse((folder / 'workspace/config/profiles.json').exists())
        self.assertEqual((folder / 'workspace' / request['capture']['image']).read_bytes(), PNG)
        provenance = read_json(folder / 'provenance.json')
        self.assertEqual(provenance['identity_scope'], 'source_capture')
        self.assertEqual(provenance['legacy_code_sha256'], {})
        self.assertFalse(provenance['labels_used'])

    def test_auto_live_fallback_does_not_guess_element(self):
        job = {'mode': 'live', 'metadata': {'provenance': 'live_daq_store', 'action_name': 'Photo action',
                                           'channel': 'ptz', 'group_name': 'mission-run'}}
        self.assertEqual(select_reader(job, {}, 'auto'), 'general')
        binding = dict(action_name='Photo action', channel='ptz', group_name='mission-run',
                       approved=True, approved_by='Operator', element_id='asset')
        self.assertEqual(select_reader(job, {'bindings': [binding]}, 'auto'), 'legacy')
        with self.assertRaises(ConfigurationError):
            select_reader(job, {'bindings': [binding, binding]}, 'auto')
        binding.pop('group_name')
        self.assertEqual(select_reader(job, {'bindings': [binding]}, 'auto'), 'general')
        binding['globally_unique_action'] = True
        self.assertEqual(select_reader(job, {'bindings': [binding]}, 'auto'), 'legacy')

    def test_bad_commissioned_asset_does_not_fall_back(self):
        atomic_json(self.source / 'config/assets.json', {'assets': []})
        ident = self.enqueue(element_id='assigned-but-missing')
        job = self.store.claim(['replay'])
        folder = self.root / 'attempt'
        folder.mkdir()
        with self.assertRaises(ConfigurationError):
            prepare(self.store, job, self.source, {}, folder, 'hybrid', reader='auto')
        self.assertFalse((folder / 'request.json').exists())

    def test_general_result_preserves_fields_annotation_and_current_service(self):
        ident = self.enqueue()
        expected_fields = [dict(field_id='temperature', label='Temperature', candidate_value=12.3,
                                value=None, unit='C', status='needs_review')]

        def child(folder, **kwargs):
            self.assertEqual(read_json(folder / 'request.json')['reader'], 'general')
            output = folder / 'workspace/output/result.png'
            output.parent.mkdir()
            output.write_bytes(PNG)
            return {'ok': True, 'worker_wall_seconds': 1.2, 'result': {
                'status': 'needs_review', 'readings': expected_fields,
                'marks_status': 'unavailable', 'annotation_status': 'available',
                'marked_image': 'output/result.png'}}

        with patch('mission_inspection.worker.memory', return_value={'MemAvailable': 4 * 1024**3}), \
             patch('mission_inspection.worker.model_idle') as health, \
             patch('mission_inspection.worker.run_child', side_effect=child):
            work(self.store, self.arguments())
        health.assert_called_once()  # general requires the model even with fast legacy strategy
        job = self.store.job(ident)
        self.assertEqual(job['state'], 'done')
        row = job['result']['result']
        self.assertEqual(row['readings'], expected_fields)
        self.assertTrue((self.store.root / row['marked_image_path']).is_file())
        self.assertEqual(row['marks_status'], 'unavailable')
        status = self.store.get('worker_status')
        self.assertEqual(status['state'], 'idle')
        self.assertEqual(status['service_id'], 'current-worker')
        self.assertGreater(status['last_poll'], 0)
        self.assertFalse(status['failed'])

    def test_annotation_cannot_point_at_original(self):
        ident = self.enqueue()
        answer = {'ok': True, 'worker_wall_seconds': 1, 'result': {
            'status': 'needs_review', 'marked_image': 'incoming/' + ident + '.png'}}
        with patch('mission_inspection.worker.memory', return_value={'MemAvailable': 4 * 1024**3}), \
             patch('mission_inspection.worker.model_idle'), \
             patch('mission_inspection.worker.run_child', return_value=answer):
            with self.assertRaises(RuntimeError):
                work(self.store, self.arguments())
        self.assertEqual(self.store.job(ident)['state'], 'blocked')
        self.assertEqual(self.store.get('worker_status')['state'], 'halted')

    def test_resume_only_explicit_pre_request_markers(self):
        blocked = []
        for key in ('config', 'uncertain', 'wrong-attempt', 'old-unmarked'):
            ident = self.enqueue(key)
            job = self.store.claim(['replay'])
            self.store.finish(ident, 'blocked', error='configuration missing')
            blocked.append(ident)
            if key != 'old-unmarked':
                self.store.set('configuration_blocked:' + ident, {
                    'attempt': job['attempts'] + (1 if key == 'wrong-attempt' else 0),
                    'error': 'configuration missing', 'inference_submitted': key == 'uncertain'})
        with lock(self.store.root / 'worker.lock'):
            resumed = resume_configuration_jobs(self.store)
        self.assertEqual(resumed, [blocked[0]])
        self.assertEqual(self.store.job(blocked[0])['state'], 'queued')
        self.assertTrue(all(self.store.job(ident)['state'] == 'blocked' for ident in blocked[1:]))

    def test_field_results_are_printed_individually(self):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            print_result({'id': 'capture', 'metadata': {'action_name': 'Panel'}}, {
                'worker_wall_seconds': 2, 'result': {'status': 'needs_review', 'readings': [
                    {'label': 'Speed', 'candidate_value': 111, 'unit': 'rpm', 'status': 'needs_review'},
                    {'label': 'Current', 'candidate_value': 4.2, 'unit': 'A', 'status': 'needs_review'}]}})
        self.assertIn('Speed=111 rpm', stream.getvalue())
        self.assertIn('Current=4.2 A', stream.getvalue())


if __name__ == '__main__':
    unittest.main()
