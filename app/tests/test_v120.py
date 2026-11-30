"""Version 1.2.0: the live reading service (Network Compute Bridge worker) for Orbit Key Results.

The robot, its Network Compute Bridge and Orbit are not available here. These tests use
the real gRPC server and SDK messages, the real queue, and the real worker and reader
child process on a rendered display, so the path from a robot request to the key
results in its answer is exercised; that the robot calls it and Orbit shows it is not.
"""
import functools
import io
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from mission_inspection import key_results  # noqa: E402
from mission_inspection.store import Store  # noqa: E402

try:
    from bosdyn.api import image_pb2, network_compute_bridge_pb2 as ncb
    from google.protobuf.json_format import MessageToDict
    from mission_inspection import live_service
    HAS_SDK = True
except ImportError:
    HAS_SDK = False
try:
    import grpc
    from bosdyn.api import network_compute_bridge_service_pb2_grpc as grpc_api
    from bosdyn.client.server_util import GrpcServiceRunner
    HAS_GRPC = HAS_SDK
except ImportError:
    HAS_GRPC = False
try:
    import cv2  # noqa: F401
    from gauge_reader import ocr
    import gauge_fixture
    from bosdyn.api import data_acquisition_store_pb2 as pb
    from mission_inspection.collector import Poller, decode_record
    from mission_inspection.daq_publish import publish_job
    from mission_inspection.worker import work
    from test_pipeline_end_to_end import FixtureRobotStore
    VISION = HAS_GRPC
except ImportError:
    VISION = False


def inspection1_row():
    """Inspection1, 20 Nov 2026 15:59 UTC, exactly as the robot stored it (card text is rounded)."""
    return {'status': 'ok', 'instrument': 'dial', 'reader': 'gauge_geometry', 'value': 109.3, 'unit': 'psi',
            'readings': [{'field_id': 'gauge-1', 'label': 'INLET PRESSURE', 'text': None, 'value': 109.3,
                          'candidate_value': None, 'unit': 'psi', 'status': 'ok'},
                         {'field_id': 'gauge-2', 'label': 'OUTLET PRESSURE', 'text': None, 'value': 115.9,
                          'candidate_value': None, 'unit': 'psi', 'status': 'ok'}],
            'card': {'fields': [{'label': 'INLET PRESSURE', 'text': '109', 'unit': 'psi', 'status': 'ok'},
                                {'label': 'OUTLET PRESSURE', 'text': '116', 'unit': 'psi', 'status': 'ok'}]},
            'timings': {'total_seconds': 76.0}}


class KeyResultValues(unittest.TestCase):
    def test_reader_values_not_rounded_card_text(self):
        self.assertEqual(key_results.from_result(inspection1_row()), [
            {'name': 'INLET PRESSURE', 'value': 109.3, 'units': 'psi', 'roi': 'Gauge AI'},
            {'name': 'OUTLET PRESSURE', 'value': 115.9, 'units': 'psi', 'roi': 'Gauge AI'}, {'name': 'Reading status', 'value': 2.0, 'units': '', 'roi': 'Gauge AI'}])

    def test_stored_document_uses_reader_values_too(self):
        document = {'reader_output': {'result': inspection1_row()},
                    'summary': {'readings': [{'label': 'INLET PRESSURE', 'value': '109', 'unit': 'psi', 'status': 'READ'}]}}
        self.assertEqual([r['value'] for r in key_results.from_document(document)], [109.3, 115.9, 2.0])

    def test_review_values_are_reported_unusable_ones_left_out(self):
        row = inspection1_row()
        row['readings'][0]['status'] = 'needs_review'
        row['readings'][1]['value'] = float('nan')
        row['status'] = 'needs_review'
        self.assertEqual(key_results.from_result(row), [
            {'name': 'INLET PRESSURE', 'value': 109.3, 'units': 'psi', 'roi': 'Gauge AI'}, {'name': 'Reading status', 'value': 1.0, 'units': '', 'roi': 'Gauge AI'}])
        self.assertEqual(key_results.from_result({'status': 'ok', 'value': True}), [{'name': 'Reading status', 'value': 2.0, 'units': '', 'roi': 'Gauge AI'}])
        self.assertEqual(key_results.from_result(None), [])

    def test_single_value_result_without_fields(self):
        self.assertEqual(key_results.from_result({'status': 'ok', 'value': 66, 'unit': '°F'}),
                         [{'name': 'Reading', 'value': 66.0, 'units': '°F', 'roi': 'Gauge AI'}, {'name': 'Reading status', 'value': 2.0, 'units': '', 'roi': 'Gauge AI'}])


