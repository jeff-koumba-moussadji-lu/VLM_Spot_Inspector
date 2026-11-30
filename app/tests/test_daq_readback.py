"""Real protobuf roundtrips, exact byte checks and no duplicate writes."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import patch

from mission_inspection.daq_publish import PUBLICATION_CONTRACT, PublicationUncertain, publish_job, receipts, _build_payloads
from mission_inspection.daq_readback import verify_publication, readback_jobs, backfill_readbacks
from mission_inspection.store import Store
from mission_inspection.util import encode, sha

try:
    from bosdyn.api import data_acquisition_pb2 as da, data_acquisition_store_pb2 as pb
    from google.protobuf.json_format import MessageToDict, ParseDict
except ImportError:
    pb = None

PNG = (Path(__file__).parents[1] / 'examples/transport_fixture.png').read_bytes()


class StrictDAQ:
    def __init__(self, fail_after_accept=None, inclusive=True, page_size=100):
        self.records, self.writes, self.queries = [], [], []
        self.fail_after_accept, self.inclusive, self.page_size = fail_after_accept, inclusive, page_size

    def query_max_capture_id(self, timeout=15):
        return max([int(x.data_id.id) for x in self.records] + [1702406651650816351])

    def _store(self, kind, payload, ident):
        row = pb.QueryStoredCaptureResult()
        row.data_id.CopyFrom(ident)
        row.data_id.id = self.query_max_capture_id() + 1
        getattr(row, kind).CopyFrom(payload)
        row = pb.QueryStoredCaptureResult.FromString(row.SerializeToString())
        self.records.append(row)
        self.writes.append((kind, row.data_id.id))
        if len(self.writes) == self.fail_after_accept:
            raise TimeoutError('reply lost after the robot accepted the artifact')
        return N(id=row.data_id.id)

    def store_image(self, data, ident, timeout=30):
        return self._store('image', data, ident)

    def store_metadata(self, data, ident, timeout=30):
        return self._store('metadata', data, ident)

    def store_data(self, data, ident, file_extension=None, timeout=30):
        assert file_extension == 'json'
        return self._store('data', pb.StoredCapturedData(data=data, file_extension=file_extension), ident)

    def query_stored_captures(self, query):
        self.queries.append(copy.deepcopy(query))
        response = pb.QueryStoredCapturesResponse(max_capture_id=self.query_max_capture_id())
        for row in sorted(self.records, key=lambda x: int(x.data_id.id)):
            kind = row.WhichOneof('result')
            flag = {'image': 'include_images', 'metadata': 'include_metadata', 'data': 'include_data',
                    'large_data': 'include_large'}[kind]
            if not getattr(query, flag):
                continue
            if query.channels and row.data_id.channel not in query.channels:
                continue
            if query.action_ids and not any(row.data_id.action_id == a for a in query.action_ids):
                continue
            if row.data_id.id < query.captures_from_id or (not self.inclusive and row.data_id.id == query.captures_from_id):
                continue
            out = response.results.add()
            if query.only_include_identifiers:
                out.data_id.CopyFrom(row.data_id)
            else:
                out.CopyFrom(row)
            if len(response.results) == self.page_size:
                break
        return pb.QueryStoredCapturesResponse.FromString(response.SerializeToString())


@unittest.skipUnless(pb, 'Real SDK protobufs required')
class ReadbackTests(unittest.TestCase):
    def setUp(self):
        # The original three-record transport contract. The Orbit Key Results record added in 1.2.4 is
        # tested in test_v124.py and test_v140.py.
        _kr = patch('mission_inspection.daq_publish.orbit_key_results', return_value=[])
        _kr.start()
        self.addCleanup(_kr.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name, disk_reserve=0)
        self.did = {'id': '1702406651650816351', 'channel': 'spot-cam-ptz', 'data_name': '',
                    'action_id': {'group_name': 'new-mission', 'action_name': 'new-instrument',
                                  'timestamp': '2026-11-04T23:26:17.279260424Z'}}
        ident, _ = self.store.enqueue('spot:SERIAL:epoch:' + self.did['id'], PNG,
            {'data_id': self.did, 'robot_capture_id': int(self.did['id']), 'provenance': 'live_daq_store'}, 'live')
        self.store.claim(['live'])
        marked = self.store.root / 'annotation.png'
        marked.write_bytes(PNG)
        self.answer = {'worker_wall_seconds': 2, 'source_capture': {'metadata': {
            'robot_capture_id': int(self.did['id']), 'data_id': self.did}},
            'result': {'status': 'needs_review', 'marked_image_path': 'annotation.png',
                       'readings': [{'field_id': 'field-1', 'candidate_value': 45.21, 'unit': 'A',
                                     'status': 'needs_review', 'value': None}]}}
        self.store.finish(ident, 'done', self.answer)
        self.job = self.store.job(ident)
        self.client = StrictDAQ()

    def publish(self):
        return publish_job(self.store, self.client, self.job, 'SERIAL')

    def verify(self, reconcile=True):
        return verify_publication(self.store, self.client, self.job, 'SERIAL', reconcile,
                                  page=self.client.query_stored_captures)

    def test_three_real_proto_artifacts_and_exact_readback(self):
        receipt = self.publish()
        self.assertEqual(len(self.client.writes), 3)
        self.assertEqual(set(receipt['artifacts']), {'marked_image', 'metadata', 'result_json'})
        self.assertTrue(all(isinstance(x['robot_capture_id'], str) for x in receipt['artifacts'].values()))
        report = self.verify()
        self.assertTrue(report['robot_identifiers_verified'])
        self.assertTrue(report['robot_content_verified'])
        self.assertTrue(report['requested_artifacts_complete'])
        self.assertFalse(report['native_orbit_verified'])
        self.assertEqual(len(self.client.writes), 3)
        self.assertEqual(readback_jobs(self.store), [])
        for query in self.client.queries:
            self.assertTrue(all(getattr(query, flag) for flag in ('include_images', 'include_metadata', 'include_data', 'include_large')))
        associated = self.client.records[1].metadata
        body = self.client.records[2].data.data
        document = json.loads(body)
        self.assertEqual(document['source_data_id']['id'], self.did['id'])
        self.assertEqual(document['reader_output']['source_capture']['metadata']['robot_capture_id'], self.did['id'])
        self.assertEqual(associated.reference_id.id, int(self.did['id']))
        self.assertEqual(associated.reference_id.action_id.timestamp.nanos, 279260424)
        self.assertEqual(document['readings'][0]['candidate_value'], 45.21)
        self.assertEqual(document['readings'][0]['unit'], 'A')
        self.assertIsNone(document['readings'][0]['value'])
        self.assertEqual(sha(body), receipt['artifacts']['result_json']['payload_sha256'])
        self.assertEqual(document['publication_contract'], PUBLICATION_CONTRACT)

    def test_accepted_timeout_recovered_without_duplicate_or_repeating_unattempted(self):
        self.client.fail_after_accept = 2
        with self.assertRaises(PublicationUncertain):
            self.publish()
        self.store.publication_disposition(self.job['id'], 'uncertain')
        proof = self.verify()
        self.assertEqual(proof['reconciled_artifacts'], ['metadata'])
        self.assertFalse(proof['robot_content_verified'])
        self.assertEqual(self.store.publication_summary()['states'], {'pending': 1})
        self.client.fail_after_accept = None
        self.publish()
        self.assertEqual([k for k, _ in self.client.writes], ['image', 'metadata', 'data'])
        self.assertTrue(self.verify()['requested_artifacts_complete'])
        self.publish()
        self.assertEqual(len(self.client.writes), 3)

    def test_lost_local_ack_after_last_write_recovers_unique_ids(self):
        self.publish()
        report = receipts(self.store, self.job['id'])
        for item in report['artifacts'].values():
            item['state'] = 'pending'
            item.pop('robot_capture_id')
        report.pop('state')
        self.store.set('daq_publish:' + self.job['id'], report)
        proof = self.verify()
        self.assertEqual(set(proof['reconciled_artifacts']), {'marked_image', 'metadata', 'result_json'})
        self.assertTrue(proof['requested_artifacts_complete'])
        self.assertTrue(all(x['confirmation_basis'] == 'unique_exact_daq_content_readback'
                            for x in receipts(self.store, self.job['id'])['artifacts'].values()))
        self.publish()
        self.assertEqual(len(self.client.writes), 3)

    def test_missing_uncertain_write_never_authorizes_resubmission(self):
        self.client.fail_after_accept = 1
        with self.assertRaises(PublicationUncertain):
            self.publish()
        self.client.records.clear()
        proof = self.verify()
        self.assertFalse(proof['robot_content_verified'])
        self.assertEqual(proof['artifacts']['marked_image']['state'], 'missing')
        with self.assertRaises(PublicationUncertain):
            self.publish()
        self.assertEqual(len(self.client.writes), 1)

    def test_duplicate_full_identity_is_ambiguous_even_when_bytes_match(self):
        self.publish()
        duplicate = copy.deepcopy(self.client.records[0])
        duplicate.data_id.id = self.client.query_max_capture_id() + 1
        self.client.records.append(duplicate)
        report = self.verify()
        self.assertFalse(report['robot_content_verified'])
        self.assertEqual(report['artifacts']['marked_image']['state'], 'ambiguous')

    def test_different_image_bytes_or_json_bytes_fail(self):
        self.publish()
        self.client.records[0].image.image.data += b'different'
        self.client.records[2].data.data += b' '
        report = self.verify()
        self.assertEqual(report['artifacts']['marked_image']['state'], 'mismatch')
        self.assertEqual(report['artifacts']['result_json']['state'], 'mismatch')
        self.assertTrue(report['artifacts']['metadata']['content_verified'])
        self.assertFalse(report['requested_artifacts_complete'])

    def test_wrong_associated_source_and_large_id_float_loss_fail(self):
        self.publish()
        self.client.records[1].metadata.reference_id.id += 1
        report = self.verify()
        self.assertEqual(report['artifacts']['metadata']['state'], 'mismatch')
        self.client.records[1].metadata.reference_id.id -= 1
        data = MessageToDict(self.client.records[1].metadata.metadata.data)
        data['project_gauge_ai']['source_data_id']['id'] = float(self.did['id'])
        self.client.records[1].metadata.metadata.data.Clear()
        self.client.records[1].metadata.metadata.data.update(data)
        self.assertEqual(self.verify()['artifacts']['metadata']['state'], 'mismatch')

    def test_one_item_pages_work_for_both_cursor_semantics(self):
        self.publish()
        for inclusive in (True, False):
            self.client.inclusive = inclusive
            self.client.page_size = 1
            with self.subTest(inclusive=inclusive):
                self.assertTrue(self.verify()['robot_content_verified'])

    def test_read_only_mode_does_not_repair_pending_receipt(self):
        self.client.fail_after_accept = 1
        with self.assertRaises(PublicationUncertain):self.publish()
        before = receipts(self.store, self.job['id'])
        proof = self.verify(reconcile=False)
        self.assertTrue(proof['artifacts']['marked_image']['content_verified'])
        self.assertEqual(receipts(self.store, self.job['id']), before)
        self.assertEqual(proof['reconciled_artifacts'], [])

    def test_repeated_confirmed_publish_preserves_prior_content_proof(self):
        self.publish()
        self.assertTrue(self.verify()['robot_content_verified'])
        self.publish()
        self.assertTrue(receipts(self.store, self.job['id'])['robot_content_verified'])
        self.assertEqual(readback_jobs(self.store), [])
        self.assertEqual(len(self.client.writes), 3)

    def test_wrong_robot_cannot_reconcile(self):
        self.publish()
        with self.assertRaises(ValueError):
            verify_publication(self.store, self.client, self.job, 'OTHER', page=self.client.query_stored_captures)
        self.assertEqual(self.client.queries, [])

    def test_snapshot_and_annotation_changes_are_preserved_and_rejected(self):
        self.publish()
        (self.store.root / 'annotation.png').write_bytes(PNG + b'changed')
        with self.assertRaises(RuntimeError):self.publish()
        self.assertEqual(len(self.client.writes), 3)

    def test_legacy_frozen_two_artifact_contract_is_never_retrofitted(self):
        payloads = _build_payloads(self.store, self.job, self.did, self.answer)
        folder = self.store.root / 'publications' / self.job['id'] / 'a1'
        doc = json.loads((folder / 'document.json').read_bytes())
        for key in ('publication_contract', 'attempt', 'result_file_channel', 'result_file_data_name',
                    'annotation_source_sha256', 'large_integer_encoding'):
            doc.pop(key, None)
        doc['reader_output'] = self.answer
        (folder / 'document.json').write_bytes(encode(doc).encode())
        report = self.publish()
        self.assertEqual(set(report['artifacts']), {'marked_image', 'metadata'})
        self.assertEqual(len(self.client.writes), 2)
        self.assertFalse(report['requested_artifacts_complete'])
        self.publish()
        self.assertEqual(len(self.client.writes), 2)
        # Legacy Struct overflow is not disguised as exact content proof.
        self.assertFalse(self.verify()['robot_content_verified'])

    def test_snapshot_document_commit_follows_marked_bytes(self):
        from mission_inspection.util import atomic_bytes
        order = []
        def fail_document(path, data):
            order.append(path.name)
            if path.name == 'document.json':
                raise OSError('local document write interrupted before commit')
            atomic_bytes(path, data)
        with patch('mission_inspection.daq_publish.atomic_bytes', side_effect=fail_document):
            with self.assertRaises(OSError):self.publish()
        self.assertEqual(order, ['marked.jpg', 'document.json'])
        self.assertEqual(self.client.writes, [])
        self.assertEqual(receipts(self.store, self.job['id'])['artifacts'], {})
        self.publish()
        self.assertTrue(self.verify()['requested_artifacts_complete'])

    def test_current_publications_are_not_starved_by_historical_backfill(self):
        self.publish()
        with self.store.connection() as db:
            db.execute('UPDATE daq_readback_queue SET priority=1,next_check=0')
            db.execute("INSERT INTO daq_readback_queue VALUES ('not-a-real-job',1,'pending',0,NULL,NULL,1)")
        from mission_inspection.daq_readback import schedule_readback
        other_id, _ = self.store.enqueue('spot:SERIAL:epoch:88', PNG, {'provenance': 'live_daq_store'}, 'live')
        self.store.claim(['live'])
        self.store.finish(other_id, 'done', {'result': {}})
        schedule_readback(self.store, self.store.job(other_id))
        self.assertEqual(readback_jobs(self.store)[0]['id'], other_id)

    def test_legacy_receipts_are_backfilled_once_not_resubmitted(self):
        self.publish()
        with self.store.connection() as db:db.execute('DELETE FROM daq_readback_queue')
        backfill_readbacks(self.store)
        self.assertEqual(len(readback_jobs(self.store)), 1)
        self.verify()
        backfill_readbacks(self.store)
        self.assertEqual(readback_jobs(self.store), [])


if __name__ == '__main__':
    unittest.main()
