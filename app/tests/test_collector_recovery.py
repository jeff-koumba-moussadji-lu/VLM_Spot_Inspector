"""Exercise the normal connection and polling path on SDK types; no live robot needed."""
import json
import os
import tempfile
import unittest
from types import SimpleNamespace as N
from unittest.mock import MagicMock, patch

from mission_inspection.collector import collect, sdk_query_fields
from mission_inspection.store import Store

try:
    import bosdyn.client
    from bosdyn.api import data_acquisition_store_pb2 as pb
    from bosdyn.client.auth import InvalidLoginError
    from bosdyn.client.data_acquisition_store import DataAcquisitionStoreClient as DAQ
    from bosdyn.client.directory import DirectoryClient
except ImportError:
    pb = None


class SchemaTest(unittest.TestCase):
    def test_list_valued_keys_and_missing_fields(self):
        # The upb protobuf version bundled for Core I/O returns a list from keys().
        descriptor = N(fields_by_name=N(keys=lambda: ['captures_from_id']))
        fields = sdk_query_fields(N(DESCRIPTOR=descriptor))
        self.assertTrue(fields['captures_from_id'])
        self.assertFalse(fields['include_images'])
        self.assertFalse(fields['action_ids'])


@unittest.skipUnless(pb, 'Install the Spot SDK to exercise its actual types')
class CollectorStartupTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name, disk_reserve=0)
        self.robot = MagicMock()
        self.robot._time_sync_thread = None
        self.robot.get_cached_robot_id.return_value = N(serial_number='TEST-SERIAL')
        self.directory = MagicMock()
        self.directory.list.return_value = [N(name=DAQ.default_service_name, authority='test.daq')]
        self.daq = MagicMock()
        self.daq.query_max_capture_id.return_value = 0
        self.daq.query_stored_captures.return_value = pb.QueryStoredCapturesResponse()
        self.robot.ensure_client.side_effect = {
            DirectoryClient.default_service_name: self.directory,
            DAQ.default_service_name: self.daq}.__getitem__
        sdk = MagicMock()
        sdk.create_robot.return_value = self.robot
        mock = patch.object(bosdyn.client, 'create_standard_sdk', return_value=sdk)
        mock.start()
        self.addCleanup(mock.stop)
        self.secret = 'NEVER_RECORD_THIS_AUTH_SECRET'
        rd, wr = os.pipe()
        with os.fdopen(wr, 'w') as stream:
            json.dump({'username': 'robot-account', 'password': self.secret}, stream)
        self.fd = rd
        self.addCleanup(self.close_fd)
        self.args = N(robot='test-robot', username=None, credential_fd=rd, service_id='new-service',
                      epoch='test-epoch', group='action group', start_now=True, after_id=None,
                      interval=5, once=True)
        self.store.set('collector_status', {'service_id': 'old', 'connected': True, 'last_poll': 123})

    def close_fd(self):
        try:
            os.close(self.fd)
        except OSError:
            pass

    def test_first_poll_is_a_real_rpc_with_authenticated_sdk_schema(self):
        def query(params, timeout):
            state = self.store.get('collector_status')
            self.assertFalse(state['connected'])
            self.assertIsNone(state['first_poll'])
            self.assertEqual(state['phase'], 'daq_query')
            self.assertEqual(state['service_id'], 'new-service')
            self.assertIsInstance(params, pb.QueryParameters)
            self.assertTrue(params.only_include_identifiers)
            self.assertGreater(timeout, 0)
            return pb.QueryStoredCapturesResponse()

        self.daq.query_stored_captures.side_effect = query
        collect(self.store, self.args)
        self.robot.authenticate.assert_called_once_with('robot-account', self.secret, timeout=15)
        self.robot.get_cached_robot_id.assert_called_once_with(timeout=15)
        self.directory.list.assert_called_once_with(timeout=15)
        self.daq.query_stored_captures.assert_called_once()
        state = self.store.get('collector_status')
        self.assertEqual(state['first_poll'], state['last_poll'])
        self.assertGreater(state['first_poll'], 0)
        self.assertTrue(state['connected'])
        self.assertTrue(state['daq_query_verified'])
        self.assertEqual(state['phase'], 'polling')
        self.assertEqual(state['new_images'], 0)
        self.assertEqual(state['service_id'], 'new-service')

    def test_robot_login_is_distinct_from_daq_and_never_logs_auth_input(self):
        self.robot.authenticate.side_effect = InvalidLoginError(None, self.secret)
        with self.assertRaisesRegex(RuntimeError, 'robot_auth') as ref:
            collect(self.store, self.args)
        state = self.store.get('collector_status')
        self.assertNotIn(self.secret, str(ref.exception) + json.dumps(state))
        self.assertIn('InvalidLoginError', state['error'])
        self.assertEqual(state['phase'], 'robot_auth')
        self.assertFalse(state['connected'])
        self.assertTrue(state['failed'])
        self.assertIsNone(state['last_poll'])
        self.assertEqual(state['service_id'], 'new-service')
        self.directory.list.assert_not_called()

    def test_missing_query_field_marks_startup_failure_before_auth(self):
        with patch('mission_inspection.collector.sdk_query_fields', return_value={'include_images': False}):
            with self.assertRaisesRegex(RuntimeError, 'sdk_schema:.*include_images'):
                collect(self.store, self.args)
        self.robot.authenticate.assert_not_called()
        state = self.store.get('collector_status')
        self.assertEqual(state['phase'], 'sdk_schema')
        self.assertTrue(state['failed'])
        self.assertIsNone(state['first_poll'])

    def test_daq_access_denied_does_not_count_as_a_poll(self):
        from bosdyn.client.exceptions import PermissionDeniedError
        self.daq.query_stored_captures.side_effect = PermissionDeniedError(self.secret)
        with self.assertRaisesRegex(RuntimeError, 'daq_query:.*PermissionDeniedError') as ref:
            collect(self.store, self.args)
        state = self.store.get('collector_status')
        self.assertNotIn(self.secret, str(ref.exception) + json.dumps(state))
        self.assertFalse(state['connected'])
        self.assertTrue(state['failed'])
        self.assertIsNone(state['last_poll'])
        self.robot.authenticate.assert_called_once()

    def test_failed_first_poll_is_not_success_even_in_once_mode(self):
        self.daq.query_max_capture_id.side_effect = [0, 0, TimeoutError('DAQ poll timed out')]
        with self.assertRaisesRegex(RuntimeError, 'daq_poll'):
            collect(self.store, self.args)
        state = self.store.get('collector_status')
        self.assertTrue(state['daq_query_verified'])
        self.assertTrue(state['failed'])
        self.assertFalse(state['connected'])
        self.assertIsNone(state['first_poll'])
        self.assertIsNone(state['last_poll'])

    def test_new_capture_with_group_filter_uses_real_image_query(self):
        self.args.start_now = False
        self.args.after_id = 41
        self.daq.query_max_capture_id.return_value = 42
        self.robot.time_sync.wait_for_sync.side_effect = TimeoutError()
        def query(params, timeout):
            self.assertIsInstance(params, pb.QueryParameters)
            result = pb.QueryStoredCapturesResponse()
            item = result.results.add()
            item.data_id.id = 42
            if not params.only_include_identifiers:
                self.assertEqual([a.group_name for a in params.action_ids], [self.args.group])
                self.assertEqual(params.captures_from_id, 42)
                item.data_id.action_id.action_name = 'dial'
                item.data_id.action_id.group_name = self.args.group
                item.image.image.data = b'\xff\xd8\xffexample'
            return result
        self.daq.query_stored_captures.side_effect = query
        collect(self.store, self.args)
        self.assertEqual(self.store.get('collector_status')['new_images'], 1)
        self.assertEqual(self.store.jobs()[0]['metadata']['action_name'], 'dial')