class LiveQueue(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(self.tmp.name, disk_reserve=0)

    def tearDown(self):
        self.tmp.cleanup()

    def test_live_request_is_read_before_older_photos_and_without_settling(self):
        old, _ = self.store.enqueue('spot:R:e:1', b'\xff\xd8\xffolder', {'provenance': 'live_daq_store'}, 'live')
        new, _ = self.store.enqueue('ncb:x', b'\xff\xd8\xfflive', {'provenance': 'network_compute'}, 'ncb')
        self.assertEqual(self.store.claim(['live', 'ncb'], settle=5)['id'], new)
        self.assertIsNone(self.store.claim(['live', 'ncb'], settle=5), 'collected photo still settling')
        self.assertEqual(self.store.claim(['live', 'ncb'], settle=0)['id'], old)

    def test_live_jobs_are_never_queued_for_publication(self):
        ident, _ = self.store.enqueue('ncb:y', b'\xff\xd8\xfflive', {'provenance': 'network_compute'}, 'ncb')
        self.store.claim(['ncb'])
        self.store.finish(ident, 'done', {'ok': True, 'result': inspection1_row()})
        self.assertEqual(self.store.publication_summary()['states'], {})
        self.assertEqual(self.store.live_result_for(self.store.job(ident)['image_sha256'])['id'], ident)


@unittest.skipUnless(HAS_SDK, 'Spot SDK not installed')
class LiveWorkerLogic(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(self.tmp.name, disk_reserve=0)

    def tearDown(self):
        self.tmp.cleanup()

    def jpeg(self, size=(64, 48)):
        from PIL import Image
        out = io.BytesIO()
        Image.new('RGB', size, (90, 120, 150)).save(out, format='JPEG')
        return out.getvalue()

    def request(self, data=None, model=live_service.MODEL_NAME if HAS_SDK else ''):
        request = ncb.WorkerComputeRequest()
        request.input_data.parameters.model_name = model
        image = request.input_data.images.add()
        image.shot.image.data = data if data is not None else self.jpeg()
        image.shot.image.format = image_pb2.Image.FORMAT_JPEG
        image.shot.acquisition_time.FromSeconds(1795000000)
        image.source.name = 'ptz'
        image.image_service = 'spot-cam-image'
        return request

    def finishing_reader(self, row, state='done'):
        store = self.store

        class Reader(object):
            def read(self, data, metadata):
                ident, _ = store.enqueue('ncb:t', data, metadata, mode='ncb')
                store.claim(['ncb'])
                if state != 'processing':
                    store.finish(ident, state, {'ok': state == 'done', 'result': row} if state == 'done' else None,
                                 None if state == 'done' else 'reader error')
                return store.job(ident)
        return Reader()

    def test_models_listed_for_the_robot(self):
        response = live_service.Worker(self.store).list_models(ncb.ListAvailableModelsRequest())
        self.assertEqual(response.status, ncb.NETWORK_COMPUTE_STATUS_SUCCESS)
        self.assertEqual([(m.model_name, [(s.key, s.name) for s in m.output_image_spec]) for m in response.models.data],
                         [('gauge-reading', [('reading', 'Gauge AI reading')])])
        self.assertEqual(list(response.available_models), ['gauge-reading'])

    def test_answer_carries_image_key_results_and_full_result_like_the_thermal_service(self):
        worker = live_service.Worker(self.store, reader=self.finishing_reader(inspection1_row()))
        response = worker.compute(self.request())
        self.assertEqual(response.status, ncb.NETWORK_COMPUTE_STATUS_SUCCESS)
        self.assertEqual(list(response.output_images), ['reading'])
        output = response.output_images['reading']
        self.assertTrue(output.image_response.shot.image.data.startswith(b'\xff\xd8'))
        self.assertEqual(output.image_response.shot.acquisition_time.seconds, 1795000000)
        self.assertEqual(output.image_response.source.name, 'ptz')
        metadata = MessageToDict(output.metadata)
        # same keys as SS6-TI241-1B-02RA thermal-inspection_advanced-anomaly_isotherm.json
        self.assertEqual(metadata['key_results'][0], {'name': 'INLET PRESSURE', 'value': 109.3, 'units': 'psi', 'roi': 'Gauge AI'})
        self.assertEqual(metadata['project_gauge_ai']['status'], 'READ')
        self.assertEqual(metadata['project_gauge_ai']['readings'][1]['value'], 115.9)
        live = self.store.get('live_status')
        self.assertEqual((live['requests'], live['answered'], live['last_status'], live['last_key_results']), (1, 1, 'READ', 3))
        job = self.store.jobs()[0]
        self.assertEqual((job['mode'], job['metadata']['provenance'], job['metadata']['image_service']),
                         ('ncb', 'network_compute', 'spot-cam-image'))

    def test_review_reading_answers_with_its_values_and_status(self):
        row = inspection1_row()
        for field in row['readings']:
            field['status'] = 'needs_review'
        row['status'] = 'needs_review'
        response = live_service.Worker(self.store, reader=self.finishing_reader(row)).compute(self.request())
        metadata = MessageToDict(response.output_images['reading'].metadata)
        self.assertEqual([(k['name'], k['value']) for k in metadata.get('key_results', [])],
                         [('INLET PRESSURE', 109.3), ('OUTLET PRESSURE', 115.9), ('Reading status', 1.0)])
        self.assertEqual(metadata['project_gauge_ai']['status'], 'REVIEW')

    def test_failed_or_unfinished_reading_is_reported_not_invented(self):
        for state in ('blocked', 'processing'):
            store = self.store
            worker = live_service.Worker(store, reader=self.finishing_reader(inspection1_row(), state=state))
            response = worker.compute(self.request())
            self.assertEqual(response.status, ncb.NETWORK_COMPUTE_STATUS_ANALYSIS_FAILED)
            self.assertEqual(len(response.output_images), 0)
            self.assertEqual(store.get('live_status')['last_status'], 'FAILED')
            self.tearDown(); self.setUp()

    def test_wrong_model_or_missing_image_is_refused_without_queueing(self):
        worker = live_service.Worker(self.store, reader=self.finishing_reader(inspection1_row()))
        self.assertEqual(worker.compute(self.request(model='other')).status, ncb.NETWORK_COMPUTE_STATUS_ANALYSIS_FAILED)
        empty = ncb.WorkerComputeRequest()
        self.assertEqual(worker.compute(empty).status, ncb.NETWORK_COMPUTE_STATUS_ANALYSIS_FAILED)
        self.assertEqual(self.store.jobs(), [])

    def test_raw_frames_are_encoded_and_unknown_formats_refused(self):
        image = image_pb2.Image(format=image_pb2.Image.FORMAT_RAW, pixel_format=image_pb2.Image.PIXEL_FORMAT_RGB_U8,
                                rows=2, cols=3, data=bytes(18))
        self.assertTrue(live_service.input_image_bytes(image).startswith(b'\xff\xd8'))
        with self.assertRaises(ValueError):
            live_service.input_image_bytes(image_pb2.Image(format=image_pb2.Image.FORMAT_RLE, data=b'xx'))

    def test_only_ports_the_core_io_firewall_allows(self):
        self.assertTrue(live_service.allowed_port(21600))
        for port in (21443, 20999, 22001, 8080):
            self.assertFalse(live_service.allowed_port(port))

    def test_status_line(self):
        from mission_inspection.service_report import live_line
        now = time.time()
        self.assertIn('not started', live_line({}, now))
        running = {'phase': 'running', 'at': now, 'service_name': 'spot-gauge-ai-reader', 'port': 21600,
                   'robot_reaches_service': True, 'requests': 3, 'last_status': 'READ', 'last_seconds': 41.0,
                   'last_key_results': 3}
        self.assertEqual(live_line(running, now), 'registered as spot-gauge-ai-reader on port 21600 | robot reaches it: yes '
                                                  '| 3 request(s) | last: READ in 41.0 s, 3 key result(s)')
        self.assertIn('STOPPED', live_line(dict(running, at=now - 600), now))
        self.assertIn('NOT REGISTERED', live_line({'phase': 'retrying', 'at': now, 'retry_in': 20, 'error': 'x'}, now))


@unittest.skipUnless(HAS_GRPC, 'needs the Spot SDK and gRPC')
class LiveServiceLoop(unittest.TestCase):
    """Login, directory registration, re-registration and clean stop, against fake robot clients."""

    def setUp(self):
        import os
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(self.tmp.name, disk_reserve=0)
        self.os = os
        self.registrations, self.unregistered, self.logins = [], [], []
        self.alive = True

    def tearDown(self):
        self.tmp.cleanup()

    def pipe(self):
        read_fd, write_fd = self.os.pipe()
        self.os.write(write_fd, b'{"payload_guid": "guid", "payload_secret": "secret"}\n')
        self.os.close(write_fd)
        return read_fd

    def fakes(self, fail_first_login=False):
        test = self

        class KeepAlive(object):
            def __init__(self, client, rpc_interval_seconds=None):
                pass

            def start(self, *registration):
                test.registrations.append(registration)

            def is_alive(self):
                return test.alive

            def shutdown(self):
                pass

            def unregister(self):
                test.unregistered.append(True)

        class Directory(object):
            def get_entry(self, name, timeout=None):
                return N(name=name)

        class Robot(object):
            def ensure_client(self, name):
                return Directory()

        def authenticate(host, credentials):
            test.logins.append((host, sorted(credentials)))
            if fail_first_login and len(test.logins) == 1:
                raise RuntimeError('robot is starting up')
            return Robot()
        return KeepAlive, authenticate

    def run_service(self, until, fail_first_login=False, port=None):
        import socket as socket_module
        if port is None:
            for candidate in range(21600, 21700):
                probe = socket_module.socket()
                try:
                    probe.bind(('', candidate))
                    port = candidate
                    break
                except OSError:
                    continue
                finally:
                    probe.close()
        KeepAlive, authenticate = self.fakes(fail_first_login)
        stop = threading.Event()
        args = N(port=port, robot='192.168.50.3', credential_fd=self.pipe(), service_id='svc', stop_event=stop,
                 check_seconds=0.05, retry_seconds=0.05)
        with patch('bosdyn.client.directory_registration.DirectoryRegistrationKeepAlive', KeepAlive), \
                patch.object(live_service, '_authenticate', authenticate), \
                patch.object(live_service, 'local_address_towards', return_value='192.168.50.5'), \
                patch.object(live_service, 'robot_reaches_us', return_value=True):
            thread = threading.Thread(target=live_service.serve, args=(self.store, args),
                                      kwargs={'sleep': lambda s: time.sleep(0.01)})
            thread.start()
            deadline = time.time() + 10
            while time.time() < deadline and not until():
                time.sleep(0.02)
            reached = until()
            stop.set()
            thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        return reached, port

    def test_registers_as_a_network_compute_worker_and_unregisters_on_stop(self):
        reached, port = self.run_service(lambda: (self.store.get('live_status') or {}).get('phase') == 'running')
        self.assertTrue(reached)
        self.assertEqual(self.registrations, [('spot-gauge-ai-reader', 'bosdyn.api.NetworkComputeBridgeWorker',
                                               'spot-gauge-ai-reader.spot.robot', '192.168.50.5', port)])
        self.assertEqual(self.logins, [('192.168.50.3', ['payload_guid', 'payload_secret'])])
        self.assertEqual(self.unregistered, [True])
        status = self.store.get('live_status')
        self.assertEqual((status['phase'], status['registered']), ('stopped', False))

    def test_a_refused_login_is_retried_and_a_lapsed_registration_is_renewed(self):
        def lapse_then_renew():
            if len(self.registrations) == 1:
                self.alive = False
            elif len(self.registrations) >= 2:
                self.alive = True
            return len(self.registrations) >= 2 and (self.store.get('live_status') or {}).get('phase') == 'running'
        reached, _ = self.run_service(lapse_then_renew, fail_first_login=True)
        self.assertTrue(reached)
        self.assertGreaterEqual(len(self.logins), 3, 'first login refused, then one per registration')

    def test_refuses_ports_the_core_io_does_not_open(self):
        with self.assertRaises(ValueError):
            live_service.serve(self.store, N(port=8080, robot='r', credential_fd=None))


@unittest.skipUnless(VISION, 'needs the Spot SDK, gRPC and the bundled vision libraries')
class LiveEndToEnd(unittest.TestCase):
    """Robot-shaped gRPC request -> queue -> real worker and reader -> key results; then the same
    photo through the 1.1.1 collector path reuses that result and is published as before."""

    def setUp(self):
        if ocr.self_test().get('ready') is not True:
            self.skipTest('bundled text recognition is not installed')
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / 'spool', disk_reserve=0)
        self.registry = self.root / 'gauges.json'
        reader = live_service.QueueReader(self.store, wait_seconds=180, poll=0.2)
        self.runner = GrpcServiceRunner(live_service.servicer_for(live_service.Worker(self.store, reader=reader)),
                                        grpc_api.add_NetworkComputeBridgeWorkerServicer_to_server, port=0,
                                        force_sigint_capture=False)
        self.channel = grpc.insecure_channel('127.0.0.1:%d' % self.runner.port)
        self.stub = grpc_api.NetworkComputeBridgeWorkerStub(self.channel)

    def tearDown(self):
        self.channel.close()
        self.runner.stop()
        self.tmp.cleanup()

    def work(self):
        args = N(enable_inference=True, strategy='fast', reader='gauge', legacy_root=str(self.root / 'absent'),
                 bindings=None, gauges=str(self.registry), allow_live=True, limit=1, watch=False,
                 timeout=120, service_id='test-worker')
        with patch('mission_inspection.worker.memory', return_value={'MemAvailable': 8 * 1024 ** 3}), \
                patch('mission_inspection.worker.model_idle', side_effect=AssertionError('model must not be contacted')):
            work(self.store, args)

    def test_robot_request_returns_key_results_and_the_card_reuses_them(self):
        from PIL import Image
        drawing = gauge_fixture.render_display()
        buffer = io.BytesIO()
        Image.fromarray(drawing[:, :, ::-1] if getattr(drawing, 'ndim', 0) == 3 else drawing).convert('RGB').save(
            buffer, format='JPEG', quality=95)
        photo = buffer.getvalue()
        request = ncb.WorkerComputeRequest()
        request.header.request_timestamp.FromSeconds(1795000000)
        request.input_data.parameters.model_name = 'gauge-reading'
        image = request.input_data.images.add()
        image.shot.image.data = photo
        image.shot.image.format = image_pb2.Image.FORMAT_JPEG
        image.source.name = 'ptz'
        image.image_service = 'spot-cam-image'

        listed = self.stub.ListAvailableModels(ncb.ListAvailableModelsRequest(), timeout=10)
        self.assertEqual(listed.models.data[0].model_name, 'gauge-reading')
        self.assertEqual(listed.header.error.code, 1)

        answer = {}
        call = threading.Thread(target=lambda: answer.update(r=self.stub.WorkerCompute(request, timeout=170)))
        call.start()
        for _ in range(100):
            if self.store.jobs():
                break
            time.sleep(0.1)
        self.assertEqual(self.store.jobs()[0]['mode'], 'ncb')
        self.work()                                    # the real worker reads it in its child process
        call.join(timeout=180)
        response = answer['r']
        self.assertEqual(response.header.error.code, 1)
        self.assertEqual(response.status, ncb.NETWORK_COMPUTE_STATUS_SUCCESS)
        output = response.output_images['reading']
        self.assertTrue(output.image_response.shot.image.data.startswith(b'\xff\xd8'))
        found = [(r['name'].replace(' ', '').lower(), r['value'], r['units'])
                 for r in MessageToDict(output.metadata)['key_results']]
        self.assertEqual(found, [('motorspeedused', 893.45, 'rpm'), ('outputfrequency', 45.0, 'Hz'),
                                 ('motorcurrent', 45.29, 'A'), ('readingstatus', 2.0, '')])

        # The robot also stored the plain photo (identical bytes): the 1.1.1 path reuses the reading.
        response_pb = pb.QueryStoredCapturesResponse()
        record = response_pb.results.add()
        record.data_id.id = 77
        record.data_id.channel = 'spot-cam-ptz'
        record.data_id.data_name = 'fixture-original-77'
        record.data_id.action_id.action_name = 'Inspection3'
        record.data_id.action_id.group_name = 'fixture-autowalk-group'
        record.data_id.action_id.timestamp.FromSeconds(int(time.time()))
        record.image.image.data = photo
        robot = FixtureRobotStore(record)
        converter = N(local_seconds_from_robot_timestamp=lambda stamp: stamp.ToSeconds())
        poller = Poller(self.store, robot, pb.QueryParameters, 'spot:FIXTURE-ROBOT:epoch',
                        decoder=functools.partial(decode_record, time_converter=converter))
        poller.initialise(after_id=76)
        self.assertEqual(poller.once(), 1)
        with self.store.connection() as db:
            db.execute("UPDATE jobs SET created=created-10 WHERE mode='live'")
        live_read = [j for j in self.store.jobs() if j['mode'] == 'ncb'][0]
        attempts_before = sorted(p.name for p in (self.store.root / 'attempts').iterdir())
        self.work()
        collected = [j for j in self.store.jobs() if j['mode'] == 'live'][0]
        self.assertEqual(collected['state'], 'done', collected['error'])
        self.assertEqual(collected['result']['result_reused_from']['job'], live_read['id'])
        self.assertEqual(sorted(p.name for p in (self.store.root / 'attempts').iterdir()), attempts_before,
                         'no second reading')
        report = publish_job(self.store, robot, collected, robot_serial='FIXTURE-ROBOT')
        self.assertEqual(report['state'], 'stored_on_robot')
        # marked image, reading record, result JSON as in 1.1.1, plus (1.2.4) the Orbit Key Results record
        self.assertEqual(len(robot.calls), 4)
        data = MessageToDict(robot.calls[3][1].metadata)['data']
        self.assertEqual([r['value'] for r in data['metadata']['key_results']], [893.45, 45.0, 45.29, 2.0])


# Version check moved to test_v121.py.


if __name__ == '__main__':
    unittest.main()
