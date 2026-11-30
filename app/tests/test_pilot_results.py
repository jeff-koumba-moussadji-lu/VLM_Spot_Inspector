"""Result contract regressions; synthetic images are not accuracy benchmarks."""
import datetime
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from mission_inspection import worker
from mission_inspection.general_reader import GeneralReader
from mission_inspection.result_status import line
from mission_inspection.store import Store
from mission_inspection.util import atomic_json, read_json


class PilotResultsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / 'spool', disk_reserve=0)
        self.source = self.root / 'reader'
        (self.source / 'config').mkdir(parents=True)
        atomic_json(self.source / 'config/runtime.json', {'general_reader': {'ocr': 'off'}})
        photo = self.root / 'photo.png'
        Image.new('RGB', (120, 80), 'white').save(photo)
        self.photo = photo.read_bytes()
        self.args = SimpleNamespace(enable_inference=True, reader='general', strategy='hybrid',
            legacy_root=str(self.source), bindings=None, allow_live=False, limit=1,
            watch=False, timeout=240, service_id='pilot-result-test')
        self.memory = patch.object(worker, 'memory', return_value={'MemAvailable': 8 * 1024 ** 3})
        self.health = patch.object(worker, 'model_idle', return_value={'health': {'status': 'ok'}})
        self.memory.start()
        self.health.start()
        self.addCleanup(self.memory.stop)
        self.addCleanup(self.health.stop)

    def enqueue(self, key='one', age=0):
        stamp = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=age)).isoformat()
        ident, _ = self.store.enqueue(key, self.photo, {'action_name': 'Inspection',
            'timestamp': stamp, 'timestamp_clock': 'local_utc', 'mission_context': {'waypoint': 'kept'}}, 'replay')
        if age:
            with self.store.connection() as db:
                db.execute('UPDATE jobs SET created=? WHERE id=?', (time.time() - age, ident))
        return ident

    @staticmethod
    def response():
        return {'ok': True, 'worker_wall_seconds': 2.0, 'result': {'status': 'needs_review',
            'value': None, 'candidate_value': 12.3, 'unit': None,
            'timings': {'vlm_seconds': 1.2}, 'marked_image': 'output/not-created.jpg'}}

    def test_old_capture_processed_with_honest_latency_and_source_linkage(self):
        ident = self.enqueue(age=900)
        with patch.object(worker, 'run_child', return_value=self.response()):
            worker.work(self.store, self.args)
        job = self.store.job(ident)
        self.assertEqual(job['state'], 'done')
        answer, row = job['result'], job['result']['result']
        self.assertTrue(answer['queue_wait_exceeded_300_seconds'])
        self.assertGreater(answer['capture_to_result_seconds'], 899)
        self.assertFalse(answer['capture_to_result_below_300_seconds'])
        self.assertEqual(answer['capture_timestamp'], job['metadata']['timestamp'])
        self.assertEqual(answer['model_request_wall_seconds'], 1.2)
        self.assertEqual(answer['source_capture']['metadata'], job['metadata'])
        self.assertEqual((self.store.root / answer['source_capture']['original_image_path']).read_bytes(), self.photo)
        self.assertEqual(row['annotation_status'], 'unavailable')
        self.assertEqual(row['marks_status'], 'unavailable')
        self.assertNotIn('marked_image', row)
        self.assertNotIn('marked_image_path', row)
        self.assertEqual(row['status'], 'needs_review')
        text = line(self.store, job)
        self.assertIn('delayed backlog', text)
        self.assertIn('model request 1.20s', text)
        self.assertIn('(unit unknown)', text)

    def test_preparation_uses_attempt_budget_and_failure_keeps_original(self):
        ident = self.enqueue()
        clock = [100.0]
        def prepare(*args, **kwargs):
            clock[0] += 241
        with patch.object(worker.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(worker, 'prepare', side_effect=prepare), patch.object(worker, 'run_child') as child:
            with self.assertRaisesRegex(TimeoutError, 'during preparation'):
                worker.work(self.store, self.args)
        child.assert_not_called()
        job = self.store.job(ident)
        self.assertEqual(job['state'], 'blocked')
        self.assertEqual(job['result']['worker_wall_seconds'], 241)
        self.assertFalse(job['result']['child_started'])
        self.assertTrue(job['result']['attempt_deadline_exceeded'])
        self.assertIsNone(job['result']['model_request_wall_seconds'])
        self.assertIsNone(job['result']['result']['value'])
        self.assertEqual(job['result']['source_capture']['original_image_sha256'], job['image_sha256'])
        self.assertIsNotNone(self.store.get('worker_halt'))

    def test_child_cannot_label_the_original_image_as_its_annotation(self):
        ident = self.enqueue()
        answer = self.response()
        answer['result'].pop('marked_image')
        answer['result'].update(marked_image_path=self.store.job(ident)['image_path'], annotation_status='available')
        with patch.object(worker, 'run_child', return_value=answer):
            worker.work(self.store, self.args)
        row = self.store.job(ident)['result']['result']
        self.assertNotIn('marked_image_path', row)
        self.assertEqual(row['annotation_status'], 'unavailable')
        self.assertEqual(row['status'], 'needs_review')

    def test_child_receives_only_remaining_budget_and_total_includes_preparation(self):
        self.enqueue()
        clock = [100.0]
        self.args.timeout = 10
        def prepare(*args, **kwargs):
            clock[0] += 7
        def child(attempt, timeout):
            self.assertEqual(timeout, 3)
            clock[0] += 2
            return self.response()
        with patch.object(worker.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(worker, 'prepare', side_effect=prepare), patch.object(worker, 'run_child', side_effect=child):
            worker.work(self.store, self.args)
        answer = self.store.jobs()[0]['result']
        self.assertEqual(answer['worker_wall_seconds'], 9)
        self.assertEqual(answer['child_wall_seconds'], 2)
        self.assertEqual(answer['model_request_wall_seconds'], 1.2)

    def test_uncertain_timeout_preserves_backlog_and_cannot_auto_retry(self):
        first, second = self.enqueue(), self.enqueue('two')
        clock = [10.0]
        def child(*args, **kwargs):
            clock[0] += 240
            raise TimeoutError('client timed out; server cancellation UNCONFIRMED')
        with patch.object(worker.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(worker, 'run_child', side_effect=child):
            with self.assertRaises(TimeoutError):
                worker.work(self.store, self.args)
        job = self.store.job(first)
        self.assertEqual(job['state'], 'blocked')
        self.assertEqual(self.store.job(second)['state'], 'queued')
        self.assertFalse(job['result']['server_cancellation_confirmed'])
        self.assertEqual(job['result']['worker_wall_seconds'], 240)
        self.assertEqual(job['result']['capture_timestamp'], job['metadata']['timestamp'])
        self.assertEqual(job['result']['result']['status'], 'error')
        with patch.object(worker, 'run_child') as again:
            with self.assertRaisesRegex(RuntimeError, 'Persistent worker circuit'):
                worker.work(self.store, self.args)
        again.assert_not_called()
        self.assertEqual(self.store.job(first)['attempts'], 1)

    def test_configuration_block_counts_attempt_not_returned_result(self):
        ident = self.enqueue()
        with patch.object(worker, 'prepare', side_effect=worker.ConfigurationError('missing calibrated profile')):
            worker.work(self.store, self.args)
        job = self.store.job(ident)
        status = self.store.get('worker_status')
        self.assertEqual((status['attempted_this_session'], status['returned_this_session']), (1, 0))
        self.assertIsNone(job['result'])  # Keeps explicit pre-request recovery compatible.
        failure = read_json(self.store.root / 'attempts' / ident / '1/failure.json')
        self.assertFalse(failure['inference_submitted'])
        self.assertEqual(failure['source_capture']['metadata'], job['metadata'])

    def test_invalid_timeout_never_claims_image(self):
        ident = self.enqueue()
        for timeout in (True, 0, 601, float('nan'), float('inf')):
            with self.subTest(timeout=timeout):
                self.args.timeout = timeout
                with self.assertRaisesRegex(ValueError, 'at most 600'):
                    worker.work(self.store, self.args)
                self.assertEqual(self.store.job(ident)['state'], 'queued')
                self.assertEqual(self.store.job(ident)['attempts'], 0)

    def test_existing_attempt_artifacts_are_preserved_on_directory_collision(self):
        ident = self.enqueue()
        existing = self.store.root / 'attempts' / ident / '1'
        existing.mkdir(parents=True)
        evidence = existing / 'failure.json'
        evidence.write_bytes(b'old evidence must remain byte-for-byte')
        with patch.object(worker, 'run_child') as child:
            with self.assertRaises(FileExistsError):
                worker.work(self.store, self.args)
        child.assert_not_called()
        self.assertEqual(evidence.read_bytes(), b'old evidence must remain byte-for-byte')
        self.assertEqual(self.store.job(ident)['state'], 'blocked')
        self.assertIsNotNone(self.store.get('worker_halt'))

    def test_mixed_instruments_never_accept_model_confidence_or_invent_needle(self):
        source = self.source / 'photo.png'
        source.write_bytes(self.photo)
        items = []
        for label, kind, raw, value, unit in [('Pressure', 'analog', None, 4.5, 'bar'),
                ('Voltage', 'digital', '12.30', 12.3, 'V'), ('Current', 'digital', '2.1', 2.1, None),
                ('State', 'text', 'RUN', None, None)]:
            items.append({'label': label, 'kind': kind, 'role': 'measurement', 'raw_text': raw,
                'value': value, 'unit': unit, 'unit_visible': unit is not None,
                'box': [100, 100, 800, 800], 'confidence': 0.999, 'status': 'ok',
                'needle_geometry': {'invented': True}})
        reader = GeneralReader(self.source)
        with patch('mission_inspection.general_reader.request_model', return_value=(
                {'complete': True, 'readings': items}, {'model': 'synthetic-test-only'})):
            row = reader.inspect({'capture_id': 'photo', 'image': 'photo.png',
                'timestamp': '2026-01-01T00:00:00Z', 'timestamp_clock': 'robot_clock'}, self.source / 'output')
        self.assertEqual(len(row['readings']), 4)
        self.assertTrue(all(r['value'] is None and r['status'] == 'needs_review' for r in row['readings']))
        self.assertTrue(all(r['confidence'] is None for r in row['readings']))
        self.assertIsNone(row['readings'][2]['unit'])
        self.assertEqual(row['readings'][3]['candidate_text'], 'RUN')
        self.assertEqual({m['type'] for m in row['reading_marks']}, {'model_region'})
        self.assertTrue(all(m['verified'] is False for m in row['reading_marks']))
        self.assertTrue((self.source / row['marked_image']).is_file())
        self.assertEqual(row['capture_clock'], 'robot_clock')

    def test_real_child_uses_current_adapter_when_legacy_root_contains_old_sidecar(self):
        old_package = self.source / 'mission_inspection'
        old_package.mkdir()
        (old_package / '__init__.py').write_text("raise AssertionError('old sidecar must not be imported')\n")
        class ModelFixture(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                body = json.dumps({'choices': [{'finish_reason': 'stop', 'message': {'content':
                    json.dumps({'complete': True, 'readings': []})}}]}).encode()
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        server = ThreadingHTTPServer(('127.0.0.1', 0), ModelFixture)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        atomic_json(self.source / 'config/runtime.json', {
            'existing_vlm': {'url': 'http://127.0.0.1:%d/v1' % server.server_port},
            'general_reader': {'ocr': 'off'}})
        ident = self.enqueue()
        job = self.store.claim(['replay'])
        attempt = self.store.root / 'attempts' / ident / '1'
        attempt.mkdir(parents=True)
        worker.prepare(self.store, job, self.source, {}, attempt, 'hybrid', reader='general')
        answer = worker.run_child(attempt, sampler=lambda: {'MemAvailable': 8 * 1024 ** 3})
        self.assertTrue(answer['ok'])
        self.assertEqual(answer['result']['confidence_basis'], 'not_calibrated')
        self.assertEqual(answer['result']['capture_clock'], 'local_utc')
        self.assertTrue((attempt / 'workspace' / answer['result']['marked_image']).is_file())


if __name__ == '__main__':
    unittest.main()
