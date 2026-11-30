"""Pilot fault tests: outage recovery, durable publication, and honest delivery status."""
import copy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import MagicMock, patch

from mission_inspection.collector import collect, retryable_read_error
from mission_inspection.daq_publish import PublicationUncertain, publish_job, receipts
from mission_inspection.operations import publish_watch
from mission_inspection.store import CapacityError, Store

try:
    from bosdyn.api import data_acquisition_store_pb2 as pb
except ImportError:
    pb = None

PNG = (Path(__file__).parents[1] / 'examples/transport_fixture.png').read_bytes()


class TransportPilot(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name, disk_reserve=0)
        self.robot = MagicMock()
        self.robot._time_sync_thread = None
        self.client = MagicMock()
        self.client.query_max_capture_id.return_value = 0
        self.client.store_data.return_value = N(id=102)
        self.args = N(robot='robot', username=None, credential_fd=None, service_id='new-service',
                      epoch='epoch', group=None, start_now=True, after_id=None, interval=5,
                      once=False, watch=True)

    def job(self, capture_id=77):
        original = {'action_id': {'group_name': 'run', 'action_name': 'instrument',
                                 'timestamp': '2026-11-04T12:00:00Z'},
                    'channel': 'camera', 'data_name': 'original', 'id': str(capture_id)}
        ident, _ = self.store.enqueue('spot:SERIAL:epoch:' + str(capture_id), PNG,
                                     {'provenance': 'live_daq_store', 'data_id': original}, 'live')
        self.store.claim(['live'])
        self.store.finish(ident, 'done', {'result': {'status': 'needs_review', 'value': 12, 'unit': 'psi'}})
        return self.store.job(ident)

    def test_collector_recovers_timeout_without_new_auth_or_new_watermark(self):
        snapshots = []
        def tick(seconds):
            snapshots.append((seconds, self.store.get('collector_status')))
            if len(snapshots) == 2:
                raise KeyboardInterrupt
        with patch('mission_inspection.collector.connect', return_value=(self.robot, self.client, object, 'SERIAL')) as connection, \
                patch('mission_inspection.collector.Poller') as poller_type, \
                patch('mission_inspection.daq_files.FilePoller') as files, \
                patch('mission_inspection.collector.time.sleep', side_effect=tick):
            poller = poller_type.return_value
            poller.initialise.return_value = 77
            poller.once.side_effect = [TimeoutError('connection lost'), 0]
            files.return_value.once.return_value = (0, [])
            with self.assertRaises(KeyboardInterrupt):
                collect(self.store, self.args)
            connection.assert_called_once()
            poller.initialise.assert_called_once_with(True, None)
            self.assertEqual(poller.once.call_count, 2)
        self.assertFalse(snapshots[0][1]['connected'])
        self.assertTrue(snapshots[0][1]['retrying'])
        self.assertIsNone(snapshots[0][1]['last_poll'])
        self.assertTrue(snapshots[1][1]['connected'])
        self.assertFalse(snapshots[1][1]['retrying'])
        self.assertGreater(snapshots[1][1]['last_poll'], 0)
        self.assertTrue(all(0 < seconds <= 60 for seconds, _ in snapshots))

    def test_read_retry_excludes_local_capacity_and_invalid_contract(self):
        self.assertTrue(retryable_read_error(TimeoutError()))
        self.assertTrue(retryable_read_error(ConnectionError()))
        for error in (OSError('disk full'), CapacityError('reserve'), ValueError('ID mismatch'), RuntimeError('bad schema')):
            self.assertFalse(retryable_read_error(error))

    def test_publisher_empty_queue_probes_every_poll_and_reports_outage(self):
        snapshots = []
        self.client.query_max_capture_id.side_effect = [0, TimeoutError('offline'), 0]
        def tick(seconds):
            snapshots.append(self.store.get('publisher_status'))
            if len(snapshots) == 3:
                raise KeyboardInterrupt
        with patch('mission_inspection.collector.connect', return_value=(self.robot, self.client, object, 'SERIAL')) as connection, \
                patch('mission_inspection.operations.time.sleep', side_effect=tick):
            with self.assertRaises(KeyboardInterrupt):
                publish_watch(self.store, self.args)
        connection.assert_called_once()
        self.assertEqual(self.client.query_max_capture_id.call_count, 3)
        self.assertTrue(snapshots[0]['connected'])
        self.assertFalse(snapshots[1]['connected'])
        self.assertEqual(snapshots[1]['last_poll'], snapshots[0]['last_poll'])
        self.assertTrue(snapshots[2]['connected'])
        self.assertGreaterEqual(snapshots[2]['last_poll'], snapshots[0]['last_poll'])
        self.assertEqual(snapshots[2]['first_poll'], snapshots[0]['first_poll'])
        self.client.store_image.assert_not_called()
        self.client.store_metadata.assert_not_called()

    def test_publisher_commissioned_serial_mismatch_never_writes(self):
        self.job()
        self.args.expected_robot_serial = 'EXPECTED'
        with patch('mission_inspection.collector.connect', return_value=(self.robot, self.client, object, 'OTHER')):
            with self.assertRaisesRegex(RuntimeError, 'commissioned publisher target'):
                publish_watch(self.store, self.args)
        self.client.store_image.assert_not_called()
        self.client.store_metadata.assert_not_called()
        self.client.store_data.assert_not_called()
        self.assertFalse(self.store.get('publisher_status')['connected'])

    def test_publisher_denied_read_fails_without_logging_sdk_response(self):
        try:
            from bosdyn.client.exceptions import PermissionDeniedError
        except ImportError:
            self.skipTest('requires SDK exception classes')
        self.client.query_max_capture_id.side_effect = PermissionDeniedError('private-request-header')
        with patch('mission_inspection.collector.connect', return_value=(self.robot, self.client, object, 'SERIAL')):
            with self.assertRaises(RuntimeError) as caught:
                publish_watch(self.store, self.args)
        status = self.store.get('publisher_status')
        self.assertFalse(status['connected'])
        self.assertTrue(status['failed'])
        self.assertNotIn('private-request-header', str(caught.exception) + str(status))
        self.assertIn('PermissionDeniedError', status['error'])

    def test_uncertain_write_is_durable_and_does_not_block_other_jobs_after_reconnect(self):
        first, second = self.job(77), self.job(78)
        observations = []
        def tick(seconds):
            observations.append(self.store.get('publisher_status'))
            if len(observations) == 2:
                raise KeyboardInterrupt
        with patch('mission_inspection.collector.connect', return_value=(self.robot, self.client, object, 'SERIAL')), \
                patch('mission_inspection.daq_publish.publish_job', side_effect=[PublicationUncertain('uncertain'), {}]) as publish, \
                patch('mission_inspection.operations.time.sleep', side_effect=tick):
            with self.assertRaises(KeyboardInterrupt):
                publish_watch(self.store, self.args)
        self.assertEqual([c.args[2]['id'] for c in publish.call_args_list], [first['id'], second['id']])
        self.assertFalse(observations[0]['connected'])
        self.assertTrue(observations[1]['connected'])
        self.assertEqual(self.store.publication_summary()['states'], {'stored_on_robot': 1, 'uncertain': 1})
        self.assertEqual(self.store.publication_jobs(), [])

    def test_old_receipt_is_reconciled_without_repeating_rpc_after_upgrade(self):
        job = self.job()
        self.store.set('daq_publish:' + job['id'], {'state': 'stored_on_robot', 'artifacts': {}})
        with self.store.connection() as db:
            db.execute('DELETE FROM publication_queue')
        upgraded = Store(self.store.root, disk_reserve=0)
        self.assertEqual(len(upgraded.publication_jobs()), 1)
        self.args.watch = False
        with patch('mission_inspection.collector.connect', return_value=(self.robot, self.client, object, 'SERIAL')), \
                patch('mission_inspection.daq_publish.publish_job') as publish:
            publish_watch(upgraded, self.args)
        publish.assert_not_called()
        self.assertEqual(upgraded.publication_summary()['states'], {'stored_on_robot': 1})

    def test_pending_publications_are_oldest_first_and_survive_restart(self):
        jobs = [self.job(i) for i in range(1, 7)]
        selected = self.store.publication_jobs(limit=4)
        self.assertEqual([j['id'] for j in selected], [j['id'] for j in jobs[:4]])
        for job in selected:
            self.store.publication_disposition(job['id'], 'stored_on_robot')
        reopened = Store(self.store.root, disk_reserve=0)
        self.assertEqual([j['id'] for j in reopened.publication_jobs()], [j['id'] for j in jobs[4:]])

    def test_unpublished_completed_results_apply_backpressure(self):
        self.store.max_pending = 1
        job = self.job()
        with self.assertRaises(CapacityError):
            self.store.enqueue('next', PNG, {}, 'live')
        self.store.publication_disposition(job['id'], 'stored_on_robot')
        self.store.enqueue('next', PNG, {}, 'live')

    def test_completed_orbit_input_does_not_fill_daq_publication_backpressure(self):
        self.store.max_pending = 1
        ident, _ = self.store.enqueue('orbit:one', PNG, {'provenance': 'orbit_api'}, 'live')
        self.store.claim(['live'])
        self.store.finish(ident, 'done', {'result': {}})
        self.store.enqueue('next', PNG, {}, 'live')
        self.assertEqual(self.store.publication_jobs(), [])
        self.assertEqual(self.store.publication_summary()['states'], {'ineligible': 1})

    def test_same_capture_bytes_cannot_change_original_data_identifier(self):
        job = self.job()
        changed = copy.deepcopy(job['metadata'])
        changed['data_id']['action_id']['group_name'] = 'different-run'
        with self.assertRaisesRegex(RuntimeError, 'DataIdentifier'):
            self.store.enqueue(job['source_key'], PNG, changed, 'live')
        self.assertEqual(self.store.job(job['id'])['metadata'], job['metadata'])

    def test_missing_source_id_is_rejected_before_any_write(self):
        job = self.job()
        del job['metadata']['data_id']['id']
        with self.assertRaisesRegex(ValueError, 'source identity'):
            publish_job(self.store, self.client, job, robot_serial='SERIAL')
        self.client.store_metadata.assert_not_called()
        self.client.store_image.assert_not_called()

    def test_metadata_only_receipt_is_not_complete_requested_artifacts(self):
        try:
            import bosdyn.api.data_acquisition_pb2
        except ImportError:
            self.skipTest('requires SDK protos')
        self.client.store_metadata.return_value = N(id=101)
        job = self.job()
        report = publish_job(self.store, self.client, job, robot_serial='SERIAL')
        self.assertEqual(report['state'], 'stored_on_robot')
        self.assertFalse(report['marked_image_available'])
        self.assertFalse(report['requested_artifacts_complete'])
        self.assertFalse(report['native_orbit_verified'])

    def test_uncertain_sdk_write_does_not_log_response_secrets(self):
        try:
            from bosdyn.client.exceptions import TimedOutError
        except ImportError:
            self.skipTest('requires SDK exception classes')
        self.client.store_metadata.side_effect = TimedOutError('sensitive-request-header')
        job = self.job()
        with self.assertRaises(PublicationUncertain):
            publish_job(self.store, self.client, job, robot_serial='SERIAL')
        report = receipts(self.store, job['id'])
        self.assertNotIn('sensitive-request-header', str(report))
        self.assertIn('TimedOutError', report['artifacts']['metadata']['error'])


