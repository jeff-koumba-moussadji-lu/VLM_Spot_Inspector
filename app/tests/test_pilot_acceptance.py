"""Synthetic evidence tests of scoring rules, not live accuracy or Orbit proof."""
import copy
import datetime
import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from mission_inspection.pilot_acceptance import (
    DECLARATIONS, FRAME, KINDS, REFERENCE_SCHEMA, assess, freeze_cohort,
    main, match_fields, observed_scopes, reference_template, snapshot, write_new,
)
from mission_inspection.store import Store


def stamp(seconds):
    return datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc).isoformat()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


class PilotAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.spool = self.root / 'spool'
        self.store = Store(self.spool, disk_reserve=0)
        self.when = time.time() - 1000
        self.scope = {'robot_serial': 'TEST-ROBOT', 'group_name': 'held-out-mission',
                      'capture_id_start': 1, 'capture_id_end': 100,
                      'orbit_run_uuid': 'fixture-orbit-run'}
        self.references = []
        self.identities = []
        for kind in KINDS:
            self.add_job(kind)
        self.freeze()

    def add_job(self, kind='digital', state='done', count=1):
        capture = len(self.identities) + 1
        # Store recognizes the signature; byte checks are the subject here, not decoding.
        original = b'\x89PNG\r\n\x1a\nsynthetic-evidence-' + str(capture).encode()
        data_id = {'id': capture, 'channel': 'spot-cam-ptz', 'data_name': 'original',
                   'action_id': {'group_name': self.scope['group_name'], 'action_name': 'Inspection',
                                 'timestamp': stamp(self.when)}}
        metadata = {'provenance': 'live_daq_store', 'group_name': self.scope['group_name'],
                    'robot_capture_id': capture, 'data_id': data_id,
                    'timestamp': stamp(self.when), 'timestamp_clock': 'local_utc'}
        ident, _ = self.store.enqueue('spot:TEST-ROBOT:epoch:' + str(capture), original, metadata, mode='live')
        self.identities.append(ident)
        fields, expected = [], []
        for index in range(count):
            field_id = 'field-%d' % index
            region = [10 + index*40, 10, 40 + index*40, 40]
            points = [[region[0], region[1]], [region[2], region[1]], [region[2], region[3]], [region[0], region[3]]]
            fields.append({'field_id': field_id, 'kind': kind, 'role': 'measurement', 'status': 'needs_review',
                           'value': None, 'candidate_value': None if kind == 'text' else 12.5,
                           'candidate_text': 'RUN' if kind == 'text' else None,
                           'unit': None if kind == 'text' else 'bar',
                           'reading_marks': [{'field_id': field_id, 'coordinate_frame': FRAME,
                                              'points': points, 'verified': False, 'evidence': 'model_localized_unverified'}]})
            expected.append({'reference_id': 'reference-%d' % index, 'kind': kind, 'role': 'measurement',
                             'readable': True, 'value': None if kind == 'text' else 12.5,
                             'text': 'RUN' if kind == 'text' else None,
                             'unit': None if kind == 'text' else 'bar', 'tolerance': .1, 'box': region})
        answer = {'ok': True, 'provenance': {'labels_used': False}, 'worker_wall_seconds': 120.0,
                  'queue_wait_seconds': 25.0, 'completed_at': stamp(self.when+145),
                  'result': {'source_sha256': digest(original), 'readings': fields,
                             'readings_complete': True, 'source_dimensions': [1000, 200]}}
        with self.store.connection() as db:
            db.execute('UPDATE jobs SET attempts=1,state=?,created=?,updated=?,result=? WHERE id=?',
                       (state, self.when, self.when+145, json.dumps(answer) if state == 'done' else None, ident))
        self.references.append({'job_id': ident, 'source_sha256': digest(original), 'split': 'held_out',
                                'complete': True, 'approved': True, 'approved_by': 'Independent fixture reviewer',
                                'fields': expected})
        if state == 'done':
            self.publication(ident)
        return ident

    def publication(self, ident):
        job = self.store.job(ident)
        marked = b'fixture-annotated-JPEG-' + ident.encode()
        folder = self.spool / 'publications' / ident / ('a' + str(job['attempts']))
        folder.mkdir(parents=True, exist_ok=True)
        document = {'job_id': ident, 'source_image_sha256': job['image_sha256'],
                    'source_data_id': job['metadata']['data_id'], 'reader_output': job['result'],
                    'derived_image_sha256': digest(marked)}
        raw = json.dumps(document).encode()
        (folder / 'document.json').write_bytes(raw)
        (folder / 'marked.jpg').write_bytes(marked)
        artifacts = {key: {'state': 'confirmed', 'payload_sha256': value,
                           'data_name': ident + '-a' + str(job['attempts']), 'robot_capture_id': 500}
                     for key, value in (('metadata', digest(raw)), ('marked_image', digest(marked)))}
        self.store.set('daq_publish:' + ident, {'state': 'stored_on_robot', 'artifacts': artifacts})
        self.store.set('orbit_delivery:' + ident, {'job_id': ident, 'attempt': job['attempts'],
                        'source_image_sha256': job['image_sha256'], 'status': 'verified',
                        'orbit_api_delivery_verified': True, 'run_uuid': self.scope['orbit_run_uuid'],
                        'document_sha256': digest(raw), 'verified_at': stamp(self.when+900),
                        'checks': {key: True for key in ('local_receipts_and_bytes', 'original_bytes',
                                                       'metadata_content', 'source_association', 'marked_bytes')}})

    def freeze(self):
        jobs, _ = snapshot(self.spool)
        self.cohort = freeze_cohort(jobs, self.scope, 'fixture-pilot', 'Fixture operator',
                                   mission_complete=True, collection_complete=True)
        self.refs = {'schema': REFERENCE_SCHEMA, 'pilot_id': 'fixture-pilot', 'required_kinds': list(KINDS),
                     'marks_iou_threshold': .5, 'images': self.references,
                     'declaration': dict({key: True for key in DECLARATIONS}, declared_by='Fixture operator',
                                         prespecified_at=stamp(self.when-60), capture_clocks_synchronized=True)}

    def change_fields(self, ident, change):
        job = self.store.job(ident)
        answer = job['result']
        change(answer['result']['readings'])
        with self.store.connection() as db:
            db.execute('UPDATE jobs SET result=? WHERE id=?', (json.dumps(answer), ident))
        self.publication(ident)

    def test_candidate_extraction_qualifies_with_review_required_and_separate_timings(self):
        report = assess(self.spool, self.cohort, self.refs)
        self.assertEqual(report['qualification']['status'], 'qualified_extraction_pilot', report['qualification'])
        self.assertTrue(report['review_required'])
        self.assertFalse(report['qualification']['autonomous_decisions_qualified'])
        self.assertEqual(report['held_out']['joint_extraction_quality']['fraction'], 1)
        self.assertEqual(report['held_out']['strict_accepted_accuracy']['fraction'], 0)
        self.assertEqual(report['timing']['inference']['max_seconds'], 120)
        self.assertEqual(report['timing']['queue_wait']['max_seconds'], 25)
        self.assertEqual(report['timing']['capture_to_verified_orbit_api']['max_seconds'], 900)
        self.assertEqual(report['native_orbit_ui']['status'], 'not_verified')
        self.assertEqual(len(report['cohort_canonical_json_sha256']), 64)
        self.assertEqual(len(report['references_canonical_json_sha256']), 64)

    def test_no_labels_is_unmeasured_not_a_zero_denominator_pass(self):
        report = assess(self.spool, self.cohort)
        self.assertEqual(report['accuracy_status'], 'not_measured')
        self.assertIsNone(report['held_out']['joint_extraction_quality']['fraction'])
        self.assertEqual(report['qualification']['status'], 'not_qualified')
        self.assertEqual(report['cohort']['images'], 3)

    def test_blank_template_contains_no_predictions_or_expected_values(self):
        jobs, _ = snapshot(self.spool)
        template = reference_template(self.cohort, jobs)
        self.assertTrue(all(image['fields'] == [] and not image['approved'] for image in template['images']))
        self.assertNotIn('12.5', json.dumps(template))
        self.assertNotIn('RUN', json.dumps(template))
        self.assertTrue(all(image['original_image_path'].startswith('images/') for image in template['images']))
        report = assess(self.spool, self.cohort, template)
        self.assertEqual(report['accuracy_status'], 'not_measured')
        self.assertEqual(report['qualification']['status'], 'not_qualified')

    def test_scope_preview_is_observed_only_and_includes_blocked_images(self):
        self.add_job(state='blocked')
        jobs, _ = snapshot(self.spool)
        preview = observed_scopes(jobs)
        self.assertEqual(len(preview), 1)
        self.assertEqual(preview[0]['observed_images'], 4)
        self.assertEqual(preview[0]['states']['blocked'], 1)
        self.assertEqual(preview[0]['observed_capture_id_min'], 1)
        self.assertEqual(preview[0]['observed_capture_id_max'], 4)
        with patch('builtins.print') as printed:
            self.assertEqual(main(['--spool', str(self.spool), '--list-scopes']), 0)
        result = json.loads(printed.call_args[0][0])
        self.assertFalse(result['qualified'])
        self.assertIn('Confirm final mission boundaries', result['note'])

    def test_missing_and_failed_jobs_remain_in_field_and_time_denominators(self):
        ident = self.add_job(state='blocked')
        self.freeze()
        report = assess(self.spool, self.cohort, self.refs)
        self.assertEqual(report['held_out']['joint_extraction_quality']['denominator'], 4)
        self.assertEqual(report['held_out']['joint_extraction_quality']['fraction'], .75)
        self.assertEqual(report['held_out']['missing_predictions'], 1)
        self.assertEqual(report['timing']['missing_or_failed_inference_times'], 1)
        with self.store.connection() as db:
            db.execute('DELETE FROM jobs WHERE id=?', (ident,))
        report = assess(self.spool, self.cohort, self.refs)
        self.assertEqual(report['held_out']['joint_extraction_quality']['denominator'], 4)
        self.assertIn(ident, report['cohort']['outside_scope_or_missing_jobs'])

    def test_omitted_local_capture_prevents_success_only_selection(self):
        omitted = self.cohort['jobs'].pop()
        self.refs['images'] = [row for row in self.refs['images'] if row['job_id'] != omitted['job_id']]
        report = assess(self.spool, self.cohort, self.refs)
        self.assertIn(omitted['job_id'], report['cohort']['omitted_local_jobs'])
        self.assertFalse(report['qualification']['gates']['full_local_capture_scope_included'])

    def test_unsupported_unattempted_capture_is_retained_as_failure(self):
        ident = self.add_job(state='unsupported')
        with self.store.connection() as db:
            db.execute('UPDATE jobs SET attempts=0 WHERE id=?', (ident,))
        self.freeze()
        report = assess(self.spool, self.cohort, self.refs)
        self.assertEqual(report['cohort']['images'], 4)
        self.assertEqual(report['held_out']['joint_extraction_quality']['denominator'], 4)
        self.assertFalse(next(row for row in report['images'] if row['job_id'] == ident)['returned'])

    def test_missing_annotations_or_unknown_marks_dimensions_cannot_qualify(self):
        self.refs['images'] = self.references[:-1]
        report = assess(self.spool, self.cohort, self.refs)
        self.assertFalse(report['qualification']['gates']['all_cohort_references_complete_and_approved'])
        self.refs['images'] = self.references
        ident = self.identities[0]
        job = self.store.job(ident)
        del job['result']['result']['source_dimensions']
        with self.store.connection() as db:
            db.execute('UPDATE jobs SET result=? WHERE id=?', (json.dumps(job['result']), ident))
        self.publication(ident)
        report = assess(self.spool, self.cohort, self.refs)
        self.assertFalse(next(row for row in report['images'] if row['job_id'] == ident)['source_dimensions_recorded'])
        self.assertEqual(report['held_out']['joint_extraction_accuracy']['correct'], 2)

    def test_reference_region_outside_original_dimensions_is_rejected(self):
        self.references[0]['fields'][0]['box'] = [0, 0, 5000, 5000]
        with self.assertRaisesRegex(ValueError, 'outside recorded original'):
            assess(self.spool, self.cohort, self.refs)

    def test_stale_attempt_cannot_substitute_a_later_success(self):
        ident = self.identities[0]
        with self.store.connection() as db:
            db.execute('UPDATE jobs SET attempts=2 WHERE id=?', (ident,))
        report = assess(self.spool, self.cohort, self.refs)
        image = next(row for row in report['images'] if row['job_id'] == ident)
        self.assertFalse(image['identity_current'])
        self.assertFalse(image['orbit']['verified'])
        self.assertEqual(report['held_out']['joint_extraction_quality']['fraction'], 2/3)

    def test_unreadable_abstention_is_separate_and_does_not_inflate_accuracy(self):
        self.references[0]['fields'][0].update(readable=False, value=None, text=None)
        self.change_fields(self.identities[0], lambda rows: rows[0].update(status='unreadable', candidate_value=None))
        report = assess(self.spool, self.cohort, self.refs)
        self.assertEqual(report['held_out']['correct_unreadable_abstentions'], 1)
        self.assertEqual(report['held_out']['joint_extraction_quality']['fraction'], 2/3)

    def test_wrong_type_unit_and_marks_each_fail_joint_quality(self):
        analog, digital, text_id = self.identities
        self.change_fields(analog, lambda rows: rows[0].update(kind='digital'))
        self.change_fields(digital, lambda rows: rows[0].update(unit='Bar'))
        self.change_fields(text_id, lambda rows: rows[0].update(reading_marks=[]))
        report = assess(self.spool, self.cohort, self.refs)
        self.assertEqual(report['held_out']['joint_extraction_quality']['fraction'], 0)

    def test_matching_uses_geometry_not_values_and_duplicate_regions_are_ambiguous(self):
        a = self.references[0]['fields'][0]
        predictions = self.store.job(self.identities[0])['result']['result']['readings']
        other = copy.deepcopy(predictions[0])
        other['candidate_value'] = 999
        self.assertEqual(match_fields([a], predictions + [other]), {})

    def test_spurious_predictions_increase_quality_denominator(self):
        def extra(rows):
            field = copy.deepcopy(rows[0])
            field['field_id'] = 'spurious'
            field['reading_marks'][0].update(field_id='spurious', points=[[80,80],[90,80],[90,90],[80,90]])
            rows.append(field)
        self.change_fields(self.identities[1], extra)
        report = assess(self.spool, self.cohort, self.refs)
        self.assertEqual(report['held_out']['spurious_predictions'], 1)
        self.assertEqual(report['held_out']['joint_extraction_quality']['fraction'], .75)

    def test_exactly_85_percent_is_not_above_85_percent(self):
        # One 20-field digital image gives exact 17/20, with all other evidence valid.
        for ident in self.identities:
            with self.store.connection() as db:
                db.execute('DELETE FROM jobs WHERE id=?', (ident,))
        self.references = []
        ident = self.add_job(count=20)
        self.freeze()
        self.refs['required_kinds'] = ['digital']
        self.change_fields(ident, lambda rows: [row.update(candidate_value=99) for row in rows[:3]])
        report = assess(self.spool, self.cohort, self.refs)
        self.assertEqual(report['held_out']['joint_extraction_quality']['fraction'], .85)
        self.assertFalse(report['qualification']['gates']['held_out_joint_accuracy_strictly_above_85_percent'])

    def test_300_seconds_fails_inference_deadline_and_unknown_clock_does_not_guess_delivery_time(self):
        ident = self.identities[0]
        job = self.store.job(ident)
        answer = job['result']
        answer['worker_wall_seconds'] = 300
        meta = job['metadata']
        meta['timestamp_clock'] = 'robot_unsynchronized'
        with self.store.connection() as db:
            db.execute('UPDATE jobs SET result=?,metadata=? WHERE id=?', (json.dumps(answer), json.dumps(meta), ident))
        self.publication(ident)
        report = assess(self.spool, self.cohort, self.refs)
        self.assertFalse(report['qualification']['gates']['all_images_measured_inference_under_300_seconds'])
        self.assertEqual(report['timing']['capture_to_orbit_unknown'], 1)

    def test_tampered_publication_and_stale_orbit_receipt_are_not_delivery_proof(self):
        ident = self.identities[0]
        (self.spool / 'publications' / ident / 'a1' / 'marked.jpg').write_bytes(b'changed')
        other = self.identities[1]
        receipt = self.store.get('orbit_delivery:' + other)
        receipt['attempt'] = 2
        self.store.set('orbit_delivery:' + other, receipt)
        report = assess(self.spool, self.cohort, self.refs)
        self.assertEqual(sum(row['orbit']['verified'] for row in report['images']), 1)
        self.assertFalse(report['qualification']['gates']['all_images_have_exact_orbit_api_artifacts'])

    def test_metadata_only_receipt_cannot_claim_marked_image_delivery(self):
        ident = self.identities[0]
        receipt = self.store.get('daq_publish:' + ident)
        del receipt['artifacts']['marked_image']
        self.store.set('daq_publish:' + ident, receipt)
        report = assess(self.spool, self.cohort, self.refs)
        self.assertFalse(next(row for row in report['images'] if row['job_id'] == ident)['orbit']['verified'])

    def test_unknown_label_provenance_and_posthoc_prespecification_do_not_qualify(self):
        ident = self.identities[0]
        job = self.store.job(ident)
        del job['result']['provenance']['labels_used']
        with self.store.connection() as db:
            db.execute('UPDATE jobs SET result=? WHERE id=?', (json.dumps(job['result']), ident))
        self.publication(ident)
        self.refs['declaration']['prespecified_at'] = stamp(self.when+1)
        report = assess(self.spool, self.cohort, self.refs)
        self.assertFalse(report['qualification']['gates']['labels_explicitly_unused_by_all_workers'])
        self.assertFalse(report['qualification']['gates']['declared_prespecification_precedes_cohort_collection'])

    def test_manual_ui_attestation_is_separate_from_api_checks(self):
        self.refs['orbit_ui_reviews'] = [dict(entry, run_uuid=self.scope['orbit_run_uuid'], reviewed_by='Fixture observer',
                                             reviewed_at=stamp(self.when+950), original_visible=True,
                                             reading_metadata_visible=True, marked_image_visible=True) for entry in self.cohort['jobs']]
        report = assess(self.spool, self.cohort, self.refs)
        self.assertEqual(report['native_orbit_ui']['status'], 'operator_attested')
        self.assertTrue(all(row['orbit']['verified'] for row in report['images']))

    def test_assessment_does_not_write_database_and_outputs_are_private_new_files(self):
        before = (self.spool / 'queue.sqlite3').read_bytes()
        assess(self.spool, self.cohort, self.refs)
        self.assertEqual((self.spool / 'queue.sqlite3').read_bytes(), before)
        absent = self.root / 'not-created'
        with self.assertRaises(ValueError):
            snapshot(absent)
        self.assertFalse(absent.exists())
        out = self.root / 'report.json'
        write_new(out, {'status': 'not_qualified'})
        self.assertEqual(out.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(FileExistsError):
            write_new(out, {})

    def test_cli_no_references_emits_not_qualified_and_keeps_originals_unchanged(self):
        cohort = self.root / 'cohort.json'
        output = self.root / 'acceptance.json'
        write_new(cohort, self.cohort)
        with patch('builtins.print'):
            code = main(['--spool', str(self.spool), '--cohort', str(cohort), '--output', str(output)])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(output.read_text())['accuracy_status'], 'not_measured')


if __name__ == '__main__':
    unittest.main()
