"""Synthetic evaluator regression cases; not an instrument accuracy benchmark."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from mission_inspection.evaluate import evaluate, main, normalize_prediction, wilson


def label(i=1, **changes):
    out = {'source_sha256': '%064x' % i, 'target_id': 'gauge-1', 'readable': True,
           'value': 10.0, 'unit': 'psi', 'tolerance': 0.2, 'split': 'held_out',
           'instrument_class': 'analog', 'approved': True, 'approved_by': 'synthetic-test'}
    out.update(changes)
    return out


def prediction(i=1, **changes):
    out = {'source_sha256': '%064x' % i, 'target_id': 'gauge-1', 'state': 'done',
           'status': 'ok', 'value': 10.0, 'unit': 'psi', 'inference_seconds': 70.0,
           'capture_at': '2026-11-04T10:00:00Z', 'ready_at': '2026-11-04T10:02:00Z',
           'capture_clock': 'local_utc', 'mode': 'live', 'labels_used': False}
    out.update(changes)
    return out


class EvaluationTests(unittest.TestCase):
    def test_review_candidate_does_not_count_as_accepted_accuracy(self):
        result = evaluate([label()], [prediction(status='needs_review', value=None, candidate_value=10.0)])
        a = result['all_targets']
        self.assertEqual(a['strict_accepted_accuracy_all_targets']['fraction'], 0)
        self.assertEqual(a['candidate_accuracy_all_targets']['fraction'], 1)
        self.assertEqual(a['accepted_reading_coverage']['fraction'], 0)
        self.assertFalse(result['qualification']['passes_measured_accuracy_and_timing_gate'])

    def test_missing_error_and_unreadable_never_disappear_from_main_denominator(self):
        labels = [label(1), label(2), label(3), label(4, readable=False, value=None)]
        result = evaluate(labels, [prediction(1), prediction(3, state='error', status='error'),
                                  prediction(4, status='unreadable', value=None)])
        a = result['all_targets']
        self.assertEqual(a['strict_accepted_accuracy_all_targets']['fraction'], .25)
        self.assertEqual(a['strict_accepted_accuracy_readable_targets']['fraction'], 1/3)
        self.assertEqual(a['missing_predictions'], 1)
        self.assertEqual(a['unreadable_detection']['fraction'], 1)
        self.assertEqual(a['inference_deadline']['missing_failed_or_unknown'], 2)
        self.assertEqual(a['inference_deadline']['denominator'], 4)

    def test_units_booleans_nonfinite_and_numeric_strings_are_not_correct(self):
        bad = [prediction(1, value=True), prediction(2, value=float('nan')),
               prediction(3, value='10.0'), prediction(4, unit='PSI'), prediction(5, unit='bar')]
        a = evaluate([label(i) for i in range(1, 6)], bad)['all_targets']
        self.assertEqual(a['strict_accepted_accuracy_all_targets']['correct'], 0)
        self.assertEqual(a['candidate_accuracy_all_targets']['correct'], 0)

    def test_explicit_tolerance_not_clamping_or_relative_error(self):
        a = evaluate([label(1, tolerance=0), label(2, tolerance=0)],
                     [prediction(1, value=10.00001), prediction(2, value=10)])['all_targets']
        self.assertEqual(a['strict_accepted_accuracy_all_targets']['correct'], 1)
        for bad in (None, -1, float('inf'), True):
            with self.assertRaises(ValueError):
                evaluate([label(tolerance=bad)], [prediction()])

    def test_duplicate_attempts_and_same_image_split_leakage_are_rejected(self):
        with self.assertRaisesRegex(ValueError, 'Duplicate prediction'):
            evaluate([label()], [prediction(value=9), prediction(value=10)])
        with self.assertRaisesRegex(ValueError, 'Duplicate label'):
            evaluate([label(), label()], [prediction()])
        with self.assertRaisesRegex(ValueError, 'same image'):
            evaluate([label(split='development'), label(target_id='second-target')], [])

    def test_both_timings_count_strict_deadline_and_unknown_as_unmet(self):
        labels = [label(i) for i in range(1, 5)]
        predictions = [prediction(1, inference_seconds=299.9),
                       prediction(2, inference_seconds=300, ready_at='2026-11-04T10:05:00Z'),
                       prediction(3, inference_seconds=-1, ready_at='2026-11-04T09:59:00Z')]
        a = evaluate(labels, predictions)['all_targets']
        self.assertEqual(a['inference_deadline']['under_300_seconds'], 1)
        self.assertEqual(a['inference_deadline']['at_or_above_300_seconds'], 1)
        self.assertEqual(a['inference_deadline']['missing_failed_or_unknown'], 2)
        self.assertEqual(a['capture_to_ready_deadline']['total_not_demonstrated_under_300'], 3)
        self.assertEqual(a['inference_time_returned_only']['n'], 2)
        self.assertEqual(a['inference_time_returned_only']['p95_nearest_rank_seconds'], 300)

    def test_store_export_uses_completion_time_not_processed_at_start(self):
        job = {'id': 'id-1', 'image_sha256': '%064x' % 1, 'state': 'done', 'mode': 'live',
               'updated': 1762250580, 'metadata': {'timestamp': '2025-11-04T10:00:00Z'},
               'result': {'ok': True, 'worker_wall_seconds': 80,
                          'result': {'element_id': 'gauge-1', 'source_sha256': '%064x' % 1,
                                     'status': 'ok', 'value': 10, 'unit': 'psi',
                                     'processed_at': '2025-11-04T10:00:00Z'}}}
        p = normalize_prediction(job)
        self.assertEqual(p['ready_at'], job['updated'])
        self.assertEqual(p['inference_seconds'], 80)
        self.assertEqual(evaluate([label()], [job])['all_targets']['strict_accepted_accuracy_all_targets']['correct'], 1)
        job['result']['result']['source_sha256'] = '%064x' % 2
        with self.assertRaisesRegex(ValueError, 'checksum'):
            normalize_prediction(job)

    def test_unsynchronized_or_unknown_clock_never_passes_elapsed_deadline(self):
        for clock in ('robot_unsynchronized', 'unknown', None):
            p = prediction(capture_clock=clock, capture_to_result_seconds=20)
            result = evaluate([label()], [p])
            self.assertIsNone(result['targets'][0]['capture_to_ready_seconds'])
            self.assertEqual(result['all_targets']['capture_to_ready_deadline']['missing_failed_or_unknown'], 1)
            self.assertFalse(result['qualification']['gates']['all_held_out_capture_to_ready_under_300_seconds'])

    def test_explicit_worker_latency_uses_known_clock_and_does_not_hide_invalid_measurement(self):
        p = prediction(capture_clock='local_utc', capture_to_result_seconds=250,
                       ready_at='2026-11-04T10:01:00Z')
        result = evaluate([label()], [p])
        self.assertEqual(result['targets'][0]['capture_to_ready_seconds'], 250)
        self.assertEqual(result['targets'][0]['capture_to_ready_basis'], 'worker_measured_capture_to_result')
        p['capture_to_result_seconds'] = -1
        self.assertIsNone(evaluate([label()], [p])['targets'][0]['capture_to_ready_seconds'])

    def test_store_orbit_source_gets_api_clock_but_daq_needs_conversion(self):
        job = {'id': 'id-1', 'image_sha256': '%064x' % 1, 'state': 'done', 'mode': 'live',
               'updated': 1793786460,
               'metadata': {'timestamp': '2026-11-04T10:00:00Z', 'provenance': 'live_orbit'},
               'result': {'ok': True, 'worker_wall_seconds': 30, 'capture_clock': 'unknown',
                          'result': {'element_id': 'gauge-1', 'status': 'ok', 'value': 10, 'unit': 'psi'}}}
        orbit = normalize_prediction(job)
        self.assertEqual(orbit['capture_clock'], 'orbit_api_utc')
        self.assertIsNotNone(evaluate([label()], [job])['targets'][0]['capture_to_ready_seconds'])
        job['metadata']['provenance'] = 'live_daq_store'
        job['metadata']['timestamp_clock'] = 'robot_unsynchronized'
        self.assertIsNone(evaluate([label()], [job])['targets'][0]['capture_to_ready_seconds'])
        job['metadata']['timestamp_clock'] = 'local_utc'
        job['result'].update(capture_clock='local_utc', capture_to_result_seconds=92.4)
        self.assertEqual(evaluate([label()], [job])['targets'][0]['capture_to_ready_seconds'], 92.4)

    def test_unconfigured_job_is_missing_target_failure_not_excluded_label(self):
        job = {'id': 'x', 'image_sha256': '%064x' % 1, 'state': 'blocked',
               'metadata': {}, 'result': None, 'updated': 10, 'mode': 'live'}
        result = evaluate([label()], [job])
        self.assertEqual(result['unmapped_predictions'], 1)
        self.assertEqual(result['all_targets']['strict_accepted_accuracy_all_targets']['denominator'], 1)
        self.assertEqual(result['all_targets']['missing_predictions'], 1)

    def test_extra_predictions_never_inflate_numerator(self):
        a = evaluate([label()], [prediction(1, value=999), prediction(2)])
        self.assertEqual(a['all_targets']['strict_accepted_accuracy_all_targets']['correct'], 0)
        self.assertEqual(a['extra_predictions_not_in_denominator'], 1)

    def test_small_perfect_sample_not_confident_claim(self):
        report = evaluate([label()], [prediction()])
        self.assertTrue(report['qualification']['gates']['held_out_point_estimate_above_85_percent'])
        self.assertFalse(report['qualification']['gates']['held_out_wilson_lower_above_85_percent'])
        self.assertLess(wilson(1, 1)['lower'], .85)

    def test_live_frozen_synthetic_sample_passes_statistics_but_not_orbit_display(self):
        declaration = {'held_out_frozen_before_run': True, 'no_tuning_on_held_out': True,
                       'labels_never_used_as_inference_inputs': True,
                       'representative_missions': True, 'same_deployed_configuration': True,
                       'capture_clocks_synchronized': True, 'declared_by': 'synthetic-test'}
        labels = [label(i) for i in range(1, 101)]
        predictions = [prediction(i) for i in range(1, 101)]
        report = evaluate(labels, predictions, declaration)
        self.assertTrue(report['qualification']['passes_measured_accuracy_and_timing_gate'])
        self.assertFalse(report['qualification']['orbit_native_display_verified'])
        predictions[0]['mode'] = 'fixture'
        self.assertFalse(evaluate(labels, predictions, declaration)['qualification']['passes_measured_accuracy_and_timing_gate'])

    def test_cli_outputs_json_without_overwriting_existing_report(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root/'labels.jsonl').write_text(json.dumps(label())+'\n')
            (root/'jobs.json').write_text(json.dumps([prediction()]))
            args = ['--labels', str(root/'labels.jsonl'), '--predictions', str(root/'jobs.json'),
                    '--output', str(root/'report.json')]
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(args), 0)
            self.assertEqual(json.loads((root/'report.json').read_text())['schema_version'], '1.0')
            with self.assertRaises(FileExistsError):
                main(args)


if __name__ == '__main__':
    unittest.main()