@unittest.skipUnless(pb, 'requires SDK protos')
class FileDiscoveryPilot(unittest.TestCase):
    def setUp(self):
        from mission_inspection.collector import Poller
        from mission_inspection.daq_files import FileDiscoveryPoller
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name, disk_reserve=0)
        self.client = MagicMock()
        self.client.query_max_capture_id.side_effect = lambda **kwargs: max(self.entries) if self.entries else 0
        self.native = Poller(self.store, self.client, pb.QueryParameters, 'spot:S:epoch:group', group='run')
        self.native.semantics = 'inclusive'
        self.store.set(self.native.key, 999)  # native watermark never controls file acknowledgements
        self.files = FileDiscoveryPoller(self.store, 'S', 'epoch', self.native, 0)
        self.entries = {}
        self.body_ids = []
        self.fail_id = None
        self.change_id = None
        mock = patch('mission_inspection.daq_history.BoundedDAQ')
        self.transport = mock.start()
        self.addCleanup(mock.stop)
        self.transport.return_value.page.side_effect = self.page

    def add(self, ident, channel='unseen-camera-file', data=PNG, extension='.png', large=False):
        self.entries[ident] = (channel, data, extension, large)

    def page(self, query):
        result = pb.QueryStoredCapturesResponse()
        self.assertTrue(query.include_data)
        self.assertTrue(query.include_large)
        inclusive = self.native.semantics == 'inclusive'
        selected = [i for i in sorted(self.entries) if i >= query.captures_from_id + int(not inclusive)]
        for capture_id in selected:
            channel, data, extension, large = self.entries[capture_id]
            if query.channels and channel not in query.channels:
                continue
            if not query.only_include_identifiers and query.action_ids[0].action_name != 'action-' + str(capture_id):
                continue
            row = result.results.add()
            row.data_id.id, row.data_id.channel = capture_id, channel
            row.data_id.data_name = 'capture-' + str(capture_id)
            row.data_id.action_id.group_name = 'run'
            row.data_id.action_id.action_name = 'action-' + str(capture_id)
            row.data_id.action_id.timestamp.seconds = 1700000000 + capture_id
            if query.only_include_identifiers:
                self.assertEqual(query.action_ids[0].group_name, 'run')
                continue
            self.body_ids.append(capture_id)
            self.assertEqual(query.action_ids[0], row.data_id.action_id)
            if self.fail_id == capture_id:
                raise TimeoutError('file read interrupted')
            if self.change_id == capture_id:
                row.data_id.data_name = 'different-source'
            if large:
                row.large_data.file_extension = extension
                row.large_data.chunk.total_size = len(data)
                row.large_data.chunk.data = data
            else:
                row.data.file_extension, row.data.data = extension, data
        return result

    def test_discovers_unknown_channel_and_preserves_full_identity_without_native_cursor(self):
        self.add(1, large=True)
        saved, channels = self.files.once(None)
        self.assertEqual((saved, channels), (1, ['unseen-camera-file']))
        job = self.store.jobs()[0]
        self.assertEqual(job['metadata']['data_id']['data_name'], 'capture-1')
        self.assertEqual(job['metadata']['data_id']['action_id']['action_name'], 'action-1')
        self.assertEqual(job['metadata']['daq_payload_type'], 'large_data')
        self.assertEqual(self.store.get(self.files.key), 1)
        self.assertEqual(self.store.get(self.native.key), 999)

    def test_nonimage_and_derived_are_disposed_before_cursor_and_derived_never_downloaded(self):
        self.add(1, data=b'{}', extension='.json')
        self.add(2, channel='project-gauge-ai/marked-file')
        self.add(3)
        self.assertEqual(self.files.once(None)[0], 1)
        self.assertEqual(self.body_ids, [1, 3])
        self.assertEqual(self.store.get(self.files.key), 3)
        with self.store.connection() as db:
            kinds = [row[0] for row in db.execute('SELECT kind FROM records ORDER BY source_key')]
        self.assertEqual(kinds, ['non_image_daq_file', 'derived_output_ignored'])

    def test_interrupted_body_retains_watermark_and_restart_retries_read_without_skipping(self):
        from mission_inspection.daq_files import FileDiscoveryPoller
        self.native.semantics = 'exclusive'
        self.add(1)
        self.add(2)
        self.fail_id = 2
        with self.assertRaises(TimeoutError):
            self.files.once(None)
        self.assertEqual(self.store.get(self.files.key), 1)
        self.fail_id = None
        restarted = FileDiscoveryPoller(self.store, 'S', 'epoch', self.native, 999)
        self.assertEqual(restarted.once(None)[0], 1)
        self.assertEqual(len(self.store.jobs()), 2)
        self.assertEqual(self.body_ids, [1, 2, 2])

    def test_changed_full_identifier_never_advances_cursor(self):
        self.add(1)
        self.change_id = 1
        with self.assertRaisesRegex(RuntimeError, 'changed or expired'):
            self.files.once(None)
        self.assertEqual(self.store.get(self.files.key), 0)
        self.assertEqual(self.store.jobs(), [])

    def test_body_budget_resumes_next_sweep(self):
        for ident in range(1, 7):
            self.add(ident)
        self.assertEqual(self.files.once(None)[0], 4)
        self.assertEqual(self.store.get(self.files.key), 4)
        self.assertEqual(self.files.once(None)[0], 2)
        self.assertEqual(self.body_ids, list(range(1, 7)))


if __name__ == '__main__':
    unittest.main()
