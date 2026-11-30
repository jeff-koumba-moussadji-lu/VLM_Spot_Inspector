"""Transport integration with a real child process and SDK protobufs.

The image, model responses and robot transport are test fixtures. These tests
establish data flow and failure behavior, never model accuracy or Orbit display.
"""
import functools
import hashlib
import io
import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import patch

from PIL import Image, ImageDraw
from mission_inspection.collector import Poller, decode_record
from mission_inspection.daq_publish import publish_job, receipts
from mission_inspection.store import Store
from mission_inspection.util import atomic_json
from mission_inspection.worker import work

try:
    from bosdyn.api import data_acquisition_store_pb2 as pb
except ImportError:
    pb = None


class FixtureModel:
    """Actual HTTP transport, deliberately deterministic fake model output."""
    def __init__(self, content, finish_reason='stop'):
        self.content = content
        self.finish_reason = finish_reason
        self.posts = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, content):
                body = json.dumps(content).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == '/health':
                    self.reply({'status': 'ok'})
                elif self.path == '/slots':
                    self.reply([{'id': 0, 'is_processing': False}])
                elif self.path == '/v1/models':
                    self.reply({'data': [{'id': 'transport-fixture-model'}]})
                else:
                    self.send_error(404)

            def do_POST(self):
                if self.path != '/v1/chat/completions':
                    self.send_error(404)
                    return
                request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                owner.posts.append(request)
                self.reply({'id': 'fixture-response', 'model': 'transport-fixture-model',
                            'choices': [{'index': 0, 'finish_reason': owner.finish_reason,
                                         'message': {'role': 'assistant', 'content': owner.content}}]})

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = 'http://127.0.0.1:%d/v1' % self.server.server_port

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


class FixtureRobotStore:
    """Real request/response protobufs with an in-memory fake robot endpoint."""
    def __init__(self, original):
        self.records = [original]
        self.calls = []

    def query_max_capture_id(self, timeout=15):
        return max(record.data_id.id for record in self.records)

    def query_stored_captures(self, query, timeout=30):
        answer = pb.QueryStoredCapturesResponse()
        for record in sorted(self.records, key=lambda item: item.data_id.id):
            kind = record.WhichOneof('result')
            flag = {'image': 'include_images', 'metadata': 'include_metadata',
                    'data': 'include_data', 'large_data': 'include_large', 'alert_data': 'include_alerts'}[kind]
            if not getattr(query, flag):
                continue
            if record.data_id.id < query.captures_from_id:
                continue
            if query.channels and record.data_id.channel not in query.channels:
                continue
            if query.action_ids and not any(record.data_id.action_id == action for action in query.action_ids):
                continue
            item = answer.results.add()
            item.data_id.CopyFrom(record.data_id)
            if not query.only_include_identifiers:
                item.CopyFrom(record)
        answer.max_capture_id = self.query_max_capture_id()
        return answer

    def _store(self, kind, payload, ident):
        response = pb.QueryStoredCapturesResponse()
        record = response.results.add()
        record.data_id.CopyFrom(ident)
        record.data_id.id = self.query_max_capture_id() + 1
        getattr(record, kind).CopyFrom(payload)
        self.records.append(record)
        self.calls.append((kind, payload, record.data_id))
        return N(id=record.data_id.id)

    def store_image(self, payload, ident, timeout=30):
        return self._store('image', payload, ident)

    def store_metadata(self, payload, ident, timeout=30):
        return self._store('metadata', payload, ident)

    def store_data(self, payload, ident, file_extension='', timeout=30):
        assert file_extension == 'json'
        return self._store('data', pb.StoredCapturedData(data=payload, file_extension=file_extension), ident)


