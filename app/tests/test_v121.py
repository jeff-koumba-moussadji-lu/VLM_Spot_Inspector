"""Version 1.2.1: LIVE_TEST, one robot capture through the live service without the tablet."""
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mission_inspection.store import Store  # noqa: E402

try:
    from bosdyn.api import data_acquisition_pb2 as daq, image_pb2
    from mission_inspection import live_test
    HAS_SDK = True
except ImportError:
    HAS_SDK = False


class FakeDaq(object):
    """Spot's data acquisition as seen by the client: capabilities, one capture, its statuses."""

    def __init__(self, store, statuses, offered=True, our_seconds=40.0):
        self.store, self.statuses, self.offered, self.our_seconds = store, list(statuses), offered, our_seconds
        self.sent = None

    def get_service_info(self, timeout=None):
        caps = daq.AcquisitionCapabilityList()
        photo = caps.image_sources.add(service_name='spot-cam-image')
        photo.image_source_names.append('ptz')
        if self.offered:
            worker = caps.network_compute_sources.add()
            worker.server_config.service_name = 'spot-gauge-ai-reader'
            worker.models.data.add(model_name='gauge-reading')
        return caps

    def make_acquire_data_request(self, request, action_name, group_name, min_timeout=None):
        return N(acquisition_requests=request, action_name=action_name, group_name=group_name, min_timeout=min_timeout)

    def acquire_data_from_request(self, request, timeout=None):
        self.sent = request
        # what our live service records when the robot's request arrives and is answered
        ident, _ = self.store.enqueue('ncb:t', b'\xff\xd8\xffx', {'provenance': 'network_compute'}, 'ncb')
        self.store.claim(['ncb'])
        self.store.finish(ident, 'done', {'ok': True, 'result': {'status': 'ok', 'readings': [
            {'field_id': 'f1', 'label': 'Pressure', 'value': 104.3, 'unit': 'PSIG', 'status': 'ok'}]}})
        self.store.set('live_status', {'last_request_at': time.time(), 'last_seconds': self.our_seconds,
                                       'last_status': 'READ', 'last_job': ident, 'last_error': None})
        return daq.AcquireDataResponse(request_id=7)   # what the real SDK call returns

    def get_status(self, request_id, timeout=None):
        assert request_id == 7, 'the request id, not the whole response'
        name = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return daq.GetStatusResponse(status=daq.GetStatusResponse.Status.Value(name))


@unittest.skipUnless(HAS_SDK, 'Spot SDK not installed')
class LiveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(self.tmp.name, disk_reserve=0)

    def tearDown(self):
        self.tmp.cleanup()

    def test_request_is_what_a_saved_inspection_sends(self):
        request = live_test.build_request()
        self.assertEqual([(c.image_service, c.image_request.image_source_name, c.image_request.quality_percent)
                          for c in request.image_captures], [('spot-cam-image', 'ptz', 50)])
        compute = request.network_compute_captures[0]
        self.assertEqual(compute.server_config.service_name, 'spot-gauge-ai-reader')
        self.assertEqual(compute.input_data_bridge.parameters.model_name, 'gauge-reading')
        source = compute.input_data_bridge.image_sources_and_services[0]
        self.assertEqual((source.image_service, source.image_request.image_source_name,
                          source.image_request.image_format), ('spot-cam-image', 'ptz', image_pb2.Image.FORMAT_JPEG))

    def test_capabilities_reports_missing_worker(self):
        fake = FakeDaq(self.store, ['STATUS_COMPLETE'], offered=False)
        self.assertEqual(live_test.capabilities(fake.get_service_info()),
                         {'photo_source': True, 'live_service_model': False})

    def run_test(self, statuses, our_seconds=40.0):
        fake = FakeDaq(self.store, statuses, our_seconds=our_seconds)
        robot = N(authenticate=lambda u, p, timeout=None: None,
                  time_sync=N(wait_for_sync=lambda timeout_sec=None: None), ensure_client=lambda name: fake)
        sdk = N(create_robot=lambda host: robot)
        args = N(robot='192.168.50.3', username='spotadmin', quality=50, timeout=5)
        real_watch = live_test.watch
        with patch('bosdyn.client.create_standard_sdk', return_value=sdk), \
                patch.object(live_test, 'watch', side_effect=lambda c, r, timeout: real_watch(c, r, timeout=timeout, poll=0.01)):
            report = live_test.run(self.store, args, password_fn=lambda prompt: 'secret')
        return fake, report

    def test_photo_acquired_before_our_reading_means_the_robot_can_walk_on(self):
        fake, report = self.run_test(['STATUS_ACQUIRING', 'STATUS_ACQUIRING', 'STATUS_SAVING', 'STATUS_COMPLETE'])
        self.assertEqual(fake.sent.action_name, 'Gauge AI live test')
        self.assertEqual(fake.sent.min_timeout, 5.0)
        self.assertEqual(report['spot']['final_status'], 'STATUS_COMPLETE')
        self.assertIsNotNone(report['spot']['acquired_after_s'])
        self.assertEqual(report['our_service']['key_results'],
                         [{'name': 'Pressure', 'value': 104.3, 'units': 'PSIG', 'roi': 'Gauge AI'}, {'name': 'Reading status', 'value': 2.0, 'units': '', 'roi': 'Gauge AI'}])
        self.assertIn('can let the robot walk on', report['verdict'])
        saved = list((Path(self.tmp.name) / 'live-tests').glob('*.json'))
        self.assertEqual(len(saved), 1)

    def test_acquired_only_after_the_reading_means_the_robot_would_wait(self):
        fake, report = self.run_test(['STATUS_ACQUIRING', 'STATUS_SAVING', 'STATUS_COMPLETE'], our_seconds=0.0)
        self.assertIn('would make the robot wait', report['verdict'])

    def test_errors_and_no_request_are_reported(self):
        timeline = {'acquired_after_s': 1.0, 'finished_after_s': 2.0, 'final_status': 'STATUS_DATA_ERROR', 'errors': ['x']}
        self.assertIn('received no request', live_test.verdict(timeline, None))
        self.assertIsNone(live_test.our_answer(self.store, time.time()))


# Version check moved to test_v123.py.


if __name__ == '__main__':
    unittest.main()
