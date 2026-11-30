"""Synthetic multi-field transport/scoring tests, not model accuracy evidence."""
import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from mission_inspection.dashboard import JS, annotated_path, make_server, marked_path, public_job
from mission_inspection.evaluate import evaluate, normalize_predictions
from mission_inspection.result_status import line
from mission_inspection.store import Store

PNG = (Path(__file__).parents[1] / 'examples/transport_fixture.png').read_bytes()


def field(identifier, value=12.5, unit='Hz', **changes):
    out = {'field_id': identifier, 'label': identifier, 'candidate_value': value,
           'value': None, 'unit': unit, 'status': 'needs_review', 'role': 'measurement',
           'raw_text': str(value) + ' ' + unit, 'marks_evidence': 'model_localized_unverified'}
    out.update(changes)
    return out


def label(identifier, value=12.5, unit='Hz', **changes):
    out = {'source_sha256': '1' * 64, 'target_id': 'capture-target', 'field_id': identifier,
           'readable': True, 'value': value, 'unit': unit, 'tolerance': 0,
           'split': 'held_out', 'approved': True, 'approved_by': 'synthetic-test'}
    out.update(changes)
    return out


def prediction(fields):
    return {'id': 'job', 'image_sha256': '1' * 64, 'state': 'done', 'mode': 'live',
            'updated': 1793827680, 'metadata': {'timestamp': '2026-11-04T21:26:00Z'},
            'result': {'ok': True, 'worker_wall_seconds': 44, 'capture_clock': 'local_utc',
                       'capture_to_result_seconds': 70,
                       'result': {'source_sha256': '1' * 64, 'target_id': 'capture-target',
                                  'status': 'needs_review', 'readings': fields}}}


class MultifieldEvaluationTests(unittest.TestCase):
    def test_missing_field_remains_in_denominator_and_no_candidate_becomes_accepted(self):
        labels = [label('speed', 31, 'rpm'), label('frequency'), label('current', 5, 'A')]
        p = prediction([field('speed', 31, 'rpm'), field('frequency')])
        report = evaluate(labels, [p])
        score = report['all_targets']
        self.assertEqual(score['n_targets'], 3)
        self.assertEqual(score['candidate_accuracy_all_targets']['correct'], 2)
        self.assertEqual(score['strict_accepted_accuracy_all_targets']['correct'], 0)
        self.assertEqual(score['missing_predictions'], 1)
        self.assertEqual(score['inference_deadline']['missing_failed_or_unknown'], 1)
        self.assertEqual(report['targets'][0]['inference_seconds'], 44)
        self.assertTrue(report['targets'][0]['shared_image_timing'])
        self.assertFalse(report['qualification']['passes_measured_accuracy_and_timing_gate'])

    def test_field_ids_match_exactly_with_no_best_value_or_position_matching(self):
        p = prediction([field('wrong_field')])
        report = evaluate([label('frequency')], [p])
        self.assertEqual(report['all_targets']['missing_predictions'], 1)
        self.assertEqual(report['extra_predictions_not_in_denominator'], 1)
        with self.assertRaisesRegex(ValueError, 'Duplicate prediction'):
            evaluate([label('frequency')], [prediction([field('frequency'), field('frequency')])])

    def test_root_values_never_fill_missing_field_value_and_bad_ids_fail(self):
        p = prediction([field('frequency', None)])
        p['result']['result'].update(value=12.5, candidate_value=12.5)
        out = normalize_predictions(p)
        self.assertIsNone(out[0]['candidate_value'])
        self.assertIsNone(out[0]['value'])
        self.assertEqual(evaluate([label('frequency')], [p])['all_targets']['candidate_coverage']['correct'], 0)
        for bad in (None, '', 1):
            p = prediction([field(bad)])
            with self.assertRaisesRegex(ValueError, 'field_id'):
                normalize_predictions(p)
        with self.assertRaisesRegex(ValueError, 'checksum'):
            normalize_predictions(prediction([field('frequency', source_sha256='2' * 64)]))

    def test_two_targets_with_same_field_id_are_independent(self):
        p = prediction([field('frequency', target_id='display-a'), field('frequency', 17, target_id='display-b')])
        report = evaluate([label('frequency', target_id='display-a'), label('frequency', 17, target_id='display-b')], [p])
        self.assertEqual(report['all_targets']['candidate_accuracy_all_targets']['correct'], 2)

    def test_empty_multifield_result_does_not_score_aggregate_as_success(self):
        p = prediction([])
        p['result']['result'].update(status='ok', value=12.5, unit='Hz')
        report = evaluate([label('frequency')], [p])
        self.assertEqual(report['all_targets']['missing_predictions'], 1)
        self.assertEqual(report['all_targets']['strict_accepted_accuracy_all_targets']['correct'], 0)


class MultifieldDisplayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name), disk_reserve=0)
        self.ident, _ = self.store.enqueue('source', PNG, {'action_name': 'Panel inspection'}, mode='live')
        self.job = self.store.claim(['live'])
        path = self.store.root / 'attempts' / self.ident / '1' / 'workspace' / 'output' / 'annotated.png'
        path.parent.mkdir(parents=True)
        path.write_bytes(PNG)
        self.row = {'status': 'needs_review', 'marks_status': 'available_model_regions',
                    'marks_evidence': 'model_localized_unverified', 'annotation_status': 'available',
                    'marked_image_path': str(path.relative_to(self.store.root)),
                    'readings_complete': False,
                    'readings': [field('speed', 31, 'rpm'), field('frequency'),
                                 field('mode', None, '', candidate_text='Auto', role='header')],
                    'raw_response': 'private-model-debug'}
        self.row['readings'][0]['raw_response'] = 'private-field-debug'
        self.store.finish(self.ident, 'done', {'result': self.row, 'worker_wall_seconds': 44})
        self.job = self.store.job(self.ident)

    def tearDown(self):
        self.tmp.cleanup()

    def test_every_field_retained_with_truthful_evidence_and_no_debug_data(self):
        job = public_job(self.store, self.job)
        self.assertEqual(len(job['result']['result']['readings']), 3)
        self.assertEqual(job['result']['result']['readings'][2]['candidate_text'], 'Auto')
        self.assertEqual(job['result']['result']['marks_evidence'], 'model_localized_unverified')
        self.assertTrue(job['annotation_available'])
        self.assertTrue(job['marks_available'])
        text = json.dumps(job)
        self.assertNotIn('private-', text)
        self.assertNotIn('marked_image_path', text)
        self.assertIn(b"v.status==='ok'&&finite(v.value)", JS)
        self.assertNotIn(b'innerHTML', JS)
        self.assertIn(b'Model-proposed reading regions', JS)

    def test_caption_only_annotation_separate_from_supported_reading_marks(self):
        self.job['result']['result']['marks_status'] = 'unavailable'
        self.assertIsNone(marked_path(self.store, self.job))
        self.assertIsNotNone(annotated_path(self.store, self.job))
        out = public_job(self.store, self.job)
        self.assertTrue(out['annotation_available'])
        self.assertFalse(out['marks_available'])
        self.job['result']['result']['marked_image_path'] = self.job['image_path']
        self.assertIsNone(annotated_path(self.store, self.job))

    def test_annotation_route_serves_actual_bytes(self):
        server = make_server(self.store, 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with http.open('http://127.0.0.1:%s/annotation/%s' % (server.server_port, self.ident)) as response:
                self.assertEqual(response.read(), PNG)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_terminal_and_gallery_separate_storage_api_proof_and_ui(self):
        self.store.set('daq_publish:' + self.ident, {'state': 'stored_on_robot', 'artifacts': {
            'metadata': {'state': 'confirmed', 'robot_capture_id': 123}}, 'native_orbit_verified': False})
        self.store.set('orbit_delivery:' + self.ident, {'status': 'verified', 'orbit_api_delivery_verified': True,
                                                       'native_ui_rendering': 'unverified'})
        output = line(self.store, self.job)
        self.assertIn('candidate 31 rpm', output)
        self.assertIn('candidate 12.5 Hz', output)
        self.assertIn('candidate text Auto', output)
        self.assertIn('metadata=confirmed/#123', output)
        self.assertIn('Orbit API verified / UI unverified', output)
        self.assertIn('Extraction incomplete', output)
        public = public_job(self.store, self.job)['publication']
        self.assertTrue(public['orbit_api_delivery_verified'])
        self.assertFalse(public['native_orbit_verified'])


if __name__ == '__main__':
    unittest.main()
