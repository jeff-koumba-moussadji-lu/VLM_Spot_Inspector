"""Version 1.2.4: Orbit Key Results written after the photo, so the robot never waits.

Proven on the robot and in Orbit on 23 Nov 2026 (KEYRESULT_TEST form B): Orbit shows key results
stored as associated metadata that refers to the inspection photo, nested as
{"metadata": {"key_results": [...]}}. Kit 1.1.1 wrote them flat next to the document and Orbit
ignored them.
"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]

from mission_inspection import key_results   # noqa: E402
from mission_inspection.daq_publish import PublicationUncertain, publish_job, receipts, _build_payloads   # noqa: E402
from mission_inspection.store import Store   # noqa: E402
from mission_inspection.util import atomic_json   # noqa: E402

try:
    from bosdyn.api import data_acquisition_pb2 as da   # noqa: F401
    from google.protobuf.json_format import MessageToDict, ParseDict
    from test_daq_readback import StrictDAQ
    from mission_inspection.daq_readback import verify_publication, readback_jobs
    SDK = True
except ImportError:
    SDK = False

PNG = (ROOT / 'examples/transport_fixture.png').read_bytes()


def reading(label, value, unit, status='ok'):
    return {'field_id': 'field-x', 'label': label, 'value': value if status == 'ok' else None,
            'candidate_value': None if status == 'ok' else value, 'unit': unit, 'status': status}


class Shape(unittest.TestCase):
    def test_record_is_nested_under_metadata(self):
        items = [{'name': 'Pressure', 'value': 104.3, 'units': 'psi', 'roi': 'Gauge AI'}]
        self.assertEqual(key_results.orbit_record(items), {'metadata': {'key_results': items}})

    def test_one_heading_and_unique_names(self):
        row = {'readings': [reading('Display value', 930, None), reading('Display value', 69, None),
                            reading('Pressure', 5.93, 'bar', 'needs_review')]}
        out = key_results.from_result(row)
        self.assertEqual([(k['name'], k['value'], k['roi']) for k in out],
                         [('Display value', 930.0, 'Gauge AI'), ('Display value 2', 69.0, 'Gauge AI'),
                          ('Pressure', 5.93, 'Gauge AI'), ('Reading status', 0.0, 'Gauge AI')])   # 1.4.0: REVIEW values too


@unittest.skipUnless(SDK, 'Real SDK protobufs required')
class Publication(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name, disk_reserve=0)
        self.did = {'id': '1702406651650816351', 'channel': 'spot-cam-ptz', 'data_name': '',
                    'action_id': {'group_name': '2026-11-23T194231Z_OC19MapJeff', 'action_name': 'Spot Cam - PTZ - 3',
                                  'timestamp': '2026-11-23T19:47:36.413508427Z'}}
        self.client = StrictDAQ()

    def job(self, readings, status='ok'):
        ident, _ = self.store.enqueue('spot:SERIAL:epoch:' + self.did['id'], PNG,
            {'data_id': self.did, 'robot_capture_id': int(self.did['id']), 'provenance': 'live_daq_store'}, 'live')
        self.store.claim(['live'])
        (self.store.root / 'annotation.png').write_bytes(PNG)
        answer = {'worker_wall_seconds': 2, 'source_capture': {'metadata': {
            'robot_capture_id': int(self.did['id']), 'data_id': self.did}},
            'result': {'status': status, 'marked_image_path': 'annotation.png', 'readings': readings}}
        self.store.finish(ident, 'done', answer)
        return self.store.job(ident)

    def verify(self, job):
        return verify_publication(self.store, self.client, job, 'SERIAL', True, page=self.client.query_stored_captures)

    def hygropro(self):
        return self.job([reading('Dew Point', -157.8, '°F'), reading('Temperature', 64.1, '°F'),
                         reading('Pressure', 107.8, 'PSI'), reading('Flow', 3.2, 'GPM', 'needs_review')])

    def test_fourth_record_refers_to_the_photo_in_the_proven_shape(self):
        job = self.hygropro()
        report = publish_job(self.store, self.client, job, 'SERIAL')
        self.assertEqual(report['state'], 'stored_on_robot')
        self.assertEqual(set(report['artifacts']), {'marked_image', 'metadata', 'result_json', 'key_results'})
        self.assertEqual(len(self.client.writes), 4)
        row = [r for r in self.client.records if r.data_id.channel == 'project-gauge-ai/key-results']
        self.assertEqual(len(row), 1)
        record = row[0].metadata
        self.assertEqual(MessageToDict(record.reference_id), MessageToDict(ParseDict(self.did, da.DataIdentifier())))
        self.assertEqual(row[0].data_id.action_id, record.reference_id.action_id)
        self.assertEqual(row[0].data_id.data_name, job['id'] + '-a1')
        data = MessageToDict(record.metadata)['data']
        self.assertEqual(data, {'metadata': {'key_results': [
            {'name': 'Dew Point', 'value': -157.8, 'units': '°F', 'roi': 'Gauge AI'},
            {'name': 'Temperature', 'value': 64.1, 'units': '°F', 'roi': 'Gauge AI'},
            {'name': 'Pressure', 'value': 107.8, 'units': 'PSI', 'roi': 'Gauge AI'},
            {'name': 'Flow', 'value': 3.2, 'units': 'GPM', 'roi': 'Gauge AI'},          # 1.4.0: REVIEW values too
            {'name': 'Reading status', 'value': 2.0, 'units': '', 'roi': 'Gauge AI'}]}})
        # the reading record keeps only the full document; no flat copy any more
        reading_row = [r for r in self.client.records if r.data_id.channel == 'project-gauge-ai/reading'][0]
        self.assertEqual(set(MessageToDict(reading_row.metadata.metadata)['data']), {'project_gauge_ai'})
        self.assertEqual(self.store.get('key_results_published')['count'], 1)

    def test_readback_proves_all_four_and_nothing_is_rewritten(self):
        job = self.hygropro()
        publish_job(self.store, self.client, job, 'SERIAL')
        proof = self.verify(job)
        self.assertTrue(proof['robot_content_verified'], proof['artifacts'])
        self.assertTrue(proof['requested_artifacts_complete'])
        self.assertEqual(proof['artifacts']['key_results']['state'], 'verified')
        publish_job(self.store, self.client, job, 'SERIAL')
        self.assertEqual(len(self.client.writes), 4, 'confirmed records are never sent twice')
        self.assertEqual(self.store.get('key_results_published')['count'], 1)
        self.assertEqual(readback_jobs(self.store), [])

    def test_review_only_inspection_reports_its_value_and_status(self):
        # 1.4.0: the data platform gets REVIEW values too, with 'Reading status' 1
        job = self.job([reading('Pressure', 5.93, 'bar', 'needs_review')], status='needs_review')
        report = publish_job(self.store, self.client, job, 'SERIAL')
        self.assertEqual(set(report['artifacts']), {'marked_image', 'metadata', 'result_json', 'key_results'})
        self.assertEqual(len(self.client.writes), 4)
        self.assertTrue(self.verify(job)['robot_content_verified'])
        row = [r for r in self.client.records if r.data_id.channel == 'project-gauge-ai/key-results'][0]
        self.assertEqual([(k['name'], k['value']) for k in MessageToDict(row.metadata.metadata)['data']['metadata']['key_results']],
                         [('Pressure', 5.93), ('Reading status', 1.0)])

    def test_publication_made_by_an_older_kit_still_verifies(self):
        job = self.hygropro()
        with patch('mission_inspection.daq_publish.orbit_key_results', return_value=[]):
            publish_job(self.store, self.client, job, 'SERIAL')      # as 1.1.1-1.2.3 published it
        self.assertEqual(len(self.client.writes), 3)
        proof = self.verify(job)
        self.assertTrue(proof['robot_content_verified'], proof['artifacts'])
        self.assertNotIn('key_results', proof['artifacts'])
        self.assertEqual(len(self.client.writes), 3, 'readback never writes')

    def test_lost_reply_on_the_key_results_write_is_reconciled_not_resent(self):
        job = self.hygropro()
        self.client.fail_after_accept = 4
        with self.assertRaises(PublicationUncertain):
            publish_job(self.store, self.client, job, 'SERIAL')
        self.assertEqual(receipts(self.store, job['id'])['artifacts']['key_results']['state'], 'uncertain')
        proof = self.verify(job)
        self.assertTrue(proof['robot_content_verified'], proof['artifacts'])
        self.assertEqual(receipts(self.store, job['id'])['state'], 'stored_on_robot')
        self.assertEqual(len(self.client.writes), 4)


class LiveServiceOffByDefault(unittest.TestCase):
    def test_status_shows_key_results_and_hides_the_idle_live_service(self):
        from mission_inspection import service_report
        with tempfile.TemporaryDirectory() as tmp:
            data, config = Path(tmp) / 'data', Path(tmp) / 'local.json'
            store = Store(str(data), disk_reserve=0)
            atomic_json(config, {'robot': '192.168.50.3'})
            text = service_report.status(data, config)
            self.assertIn('Key Res.   none yet', text)
            self.assertNotIn('Live ', text)
            store.set('key_results_published', {'count': 6, 'at': 0})
            self.assertIn('Key Res.   6 inspection(s) stored for Orbit Key Results', service_report.status(data, config))
            atomic_json(config, {'robot': '192.168.50.3', 'live_service': True})
            self.assertIn('Live ', service_report.status(data, config))


# Version check moved to test_v140.py.


if __name__ == '__main__':
    unittest.main()
