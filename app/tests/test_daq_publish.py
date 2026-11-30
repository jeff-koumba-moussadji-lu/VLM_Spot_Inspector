import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import patch

from mission_inspection.daq_publish import (
    CHANNEL_PREFIX, PublicationUncertain, _build_payloads, publish_job, receipts)
from mission_inspection.store import Store

PNG = (Path(__file__).parents[1] / 'examples/transport_fixture.png').read_bytes()
try:
    from bosdyn.api import data_acquisition_pb2
    HAS_SDK = True
except ImportError:
    HAS_SDK = False


class Client:
    def __init__(self, fail_at=None):
        self.calls = []
        self.fail_at = fail_at

    def store(self, kind, payload, ident, **kwargs):
        self.calls.append((kind, payload, ident))
        if len(self.calls) == self.fail_at:
            raise TimeoutError('Robot may already have stored the request')
        return N(id=100 + len(self.calls))

    def store_metadata(self, *args, **kwargs):
        return self.store('metadata', *args, **kwargs)

    def store_image(self, *args, **kwargs):
        return self.store('image', *args, **kwargs)

    def store_data(self, *args, **kwargs):
        assert kwargs.get('file_extension') == 'json'
        return self.store('data', *args, **kwargs)


class PublishTests(unittest.TestCase):
    def setUp(self):
        # The original three-record transport contract. The Orbit Key Results record added in 1.2.4 is
        # tested in test_v124.py and test_v140.py.
        _kr = patch('mission_inspection.daq_publish.orbit_key_results', return_value=[])
        _kr.start()
        self.addCleanup(_kr.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(self.tmp.name, disk_reserve=0)
        self.original = {'action_id': {'group_name': 'mission-run-17',
                                      'action_name': 'Gauge A',
                                      'timestamp': '2026-11-04T12:00:00Z'},
                         'channel': 'spot-cam-ptz', 'data_name': 'ptz', 'id': '77'}
        ident, _ = self.store.enqueue('spot:ROBOT123:epoch:77', PNG,
                                     {'provenance': 'live_daq_store', 'data_id': self.original}, 'live')
        job = self.store.claim(['live'])
        self.store.finish(ident, 'done', {'result': {'status': 'needs_review',
                                                   'candidate_value': 12.5, 'unit': 'psi'}})
        self.job = self.store.job(ident)
        self.client = Client()

    def tearDown(self):
        self.tmp.cleanup()

    def payloads(self):
        return [(name, method, object(), N(channel=CHANNEL_PREFIX + name, data_name='unique'), digest)
                for name, method, digest in [('marked_image', 'store_image', 'image-hash'),
                                              ('metadata', 'store_metadata', 'metadata-hash')]]

    def publish(self, client=None):
        with patch('mission_inspection.daq_publish._build_payloads', return_value=self.payloads()):
            return publish_job(self.store, client or self.client, self.job, robot_serial='ROBOT123')

    def test_confirmed_receipts_make_repeated_call_no_op(self):
        report = self.publish()
        self.publish()
        self.assertEqual(len(self.client.calls), 2)
        self.assertEqual(report['state'], 'stored_on_robot')
        self.assertIs(report['native_orbit_verified'], False)
        self.assertEqual(report['artifacts']['metadata']['robot_capture_id'], '102')
        self.assertEqual((self.store.root / self.job['image_path']).read_bytes(), PNG)

    def test_partial_timeout_does_not_repeat_any_write(self):
        client = Client(fail_at=2)
        with self.assertRaises(PublicationUncertain):
            self.publish(client)
        report = receipts(self.store, self.job['id'])
        self.assertEqual(report['artifacts']['marked_image']['state'], 'confirmed')
        self.assertEqual(report['artifacts']['metadata']['state'], 'uncertain')
        with self.assertRaises(PublicationUncertain):
            self.publish(client)
        self.assertEqual(len(client.calls), 2)

    def test_pending_receipt_from_crash_blocks_resubmission(self):
        self.store.set('daq_publish:' + self.job['id'], {'job_id': self.job['id'], 'artifacts': {
            'marked_image': {'state': 'pending', 'payload_sha256': 'image-hash'}}})
        with self.assertRaises(PublicationUncertain):
            self.publish()
        self.assertEqual(self.client.calls, [])

    def test_changed_payload_does_not_overwrite_receipt(self):
        self.publish()
        changed = self.payloads()
        item = list(changed[0]); item[-1] = 'new-hash'; changed[0] = tuple(item)
        with patch('mission_inspection.daq_publish._build_payloads', return_value=changed):
            with self.assertRaises(RuntimeError):
                publish_job(self.store, self.client, self.job, robot_serial='ROBOT123')
        self.assertEqual(len(self.client.calls), 2)

    def test_wrong_robot_and_replay_are_rejected_without_write(self):
        with self.assertRaises(ValueError):
            publish_job(self.store, self.client, self.job, robot_serial='ROBOT999')
        self.job['mode'] = 'replay'
        with self.assertRaises(ValueError):
            self.publish()
        self.assertEqual(self.client.calls, [])

    def test_changed_original_is_rejected_without_write(self):
        (self.store.root / self.job['image_path']).write_bytes(PNG + b'changed')
        with self.assertRaises(ValueError):
            self.publish()
        self.assertEqual(self.client.calls, [])

    def test_derived_image_cannot_be_republished(self):
        self.job['metadata']['data_id']['channel'] = CHANNEL_PREFIX + 'marked-image'
        with self.assertRaises(ValueError):
            self.publish()

    @unittest.skipUnless(HAS_SDK, 'Optional bosdyn-api is not installed')
    def test_real_proto_payloads_preserve_reference_and_new_identifiers(self):
        marked = self.store.root / 'marked.jpg'
        marked.write_bytes(PNG)
        self.job['result']['result']['marked_image_path'] = 'marked.jpg'
        payloads = _build_payloads(self.store, self.job, self.original, self.job['result'])
        self.assertEqual([p[1] for p in payloads], ['store_image', 'store_metadata', 'store_data'])
        image, image_id = payloads[0][2:4]
        associated, metadata_id = payloads[1][2:4]
        self.assertEqual(associated.reference_id.id, 77)
        self.assertEqual(associated.reference_id.channel, 'spot-cam-ptz')
        self.assertEqual(metadata_id.action_id, associated.reference_id.action_id)
        self.assertEqual(image_id.action_id, associated.reference_id.action_id)
        self.assertEqual(metadata_id.id, 0)
        self.assertEqual(image_id.id, 0)
        self.assertGreater(image.image.rows, 0)
        self.assertTrue(image.image.data.startswith(b'\xff\xd8'))
        self.assertFalse(image.frame_name_image_sensor)
        self.assertEqual(associated.metadata.data['project_gauge_ai']['reader_output']['result']['status'],
                         'needs_review')

    @unittest.skipUnless(HAS_SDK, 'Optional bosdyn-api is not installed')
    def test_without_marks_publishes_metadata_and_json_but_not_complete(self):
        report = publish_job(self.store, self.client, self.job, robot_serial='ROBOT123')
        self.assertEqual([call[0] for call in self.client.calls], ['metadata', 'data'])
        self.assertEqual(set(report['artifacts']), {'metadata', 'result_json'})
        self.assertFalse(report['requested_artifacts_complete'])


if __name__ == '__main__':
    unittest.main()
