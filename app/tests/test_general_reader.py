"""Transport/schema tests use synthetic images and fake model completions only."""
import copy
import io
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from mission_inspection.general_reader import (
    GeneralReader, corroborate_marks, model_endpoint, request_model, strict_json,
    validate_readings, MAX_RESPONSE_BYTES)
from mission_inspection.util import atomic_json, sha


def reading(value=12.34, **changes):
    row = {'label': 'Pump output', 'kind': 'digital', 'role': 'measurement',
           'raw_text': str(value), 'value': value, 'unit': 'bar', 'unit_visible': True,
           'box': [100, 200, 400, 400]}
    row.update(changes)
    return row


def document(*rows, **changes):
    result = {'complete': True, 'readings': list(rows or [reading()])}
    result.update(changes)
    return result


class SchemaTests(unittest.TestCase):
    def test_multiple_fields_independent_and_provisional(self):
        rows, complete = validate_readings(document(reading(), reading(3.21, label='Motor current', unit='A')), (1000, 500))
        self.assertEqual(len(rows), 2)
        self.assertTrue(complete)
        self.assertEqual(rows[1]['candidate_value'], 3.21)
        self.assertTrue(all(row['value'] is None and row['status'] == 'needs_review' for row in rows))
        self.assertEqual(rows[1]['field_id'], 'motor_current')
        self.assertEqual(rows[0]['reading_marks'][0]['points'], [[100, 100], [400, 100], [400, 200], [100, 200]])
        self.assertEqual(rows[0]['reading_marks'][0]['evidence'], 'model_localized_unverified')

    def test_type_nan_numeric_mismatch_and_locale_are_rejected(self):
        for value, raw in [(True, '1'), (float('nan'), '12'), (float('inf'), '12'), ('12', '12'), (123.4, '12.34'), (12.34, '12,34')]:
            with self.subTest(value=value, raw=raw):
                rows, _ = validate_readings(document(reading(value, raw_text=raw)), (100, 50))
                self.assertIsNone(rows[0]['candidate_value'])
                self.assertEqual(rows[0]['status'], 'unreadable')
                self.assertEqual(rows[0]['reading_marks'], [])

    def test_invisible_unit_does_not_get_invented_from_label(self):
        rows, _ = validate_readings(document(reading(unit_visible=False, label='Pressure (bar)')), (100, 50))
        self.assertIsNone(rows[0]['unit'])
        self.assertEqual(rows[0]['unit_source'], 'unknown')

    def test_setpoint_role_and_text_state_preserved(self):
        rows, _ = validate_readings(document(reading(role='setpoint'), reading(None, kind='text', label='Status', raw_text='RUN', unit=None)), (100, 50))
        self.assertEqual(rows[0]['role'], 'setpoint')
        self.assertIn('setpoint', ' '.join(rows[0]['reasons']))
        self.assertEqual(rows[1]['candidate_text'], 'RUN')
        self.assertIsNone(rows[1]['candidate_value'])

    def test_analog_estimate_never_claims_needle_geometry(self):
        rows, _ = validate_readings(document(reading(42, kind='analog', raw_text=None)), (100, 50))
        self.assertEqual(rows[0]['candidate_value'], 42)
        self.assertEqual(rows[0]['reading_marks'][0]['type'], 'model_region')
        self.assertIn('needle geometry not measured', ' '.join(rows[0]['reasons']))

    def test_invalid_boxes_suppressed_without_losing_candidate(self):
        for box in ([1, 2, 2000, 3], [5, 0, 1, 3], [True, 2, 5, 6], [1, 2, 3], None):
            rows, _ = validate_readings(document(reading(box=box)), (100, 50))
            self.assertEqual(rows[0]['candidate_value'], 12.34)
            self.assertEqual(rows[0]['reading_marks'], [])

    def test_count_limits_completion_flag_and_duplicate_labels(self):
        rows, complete = validate_readings(document(reading(), reading(1), complete=False), (100, 50))
        self.assertFalse(complete)
        self.assertEqual([r['field_id'] for r in rows], ['pump_output', 'pump_output_2'])
        for doc in [document(reading(), reading(1)), {'readings': []}, {'complete': 'true', 'readings': []}, {'complete': True, 'readings': 'x'}]:
            with self.assertRaises(ValueError):
                validate_readings(doc, (100, 50), maximum=1)

    def test_json_duplicate_keys_nonfinite_and_prose_rejected(self):
        for value in ['{"value":1,"value":2}', '{"value":NaN}', 'Here is {"value":1}', '{"value":1', 'x' * (MAX_RESPONSE_BYTES + 1)]:
            with self.assertRaises(ValueError):
                strict_json(value)
        self.assertEqual(strict_json('```json\n{"readings":[]}\n```'), {'readings': []})

    def test_ocr_polygon_only_for_unique_text_inside_model_region(self):
        rows, _ = validate_readings(document(reading()), (1000, 1000))
        matching = {'points': [[200, 250], [300, 250], [300, 300], [200, 300]], 'text': '12.34', 'confidence': .98}
        unrelated = {'points': [[500, 500], [600, 500], [600, 600], [500, 600]], 'text': '12.34', 'confidence': .99}
        corroborate_marks(rows, [matching, unrelated])
        self.assertEqual(rows[0]['reading_marks'][0]['type'], 'ocr_polygon')
        self.assertEqual(rows[0]['status'], 'needs_review')
        self.assertIsNone(rows[0]['value'])
        self.assertFalse(rows[0]['reading_marks'][0]['verified'])
        rows, _ = validate_readings(document(reading()), (1000, 1000))
        corroborate_marks(rows, [matching, matching])
        self.assertEqual(rows[0]['reading_marks'][0]['type'], 'model_region')

    def test_endpoint_is_loopback_and_path_bounded(self):
        self.assertEqual(model_endpoint('http://127.0.0.1:8080/v1'), 'http://127.0.0.1:8080/v1/chat/completions')
        for url in ['https://127.0.0.1:8080', 'http://example.com', 'http://user:pass@localhost', 'http://localhost/path', 'http://localhost?token=x']:
            with self.assertRaises(ValueError):
                model_endpoint(url)


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.answer = {'model': 'fake-test-model', 'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(document())}}]}
        owner = self
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                owner.requests.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(owner.answer).encode())
            def log_message(self, *args):
                pass
        self.server = HTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = 'http://127.0.0.1:%s/v1/chat/completions' % self.server.server_port

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def test_one_real_http_request_and_actual_transport_image(self):
        doc, provenance = request_model(self.url, 'test', b'jpeg', 8, 512, 2)
        self.assertEqual(doc['readings'][0]['value'], 12.34)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(provenance['model'], 'fake-test-model')
        self.assertEqual(self.requests[0]['messages'][0]['content'][1]['image_url']['url'], 'data:image/jpeg;base64,anBlZw==')
        self.assertFalse(self.requests[0]['stream'])

    def test_truncation_is_error_no_partial_candidates_or_retry(self):
        self.answer['choices'][0]['finish_reason'] = 'length'
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            request_model(self.url, 'test', b'jpeg', 8, 512, 2)
        self.assertEqual(len(self.requests), 1)

    def test_malformed_model_json_fails(self):
        self.answer['choices'][0]['message']['content'] = '{"complete":'
        with self.assertRaises(ValueError):
            request_model(self.url, 'test', b'jpeg', 8, 512, 2)


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        (self.root / 'config').mkdir()
        (self.root / 'incoming').mkdir()
        self.original = self.root / 'incoming/source.jpg'
        Image.new('RGB', (200, 100), 'white').save(self.original)
        self.digest = sha(self.original.read_bytes())
        atomic_json(self.root / 'config/runtime.json', {'existing_vlm': {'url': 'http://127.0.0.1:8080/v1'}, 'general_reader': {'ocr': 'off'}})
        self.capture = {'capture_id': 'captured-test-id', 'image': 'incoming/source.jpg'}

    def tearDown(self):
        self.temporary.cleanup()

    def test_full_adapter_annotation_multifield_and_provenance(self):
        reader = GeneralReader(self.root)
        with patch('mission_inspection.general_reader.request_model', return_value=(document(reading(), reading(7, label='Flow', unit='L/min')), {'model': 'fake-only'})) as call:
            row = reader.inspect(self.capture, self.root / 'output')
        self.assertEqual(call.call_count, 1)
        self.assertEqual(row['source_sha256'], self.digest)
        self.assertEqual(sha(self.original.read_bytes()), self.digest)
        self.assertEqual(row['target_id'], 'captured-test-id')
        self.assertIsNone(row['physical_asset_id'])
        self.assertEqual(len(row['readings']), 2)
        self.assertIsNone(row['candidate_value'])
        self.assertEqual(row['marks_status'], 'available_model_regions')
        self.assertTrue((self.root / row['marked_image']).is_file())
        self.assertEqual(row['annotation_status'], 'available')
        self.assertEqual(row['reader_provenance']['ocr']['state'], 'disabled')
        Image.open(self.root / row['marked_image']).verify()
        json.dumps(row, allow_nan=False)

    def test_empty_result_has_caption_photo_without_invented_boxes(self):
        reader = GeneralReader(self.root)
        with patch('mission_inspection.general_reader.request_model', return_value=({'complete': False, 'readings': [], 'reason': 'Screen obscured'}, {})):
            row = reader.inspect(self.capture, self.root / 'output')
        self.assertEqual(row['readings'], [])
        self.assertEqual(row['status'], 'unreadable')
        self.assertEqual(row['marks_status'], 'unavailable')
        self.assertTrue((self.root / row['marked_image']).is_file())

    def test_ocr_corroboration_keeps_candidate_status(self):
        observation = {'points': [[25, 22], [70, 22], [70, 38], [25, 38]], 'text': '12.34', 'confidence': .99}
        with patch('mission_inspection.general_reader.request_model', return_value=(document(), {})), \
             patch('mission_inspection.general_reader.optional_ocr', return_value=([observation], {'state': 'test_fixture'})):
            row = GeneralReader(self.root).inspect(self.capture, self.root / 'output')
        self.assertEqual(row['marks_status'], 'available')
        self.assertEqual(row['readings'][0]['evidence'], 'local_vlm_with_matching_ocr_text')
        self.assertEqual(row['status'], 'needs_review')

    def test_config_limits_cannot_disable_deadline(self):
        for name, value in [('timeout', 1000), ('max_tokens', True), ('max_readings', 0), ('max_image_side', 99999), ('ocr', 'download')]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                GeneralReader(self.root, runtime={'general_reader': {name: value}})


if __name__ == '__main__':
    unittest.main()