@unittest.skipUnless(pb, 'Requires real bosdyn-api protobufs')
class PipelineEndToEndTests(unittest.TestCase):
    def setUp(self):
        # The original three-record transport contract. The Orbit Key Results record added in 1.2.4 is
        # tested in test_v124.py and test_v140.py.
        _kr = patch('mission_inspection.daq_publish.orbit_key_results', return_value=[])
        _kr.start()
        self.addCleanup(_kr.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root / 'spool', disk_reserve=0)
        self.legacy = self.root / 'legacy'
        (self.legacy / 'config').mkdir(parents=True)
        image = Image.new('RGB', (500, 280), 'white')
        draw = ImageDraw.Draw(image)
        draw.text((30, 40), 'Pump output 12.34 bar', fill='black')
        draw.text((30, 160), 'Tank temperature 27.8 C', fill='black')
        data = io.BytesIO()
        image.save(data, format='PNG')
        self.original_bytes = data.getvalue()
        response = pb.QueryStoredCapturesResponse()
        record = response.results.add()
        record.data_id.id = 77
        record.data_id.channel = 'spot-cam-ptz'
        record.data_id.data_name = 'fixture-original'
        record.data_id.action_id.action_name = 'Unknown physical asset inspection'
        record.data_id.action_id.group_name = 'fixture-autowalk-group'
        record.data_id.action_id.timestamp.FromSeconds(int(time.time()))
        record.image.image.data = self.original_bytes
        self.original_id = type(record.data_id)()
        self.original_id.CopyFrom(record.data_id)
        self.robot = FixtureRobotStore(record)
        converter = N(local_seconds_from_robot_timestamp=lambda stamp: stamp.ToSeconds())
        self.poller = Poller(self.store, self.robot, pb.QueryParameters, 'spot:FIXTURE-ROBOT:epoch',
                             decoder=functools.partial(decode_record, time_converter=converter))
        self.poller.initialise(after_id=76)
        self.assertEqual(self.poller.once(), 1)
        self.job_id = self.store.jobs()[0]['id']
        # Simulate a settled durable image without slowing this transport test.
        with self.store.connection() as db:
            db.execute('UPDATE jobs SET created=created-10')

    def start_model(self, content, finish_reason='stop'):
        server = FixtureModel(content, finish_reason)
        self.addCleanup(server.close)
        atomic_json(self.legacy / 'config/runtime.json', {
            'existing_vlm': {'url': server.url, 'model': 'transport-fixture-model'},
            'general_reader': {'ocr': 'off'}})
        return server

    def work(self):
        args = N(enable_inference=True, strategy='fast', reader='auto',
                 legacy_root=str(self.legacy), bindings=None, allow_live=True,
                 limit=1, watch=False, timeout=30, service_id='test-worker')
        with patch('mission_inspection.worker.memory', return_value={'MemAvailable': 8 * 1024**3}):
            work(self.store, args)

    def test_capture_child_multifield_publication_and_feedback_exclusion(self):
        model = self.start_model(json.dumps({'complete': True, 'readings': [
            {'label': 'Pump output', 'kind': 'digital', 'role': 'measurement',
             'raw_text': '12.34', 'value': 12.34, 'unit': 'bar', 'unit_visible': True,
             'box': [50, 100, 650, 300]},
            {'label': 'Tank temperature', 'kind': 'digital', 'role': 'measurement',
             'raw_text': '27.8', 'value': 27.8, 'unit': 'C', 'unit_visible': True,
             'box': [50, 500, 700, 750]}]}))
        self.work()
        job = self.store.job(self.job_id)
        self.assertEqual(job['state'], 'done', job['error'])
        row = job['result']['result']
        self.assertEqual(len(model.posts), 1)
        prompt_text = ' '.join(part['text'] for message in model.posts[0]['messages']
                               for part in message['content'] if part.get('type') == 'text')
        self.assertNotIn('12.34', prompt_text)
        self.assertNotIn('27.8', prompt_text)
        self.assertNotIn('Unknown physical asset inspection', prompt_text)
        self.assertEqual(len(row['readings']), 2)
        self.assertEqual([r['candidate_value'] for r in row['readings']], [12.34, 27.8])
        self.assertTrue(all(r['value'] is None and r['status'] == 'needs_review' for r in row['readings']))
        for field in row['readings']:
            self.assertEqual(field['marks_evidence'], 'model_localized_unverified')
            self.assertTrue(all(mark['verified'] is False for mark in field['reading_marks']))
        self.assertIsNone(row.get('element_id'))
        self.assertEqual(row['source_sha256'], hashlib.sha256(self.original_bytes).hexdigest())
        self.assertEqual((self.store.root / job['image_path']).read_bytes(), self.original_bytes)
        marked = self.store.root / row['marked_image_path']
        self.assertTrue(marked.is_file())
        self.assertNotEqual(marked.read_bytes(), self.original_bytes)
        self.assertGreater(job['result']['worker_wall_seconds'], 0)
        self.assertEqual(job['result']['capture_clock'], 'local_utc')
        report = publish_job(self.store, self.robot, job, robot_serial='FIXTURE-ROBOT')
        self.assertEqual(report['state'], 'stored_on_robot')
        self.assertFalse(report['native_orbit_verified'])
        self.assertEqual(len(self.robot.calls), 3)
        image_payload, metadata_payload = self.robot.calls[0][1], self.robot.calls[1][1]
        self.assertEqual(metadata_payload.reference_id, self.original_id)
        for _, _, ident in self.robot.calls:
            self.assertEqual(ident.action_id, self.original_id.action_id)
            self.assertTrue(ident.channel.startswith('project-gauge-ai/'))
        document = metadata_payload.metadata.data['project_gauge_ai']
        self.assertEqual(len(document['reader_output']['result']['readings']), 2)
        self.assertEqual(document['source_image_sha256'], job['image_sha256'])
        self.assertGreater(len(image_payload.image.data), 0)
        publish_job(self.store, self.robot, job, robot_serial='FIXTURE-ROBOT')
        self.assertEqual(len(self.robot.calls), 3, 'Confirmed artifacts must not be resent')
        self.assertEqual(self.poller.once(), 0, 'Published marked images must not re-enter inference')
        self.assertEqual(len(self.store.jobs()), 1)
        self.assertGreaterEqual(self.store.summary()['metadata_records'], 2)
        self.assertEqual((self.store.root / job['image_path']).read_bytes(), self.original_bytes)
        self.assertEqual(receipts(self.store, self.job_id)['state'], 'stored_on_robot')

    def test_truncated_model_response_never_publishes_or_repeats(self):
        model = self.start_model('{"complete":true,"readings":[', finish_reason='length')
        self.work()
        job = self.store.job(self.job_id)
        self.assertIn(job['state'], ('error', 'blocked'))
        self.assertIsNotNone(self.store.get('worker_halt'))
        self.assertEqual(len(model.posts), 1)
        with self.assertRaises((ValueError, RuntimeError)):
            publish_job(self.store, self.robot, job, robot_serial='FIXTURE-ROBOT')
        with self.assertRaises(RuntimeError):
            self.work()
        self.assertEqual(len(model.posts), 1)
        self.assertEqual(self.robot.calls, [])
        self.assertEqual((self.store.root / job['image_path']).read_bytes(), self.original_bytes)


if __name__ == '__main__':
    unittest.main()
