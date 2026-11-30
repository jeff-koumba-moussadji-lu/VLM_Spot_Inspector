"""Offline acceptance from a real verifier report over synthetic GET fixtures."""
import copy
import datetime
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from mission_inspection.orbit_proof import REPORT_SCHEMA, export_bundle, open_bundle
from mission_inspection.orbit_verify import verify_delivery
from mission_inspection.pilot_acceptance import (DECLARATIONS, FRAME, REFERENCE_SCHEMA, assess,
                                                freeze_cohort, main, snapshot)
from mission_inspection.util import encode, sha, utcnow
import test_orbit_verify as fixture


@unittest.skipUnless(fixture.HAS_SDK, 'Real publisher protobufs required')
class PortableAcceptanceTests(unittest.TestCase):
    tearDown = fixture.OrbitDeliveryTests.tearDown

    def setUp(self):
        fixture.OrbitDeliveryTests.setUp(self)
        # Finish the synthetic accuracy fixture before exporting any evidence.
        job = self.store.job(self.job['id'])
        answer = job['result']
        answer.update(ok=True, provenance={'labels_used': False, 'configuration_hashes': {'runtime.json': 'a' * 64}},
                      adapter_sha256='b' * 64, bridge_sha256='c' * 64,
                      pinned_model_run_id='model-fixture', model_generation_verified=True)
        answer['result'].update(source_sha256=job['image_sha256'], readings_complete=True, source_dimensions=[100, 100])
        self.fields = []
        for index, field in enumerate(answer['result']['readings']):
            left = index * 30
            points = [[left, 0], [left + 20, 0], [left + 20, 20], [left, 20]]
            field.update(kind='digital', role='measurement', reading_marks=[{
                'coordinate_frame': FRAME, 'points': points, 'verified': False}])
            self.fields.append({'reference_id': 'reference-' + str(index), 'kind': 'digital',
                'role': 'measurement', 'readable': True, 'value': field['candidate_value'], 'text': None,
                'unit': field['unit'], 'tolerance': .01, 'box': [left, 0, left + 20, 20]})
        with self.store.connection() as db:
            db.execute('UPDATE jobs SET result=? WHERE id=?', (encode(answer), job['id']))
        self.job = self.store.job(job['id'])
        document = fixture.OrbitDeliveryTests.doc(self)
        document['reader_output'] = answer
        document['readings'] = answer['result']['readings']
        raw = encode(document).encode()
        folder = self.store.root / 'publications' / job['id'] / 'a1'
        (folder / 'document.json').write_bytes(raw)
        self.receipt['artifacts']['metadata']['payload_sha256'] = sha(raw)
        self.receipt['artifacts']['result_json']['payload_sha256'] = sha(raw)
        self.store.set('daq_publish:' + job['id'], self.receipt)
        self.orbit.bodies['/result.json'] = raw
        jobs, _ = snapshot(self.store.root)
        self.scope = {'robot_serial': 'serial-1', 'group_name': 'run_20261105',
                      'capture_id_start': int(self.data_id['id']), 'capture_id_end': int(self.data_id['id']),
                      'orbit_run_uuid': 'run-1'}
        self.cohort = freeze_cohort(jobs, self.scope, 'portable-pilot', 'Fixture operator',
                                   mission_complete=True, collection_complete=True)
        before = datetime.datetime.fromtimestamp(self.job['created'] - 60, datetime.timezone.utc).isoformat()
        self.refs = {'schema': REFERENCE_SCHEMA, 'pilot_id': 'portable-pilot', 'required_kinds': ['digital'],
                     'marks_iou_threshold': .5,
                     'declaration': dict({key: True for key in DECLARATIONS}, declared_by='Fixture reviewer',
                                         prespecified_at=before, capture_clocks_synchronized=False),
                     'images': [{'job_id': job['id'], 'source_sha256': job['image_sha256'], 'split': 'held_out',
                                 'complete': True, 'approved': True, 'approved_by': 'Fixture reviewer', 'fields': self.fields}]}
        self.bundle = self.store.root / 'mission-proof.zip'
        export_bundle(self.store.root, self.bundle, [job['id']])
        with open_bundle(self.bundle) as (evidence, digest):
            self.proof = verify_delivery(self.orbit, evidence, 'run-1', [job['id']], report={
                'schema': REPORT_SCHEMA, 'producer': 'mission_inspection.orbit_proof', 'bundle_sha256': digest,
                'robot_writes': 0, 'orbit_writes': 0, 'live_queue_mutations': 0, 'token_authenticated': True})
        self.assertTrue(self.proof['orbit_api_delivery_verified'])
        self.proof_path = self.store.root / 'orbit-proof-report.json'
        self.save_proof()

    def save_proof(self):
        self.proof_path.write_text(json.dumps(self.proof))

    def assess(self):
        return assess(self.store.root, self.cohort, self.refs, self.bundle, self.proof_path)

    def test_offline_core_can_qualify_with_bound_report_without_queue_mutation(self):
        self.assertIsNone(self.store.get('orbit_delivery:' + self.job['id']))
        report = self.assess()
        self.assertEqual(report['qualification']['status'], 'qualified_extraction_pilot', report['qualification'])
        self.assertEqual(report['images'][0]['orbit']['evidence_source'], 'operator_supplied_portable_verifier_report')
        self.assertEqual(report['portable_orbit_evidence']['live_queue_mutations'], 0)
        self.assertIn('not cryptographically signed', report['portable_orbit_evidence']['trust_basis'])
        self.assertIsNone(self.store.get('orbit_delivery:' + self.job['id']))

    def test_boolean_without_bound_schema_and_artifacts_does_not_qualify(self):
        self.proof = {'orbit_api_delivery_verified': True}
        self.save_proof()
        with self.assertRaises(ValueError):
            self.assess()

    def test_wrong_bundle_run_attempt_and_artifact_hash_are_rejected(self):
        baseline = copy.deepcopy(self.proof)
        edits = [lambda p: p.update(bundle_sha256='d' * 64),
                 lambda p: p.update(run_uuid='other-run'),
                 lambda p: p['jobs'][0].update(attempt=2),
                 lambda p: p['jobs'][0].update(result_json_sha256='d' * 64),
                 lambda p: p['jobs'][0].update(marked_image_sha256='d' * 64),
                 lambda p: p['jobs'][0]['checks'].update(source_association=False)]
        for edit in edits:
            self.proof = copy.deepcopy(baseline)
            edit(self.proof)
            self.save_proof()
            with self.assertRaises(ValueError):
                self.assess()

    def test_changed_current_attempt_or_snapshot_cannot_reuse_proof(self):
        with self.store.connection() as db:
            db.execute('UPDATE jobs SET attempts=2 WHERE id=?', (self.job['id'],))
        with self.assertRaises(ValueError):
            self.assess()
        with self.store.connection() as db:
            db.execute('UPDATE jobs SET attempts=1 WHERE id=?', (self.job['id'],))
        (self.store.root / 'publications' / self.job['id'] / 'a1' / 'marked.jpg').write_bytes(b'changed')
        with self.assertRaises(ValueError):
            self.assess()

    def test_missing_one_portable_argument_is_rejected(self):
        with self.assertRaises(ValueError):
            assess(self.store.root, self.cohort, self.refs, self.bundle)

    def test_duplicate_report_job_is_rejected(self):
        self.proof['jobs'].append(copy.deepcopy(self.proof['jobs'][0]))
        self.save_proof()
        with self.assertRaises(ValueError):
            self.assess()

    def test_failed_json_check_cannot_inherit_local_success(self):
        self.proof['jobs'][0]['checks']['result_json_bytes'] = False
        self.save_proof()
        with self.assertRaises(ValueError):
            self.assess()

    def test_new_session_autofills_freeze_and_records_observation_boundary(self):
        observed = {'at': utcnow(), 'model_run_id': 'model-fixture', 'controller': {
            'session_id': 'current-controller', 'release': '0.7.0', 'configuration_fingerprint': 'f' * 64}}
        self.store.set('unattended_status', observed)
        destination = self.store.root / 'frozen.json'
        with patch('builtins.print'):
            code = main(['--spool', str(self.store.root), '--freeze-cohort', str(destination),
                '--pilot-id', 'session-pilot', '--robot-serial', 'serial-1', '--group-name', 'run_20261105',
                '--capture-start', self.data_id['id'], '--capture-end', self.data_id['id'], '--run-uuid', 'run-1',
                '--declared-by', 'Fixture operator', '--mission-complete', '--collection-complete'])
        self.assertEqual(code, 0)
        frozen = json.loads(destination.read_text())
        self.assertEqual(frozen['session_id'], 'current-controller')
        self.assertEqual(frozen['deployment_observed_at_freeze']['configuration_fingerprint'], 'f' * 64)
        self.assertIn('not historical proof', frozen['deployment_observed_at_freeze']['basis'])
        self.assertEqual(len(frozen['jobs'][0]['execution_identity_sha256']), 64)
        jobs, _ = snapshot(self.store.root)
        with self.assertRaises(ValueError):
            freeze_cohort(jobs, self.scope, 'wrong-session', 'Operator', session_id='not-current',
                          controller_observation=observed)

    def test_changed_recorded_reader_code_fails_frozen_identity_gate(self):
        answer = self.store.job(self.job['id'])['result']
        answer['adapter_sha256'] = '0' * 64
        with self.store.connection() as db:
            db.execute('UPDATE jobs SET result=? WHERE id=?', (encode(answer), self.job['id']))
        report = self.assess()
        self.assertFalse(report['qualification']['gates']['all_frozen_execution_identities_match'])
        self.assertEqual(report['qualification']['status'], 'not_qualified')


if __name__ == '__main__':
    unittest.main()
