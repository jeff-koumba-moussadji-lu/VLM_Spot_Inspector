"""Synthetic transport verification. No live Orbit or model inference is claimed."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from mission_inspection.daq_publish import CHANNEL_PREFIX, publish_job
from mission_inspection.orbit import API, OrbitContractError
from mission_inspection.orbit_verify import associated_documents, same_document, same_identifier, verify_delivery
from mission_inspection.store import Store
from mission_inspection.util import encode, sha

try:
    from google.protobuf.json_format import MessageToDict
    from bosdyn.api import data_acquisition_pb2
    HAS_SDK = True
except ImportError:
    HAS_SDK = False

PNG = (Path(__file__).parents[1] / 'examples/transport_fixture.png').read_bytes()


class FakeDAQ:
    def __init__(self):
        self.calls = []

    def store_image(self, image, ident, **kwargs):
        self.calls.append(('image', image, ident))
        return SimpleNamespace(id=101)

    def store_metadata(self, metadata, ident, **kwargs):
        self.calls.append(('metadata', metadata, ident))
        return SimpleNamespace(id=102)

    def store_data(self, data, ident, **kwargs):
        self.calls.append(('data', data, ident))
        return SimpleNamespace(id=103)


class FakeOrbit:
    url = 'https://orbit.example'
    config = {}

    def __init__(self, original_id, marked, document, metadata_id):
        self.run = dict(uuid='run-1', robotSerial='serial-1', runType='mission',
                        startTime='2026-11-05T12:00:00Z', endTime='2026-11-05T12:10:00Z')
        self.events = [dict(uuid='event-1', runUuid='run-1', actionName='Unit display', metadataFileUrl='/event/metadata.json')]
        self.caps = [dict(uuid='capture-original', runEventUuid='event-1', channelName='spot-cam-ptz', dataUrl='/original'),
                     dict(uuid='capture-marked', runEventUuid='event-1', channelName=CHANNEL_PREFIX + 'marked-image', dataUrl='/marked')]
        self.meta = {'actions': [{'action_id': original_id['action_id'], 'data': {'spot-cam-ptz': [
            {'data_id': original_id, 'filename': 'image.jpg', 'metadata': {CHANNEL_PREFIX + 'reading': [
                {'data_id': metadata_id, 'data': {'project_gauge_ai': document}}]}}]}}]}
        self.bodies = {'/original': PNG, '/marked': marked}
        self.calls = []

    def get_json(self, path, params=None):
        self.calls.append(('GET', path, params))
        if path == API + 'runs/run-1':
            return self.run
        if path == API + 'run_events/':
            return {'resources': self.events, 'total': len(self.events)}
        if path == API + 'run_captures/':
            caps = [dict(c, uuid=c['uuid'] + ('-duplicate' if params['runEventUuid'] != 'event-1' else ''),
                         runEventUuid=params['runEventUuid']) for c in self.caps]
            return {'resources': caps, 'total': len(caps)}
        raise AssertionError(path)

    def get_bytes(self, path, params=None, limit=None):
        self.calls.append(('GET', path, params))
        data = json.dumps(self.meta).encode() if path == '/event/metadata.json' else self.bodies[path]
        if limit is not None and len(data) > limit:
            raise OrbitContractError('Response exceeds byte bound')
        return data


@unittest.skipUnless(HAS_SDK, 'Real SDK protobufs required for publisher transport tests')
class OrbitDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(self.tmp.name, disk_reserve=0)
        self.data_id = dict(action_id=dict(group_name='run_20261105', action_name='Unit display',
                                         timestamp='2026-11-05T12:01:00.123456789Z'),
                            channel='spot-cam-ptz', data_name='color', id='1702406651650816239')
        ident, _ = self.store.enqueue('spot:serial-1:epoch:' + self.data_id['id'], PNG,
                                     dict(provenance='live_daq_store', data_id=self.data_id,
                                          timestamp='2026-11-05T12:01:00.123456Z', timestamp_clock='local_utc'), 'live')
        self.store.claim(['live'])
        folder = self.store.root / 'attempts' / ident / '1' / 'workspace' / 'output'
        folder.mkdir(parents=True)
        marked = folder / 'marked.png'
        marked.write_bytes(PNG)
        readings = [dict(field_id='field-1', label='Rate', candidate_value=12.5, value=None, unit='Hz',
                         status='needs_review', raw_text='12.5 Hz', reading_marks=[]),
                    dict(field_id='field-2', label='Current', candidate_value=2, value=None, unit='A',
                         status='needs_review', raw_text='2 A', reading_marks=[])]
        self.store.finish(ident, 'done', dict(worker_wall_seconds=1, result=dict(
            status='needs_review', readings=readings, physical_asset_id=None,
            marked_image_path=str(marked.relative_to(self.store.root)), identity_scope='capture')))
        self.job = self.store.job(ident)
        self.daq = FakeDAQ()
        self.receipt = publish_job(self.store, self.daq, self.job, robot_serial='serial-1')
        proto = self.daq.calls[1][1]
        document = MessageToDict(proto.metadata.data)['project_gauge_ai']
        metadata_id = MessageToDict(self.daq.calls[1][2], preserving_proto_field_name=True)
        self.orbit = FakeOrbit(copy.deepcopy(self.data_id), self.daq.calls[0][1].image.data, document, metadata_id)
        if document.get('publication_contract'):
            self.orbit.caps.append(dict(uuid='capture-json', runEventUuid='event-1',
                channelName=CHANNEL_PREFIX + 'result-json', dataUrl='/result.json'))
            self.orbit.bodies['/result.json'] = self.daq.calls[2][1]

    def tearDown(self):
        self.tmp.cleanup()

    def verify(self):
        return verify_delivery(self.orbit, self.store, 'run-1', [self.job['id']])

    def doc(self):
        return self.orbit.meta['actions'][0]['data']['spot-cam-ptz'][0]['metadata'][CHANNEL_PREFIX + 'reading'][0]['data']['project_gauge_ai']

    def test_exact_multi_result_association_and_bytes_are_verified(self):
        result = self.verify()
        self.assertTrue(result['orbit_api_delivery_verified'])
        row = result['jobs'][0]
        self.assertEqual(row['native_ui_rendering'], 'unverified')
        self.assertEqual(row['original_capture_uuid'], 'capture-original')
        self.assertEqual(row['marked_capture_uuid'], 'capture-marked')
        self.assertEqual(self.store.get('orbit_delivery:' + self.job['id']), row)
        self.assertEqual(self.doc()['readings'][0]['status'], 'needs_review')
        self.assertIsNone(self.doc()['physical_asset_id'])
        self.assertEqual(self.doc()['source_data_id']['id'], '1702406651650816239')
        self.assertEqual(set(c[0] for c in self.orbit.calls), {'GET'})

    def test_orbit_key_results_are_reported_read_only(self):
        row = self.verify()['jobs'][0]
        self.assertFalse(row['orbit_key_results_shown'])
        self.assertEqual(row['orbit_key_results'], {})
        shown = [{'name': 'Pressure', 'value': 104.3, 'units': 'PSI', 'roi': 'GRE_ASH_0-160'}]
        self.orbit.caps[0]['keyResults'] = shown
        row = self.verify()['jobs'][0]
        self.assertTrue(row['orbit_key_results_shown'])
        self.assertEqual(row['orbit_key_results'], {'original': shown})
        self.assertEqual(set(c[0] for c in self.orbit.calls), {'GET'})

    def test_default_selection_uses_robot_and_synchronized_run_time(self):
        result = verify_delivery(self.orbit, self.store, 'run-1')
        self.assertTrue(result['orbit_api_delivery_verified'])
        self.orbit.run['startTime'] = '2026-11-05T13:00:00Z'
        with self.assertRaises(ValueError):
            verify_delivery(self.orbit, self.store, 'run-1')

    def test_unfinished_local_capture_prevents_all_selected_success(self):
        self.store.enqueue('spot:serial-1:epoch:new-photo', PNG,
                           dict(provenance='live_daq_store', data_id=self.data_id,
                                timestamp='2026-11-05T12:02:00Z', timestamp_clock='local_utc'), 'live')
        report = verify_delivery(self.orbit, self.store, 'run-1')
        self.assertEqual(len(report['jobs']), 2)
        self.assertFalse(report['orbit_api_delivery_verified'])
        self.assertEqual(sum(j['orbit_api_delivery_verified'] for j in report['jobs']), 1)

    def test_matching_channels_with_wrong_marked_bytes_do_not_pass(self):
        self.orbit.bodies['/marked'] = b'different annotation'
        self.assertFalse(self.verify()['orbit_api_delivery_verified'])

    def test_matching_names_without_original_bytes_do_not_pass(self):
        self.orbit.bodies['/original'] = b'different source'
        self.assertFalse(self.verify()['orbit_api_delivery_verified'])

    def test_json_attachment_bytes_are_required_for_new_publications(self):
        if not self.doc().get('publication_contract'):
            self.skipTest('Three-artifact publisher has not been integrated')
        report = self.verify()
        self.assertTrue(report['jobs'][0]['checks']['result_json_bytes'])
        self.assertEqual(report['jobs'][0]['result_json_capture_uuid'], 'capture-json')
        self.orbit.bodies['/result.json'] = b'{"changed": true}'
        self.assertFalse(self.verify()['orbit_api_delivery_verified'])

    def test_named_json_channel_without_file_is_not_verified(self):
        if not self.doc().get('publication_contract'):
            self.skipTest('Three-artifact publisher has not been integrated')
        self.orbit.caps = [row for row in self.orbit.caps if row['channelName'] != CHANNEL_PREFIX + 'result-json']
        self.assertFalse(self.verify()['orbit_api_delivery_verified'])

    def test_duplicate_json_attachment_is_ambiguous(self):
        if not self.doc().get('publication_contract'):
            self.skipTest('Three-artifact publisher has not been integrated')
        self.orbit.caps.append(dict(self.orbit.caps[-1], uuid='duplicate-json'))
        self.assertFalse(self.verify()['orbit_api_delivery_verified'])

    def test_legacy_two_artifact_receipt_is_not_rewritten_or_rejected(self):
        document = self.doc()
        for key in ('publication_contract', 'attempt', 'result_file_channel', 'result_file_data_name'):
            document.pop(key, None)
        raw = encode(document).encode()
        folder = self.store.root / 'publications' / self.job['id'] / 'a1'
        (folder / 'document.json').write_bytes(raw)
        self.receipt['artifacts'].pop('result_json', None)
        self.receipt['artifacts']['metadata']['payload_sha256'] = sha(raw)
        self.store.set('daq_publish:' + self.job['id'], self.receipt)
        self.orbit.caps = [row for row in self.orbit.caps if row['channelName'] != CHANNEL_PREFIX + 'result-json']
        report = self.verify()
        self.assertTrue(report['orbit_api_delivery_verified'])
        self.assertEqual(report['jobs'][0]['checks']['result_json_bytes'], 'not_part_of_legacy_contract')
        self.assertEqual((folder / 'document.json').read_bytes(), raw)

    def test_wrong_metadata_reading_or_boolean_numeric_swap_does_not_pass(self):
        self.doc()['readings'][0]['candidate_value'] = 99.5
        self.assertFalse(self.verify()['orbit_api_delivery_verified'])
        self.doc()['readings'][0]['candidate_value'] = 12.5
        self.doc()['reader_output']['worker_wall_seconds'] = True
        self.assertFalse(self.verify()['orbit_api_delivery_verified'])

    def test_document_moved_to_action_level_does_not_prove_image_association(self):
        action = self.orbit.meta['actions'][0]
        action['metadata'] = action['data']['spot-cam-ptz'][0].pop('metadata')
        self.assertFalse(self.verify()['orbit_api_delivery_verified'])

    def test_wrong_source_data_identifier_does_not_pass(self):
        self.orbit.meta['actions'][0]['data']['spot-cam-ptz'][0]['data_id']['id'] = '1702406651650816240'
        self.assertFalse(self.verify()['orbit_api_delivery_verified'])

    def test_duplicate_complete_matches_are_ambiguous(self):
        self.orbit.events.append(dict(self.orbit.events[0], uuid='event-2'))
        self.assertFalse(self.verify()['orbit_api_delivery_verified'])

    def test_wrong_robot_missing_snapshot_and_uncertain_receipt_fail_locally(self):
        self.orbit.run['robotSerial'] = 'other'
        result = self.verify()
        self.assertFalse(result['orbit_api_delivery_verified'])
        self.assertEqual(len(self.orbit.calls), 1)
        self.orbit.run['robotSerial'] = 'serial-1'
        self.receipt['artifacts']['metadata']['state'] = 'uncertain'
        self.store.set('daq_publish:' + self.job['id'], self.receipt)
        self.assertFalse(self.verify()['orbit_api_delivery_verified'])

    def test_no_metadata_url_cannot_be_called_delivered(self):
        self.orbit.events[0].pop('metadataFileUrl')
        self.assertFalse(self.verify()['orbit_api_delivery_verified'])

    def test_snapshots_frozen_and_repeated_publication_is_no_op(self):
        before = len(self.daq.calls)
        publish_job(self.store, self.daq, self.job, robot_serial='serial-1')
        self.assertEqual(len(self.daq.calls), before)
        self.job['result']['result']['readings'][0]['candidate_value'] = 999
        with self.assertRaises(RuntimeError):
            publish_job(self.store, self.daq, self.job, robot_serial='serial-1')
        self.assertEqual(len(self.daq.calls), before)


class IdentityTests(unittest.TestCase):
    def test_numeric_json_normalization_preserves_types_and_finite_values(self):
        self.assertTrue(same_document({'value': 2}, {'value': 2.0}))
        self.assertFalse(same_document({'value': 1}, {'value': True}))
        with self.assertRaises(OrbitContractError):
            same_document({'value': float('nan')}, {'value': 1})

    def test_equivalent_nanosecond_utc_timestamps(self):
        left = dict(action_id=dict(group_name='g', action_name='a', timestamp='2026-11-05T12:01:00.100Z'), channel='x')
        right = dict(action_id=dict(group_name='g', action_name='a', timestamp='2026-11-05T12:01:00.1+00:00'), channel='x', data_name='')
        self.assertTrue(same_identifier(left, right))
        right['action_id']['timestamp'] = '2026-11-05T12:01:00.100000001Z'
        self.assertFalse(same_identifier(left, right))


if __name__ == '__main__':
    unittest.main()
