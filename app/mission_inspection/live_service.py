"""Live reading service: Spot calls it at an inspection, Orbit shows its answer as Key Results.

This is a Network Compute Bridge worker, the same kind of service as Orbit's own thermal
inspection. An inspection that uses it sends its photo here; the photo is read by the
kit's existing worker (one read at a time, same memory guards and deadlines) and the
answer goes back to the robot as:

* an output image ``reading``: the marked photo (the original photo if no marks exist),
* that image's ``metadata.key_results``: [{name, value, units, roi}] for each READ value,
  unrounded (see key_results.py), and ``metadata.project_gauge_ai``: the full result,
  values that need review and the reasons included.

Set the inspection to complete after the photo is acquired, and the robot walks on
while the reading is made. The service listens on a Core I/O port in the range Boston
Dynamics opens for payload services (21000-22000, except 21443) and is reachable from
the robot only. It never commands the robot and holds no lease.
"""
import io
import json
import math
import signal
import socket
import threading
import time
import uuid

from .daq_publish import reading_summary
from .key_results import from_result
from .util import clean_error, confined, utcnow

SERVICE_NAME = 'spot-gauge-ai-reader'
SERVICE_TYPE = 'bosdyn.api.NetworkComputeBridgeWorker'
AUTHORITY = SERVICE_NAME + '.spot.robot'
MODEL_NAME = 'gauge-reading'
OUTPUT_KEY = 'reading'
OUTPUT_NAME = 'Gauge AI reading'
DEFAULT_PORT = 21600
WAIT_SECONDS = 300
PROVENANCE = 'network_compute'
WORDS = {'ok': 'READ', 'needs_review': 'REVIEW', 'unreadable': 'NO READING', 'error': 'NO READING'}


def allowed_port(port):
    return isinstance(port, int) and 21000 <= port <= 22000 and port != 21443


def _json_safe(value):
    """Plain JSON for a protobuf Struct: finite numbers, exact large integers as text."""
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, int):
        return value if abs(value) <= 2 ** 53 else str(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return str(value)


def input_image_bytes(image):
    """Encoded bytes for one bosdyn.api.Image; RAW 8-bit frames are encoded as JPEG."""
    from bosdyn.api import image_pb2
    if image.format in (image_pb2.Image.FORMAT_JPEG, image_pb2.Image.FORMAT_UNKNOWN) and image.data[:2] == b'\xff\xd8':
        return bytes(image.data)
    if image.data[:8] == b'\x89PNG\r\n\x1a\n':
        return bytes(image.data)
    if image.format == image_pb2.Image.FORMAT_RAW:
        from PIL import Image
        modes = {image_pb2.Image.PIXEL_FORMAT_RGB_U8: ('RGB', 3), image_pb2.Image.PIXEL_FORMAT_RGBA_U8: ('RGBA', 4),
                 image_pb2.Image.PIXEL_FORMAT_GREYSCALE_U8: ('L', 1)}
        if image.pixel_format not in modes:
            raise ValueError('Unsupported raw pixel format; use a JPEG image source such as spot-cam-ptz')
        mode, channels = modes[image.pixel_format]
        if len(image.data) != image.rows * image.cols * channels:
            raise ValueError('Raw image size does not match its rows and columns')
        frame = Image.frombytes(mode, (image.cols, image.rows), bytes(image.data)).convert('RGB')
        out = io.BytesIO()
        frame.save(out, format='JPEG', quality=95)
        return out.getvalue()
    raise ValueError('Unsupported image format from the image service')


def _jpeg(data):
    from PIL import Image
    with Image.open(io.BytesIO(data)) as src:
        src.load()
        rows, cols = src.height, src.width
        if data[:2] == b'\xff\xd8':
            return data, rows, cols
        out = io.BytesIO()
        src.convert('RGB').save(out, format='JPEG', quality=92)
        return out.getvalue(), rows, cols


class QueueReader(object):
    """Hands one photo to the kit's worker through the queue and waits for its result."""

    def __init__(self, store, wait_seconds=WAIT_SECONDS, poll=0.5, clock=time.monotonic, sleep=time.sleep):
        self.store, self.wait_seconds, self.poll, self.clock, self.sleep = store, wait_seconds, poll, clock, sleep

    def read(self, data, metadata):
        ident, _ = self.store.enqueue('ncb:' + uuid.uuid4().hex, data, metadata, mode='ncb')
        deadline = self.clock() + self.wait_seconds
        while True:
            job = self.store.job(ident)
            if job['state'] in ('done', 'error', 'blocked') or self.clock() >= deadline:
                return job
            self.sleep(self.poll)


def result_document(job):
    """What travels next to the key results: status, every field and why, never a guess."""
    answer = job.get('result') or {}
    row = answer.get('result') if isinstance(answer.get('result'), dict) else {}
    readings = [{k: f.get(k) for k in ('field_id', 'label', 'value', 'candidate_value', 'unit', 'status', 'method')
                 if k in f} for f in row.get('readings') or [] if isinstance(f, dict)]
    return _json_safe({
        'schema': 'project-gauge-ai/live-result/1', 'job_id': job['id'],
        'status': WORDS.get(row.get('status'), 'NO READING') if job['state'] == 'done' else 'NO READING',
        'summary': reading_summary(row) if job['state'] == 'done' else None,
        'readings': readings, 'reasons': list(row.get('reasons') or [])[:5],
        'instrument': row.get('instrument'), 'reader': row.get('reader'),
        'inference_seconds': (row.get('timings') or {}).get('total_seconds'),
        'error': job.get('error') if job['state'] != 'done' else None,
        'review_policy': 'Key results list READ values only; values that need review are in readings',
        'kit_version': _version()})


def _version():
    from pathlib import Path
    path = Path(__file__).resolve().parents[1] / 'VERSION'
    return path.read_text().strip() if path.is_file() else None


def build_response(store, job, source):
    """WorkerComputeResponse for a finished (or unfinished) queue job."""
    from bosdyn.api import image_pb2, network_compute_bridge_pb2 as ncb
    response = ncb.WorkerComputeResponse()
    if job['state'] != 'done' or not isinstance((job.get('result') or {}).get('result'), dict):
        response.status = ncb.NETWORK_COMPUTE_STATUS_ANALYSIS_FAILED
        return response
    row = job['result']['result']
    data = None
    if row.get('marked_image_path'):
        try:
            data = confined(store.root, row['marked_image_path']).read_bytes()
        except (OSError, ValueError):
            data = None
    if data is None:
        data = confined(store.root, job['image_path']).read_bytes()
    data, rows, cols = _jpeg(data)
    # Spot stores this image like a photo; the collector must not read our own answer again.
    from .util import sha
    store.set('live_output:' + sha(data), {'job': job['id'], 'at': time.time()})
    output = response.output_images[OUTPUT_KEY]
    shot = output.image_response.shot
    shot.CopyFrom(source.shot)
    shot.image.Clear()
    shot.image.data = data
    shot.image.rows, shot.image.cols = rows, cols
    shot.image.format = image_pb2.Image.FORMAT_JPEG
    shot.image.pixel_format = image_pb2.Image.PIXEL_FORMAT_RGB_U8
    output.image_response.source.CopyFrom(source.source)
    output.image_response.source.rows, output.image_response.source.cols = rows, cols
    output.image_response.status = image_pb2.ImageResponse.STATUS_OK
    output.metadata.update({'key_results': from_result(row), 'project_gauge_ai': result_document(job)})
    response.status = ncb.NETWORK_COMPUTE_STATUS_SUCCESS
    return response


class Worker(object):
    """The servicer logic, independent of gRPC so it can be tested without a network."""

    def __init__(self, store, reader=None, clock=time.time):
        self.store = store
        self.reader = reader or QueueReader(store)
        self.clock = clock
        self.lock = threading.Lock()
        self.counts = {'requests': 0, 'answered': 0, 'failed': 0}

    def _note(self, **detail):
        with self.lock:
            state = dict(self.store.get('live_status') or {})
            state.update(self.counts, **detail)
            state['at'] = self.clock()
            self.store.set('live_status', state)

    def list_models(self, request):
        from bosdyn.api import network_compute_bridge_pb2 as ncb
        response = ncb.ListAvailableModelsResponse()
        response.available_models.append(MODEL_NAME)
        model = response.models.data.add()
        model.model_name = MODEL_NAME
        spec = model.output_image_spec.add()
        spec.key, spec.name = OUTPUT_KEY, OUTPUT_NAME
        response.status = ncb.NETWORK_COMPUTE_STATUS_SUCCESS
        return response

    def compute(self, request):
        from bosdyn.api import network_compute_bridge_pb2 as ncb
        with self.lock:
            self.counts['requests'] += 1
        began = self.clock()
        model = request.input_data.parameters.model_name
        if model and model != MODEL_NAME:
            response = ncb.WorkerComputeResponse(status=ncb.NETWORK_COMPUTE_STATUS_ANALYSIS_FAILED)
            self._failed('Unknown model requested: %s' % model[:80], began)
            return response
        if not request.input_data.images:
            response = ncb.WorkerComputeResponse(status=ncb.NETWORK_COMPUTE_STATUS_ANALYSIS_FAILED)
            self._failed('Request carried no image', began)
            return response
        source = request.input_data.images[0]
        try:
            data = input_image_bytes(source.shot.image)
            stamp = source.shot.acquisition_time
            metadata = {'provenance': PROVENANCE, 'action_name': 'Live: ' + (source.source.name or 'image')[:40],
                        'channel': source.source.name or None, 'image_service': source.image_service or None,
                        'timestamp': utcnow(), 'timestamp_clock': 'local_utc',
                        'robot_acquisition_time': ('%d.%09d' % (stamp.seconds, stamp.nanos)) if stamp.seconds else None,
                        'images_in_request': len(request.input_data.images)}
            job = self.reader.read(data, metadata)
            response = build_response(self.store, job, source)
        except Exception as error:
            self._failed(clean_error(error), began)
            return ncb.WorkerComputeResponse(status=ncb.NETWORK_COMPUTE_STATUS_ANALYSIS_FAILED)
        row = (job.get('result') or {}).get('result') or {}
        if response.status == ncb.NETWORK_COMPUTE_STATUS_SUCCESS:
            with self.lock:
                self.counts['answered'] += 1
            self._note(last_request_at=began, last_seconds=round(self.clock() - began, 1), last_job=job['id'],
                       last_status=WORDS.get(row.get('status'), 'NO READING'),
                       last_key_results=len(from_result(row)), last_error=None)
        else:
            self._failed('Reading did not finish in %d s (state %s); it is kept and finishes in the queue'
                         % (WAIT_SECONDS, job['state']) if job['state'] in ('queued', 'processing')
                         else (job.get('error') or 'Reader returned no result'), began, job=job['id'])
        return response

    def _failed(self, reason, began, job=None):
        with self.lock:
            self.counts['failed'] += 1
        self._note(last_request_at=began, last_seconds=round(self.clock() - began, 1), last_job=job,
                   last_status='FAILED', last_error=str(reason)[:200])


def servicer_for(worker):
    from bosdyn.api import network_compute_bridge_pb2 as ncb, network_compute_bridge_service_pb2_grpc as grpc_api
    from bosdyn.api import header_pb2
    from bosdyn.client.server_util import populate_response_header

    class Servicer(grpc_api.NetworkComputeBridgeWorkerServicer):
        def ListAvailableModels(self, request, context):
            response = worker.list_models(request)
            populate_response_header(response, request)
            return response

        def WorkerCompute(self, request, context):
            response = worker.compute(request)
            populate_response_header(response, request)
            return response

        def NetworkCompute(self, request, context):
            # The older single-call API. The robot uses WorkerCompute with this worker type.
            response = ncb.NetworkComputeResponse(status=ncb.NETWORK_COMPUTE_STATUS_ANALYSIS_FAILED)
            populate_response_header(response, request, header_pb2.CommonError.CODE_INVALID_REQUEST,
                                     'Use WorkerCompute (Network Compute Bridge worker API)')
            return response

    return Servicer()


def local_address_towards(robot, port=443):
    """The Core I/O address the robot uses to reach us (192.168.50.5 on a standard payload)."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect((robot, port))
        return probe.getsockname()[0]
    finally:
        probe.close()


def _read_credentials(fd):
    import os
    with os.fdopen(fd, 'r') as pipe:
        raw = pipe.readline(4097)
    value = json.loads(raw)
    if set(value) not in ({'username', 'password'}, {'payload_guid', 'payload_secret'}) or \
            not all(isinstance(v, str) and v for v in value.values()):
        raise ValueError('Invalid robot credential pipe')
    return value


def _authenticate(robot_host, credentials):
    import bosdyn.client
    sdk = bosdyn.client.create_standard_sdk('spot-gauge-ai-live')
    robot = sdk.create_robot(robot_host)
    if 'payload_guid' in credentials:
        from bosdyn.client.payload_registration import PayloadRegistrationClient
        registration = robot.ensure_client(PayloadRegistrationClient.default_service_name)
        robot.update_user_token(registration.get_payload_auth_token(
            credentials['payload_guid'], credentials['payload_secret'], timeout=15))
    else:
        robot.authenticate(credentials['username'], credentials['password'], timeout=15)
    return robot


def robot_reaches_us(robot, timeout=15):
    """Ask the robot's own Network Compute Bridge to list our models: proves robot -> Core I/O."""
    from bosdyn.api import network_compute_bridge_pb2 as ncb
    from bosdyn.client.network_compute_bridge_client import NetworkComputeBridgeClient
    client = robot.ensure_client(NetworkComputeBridgeClient.default_service_name)
    request = ncb.ListAvailableModelsRequest(server_config=ncb.NetworkComputeServerConfiguration(service_name=SERVICE_NAME))
    response = client.list_available_models_command(request, timeout=timeout)
    return any(m.model_name == MODEL_NAME for m in response.models.data) or MODEL_NAME in response.available_models


def serve(store, args, sleep=time.sleep):
    """Run until SIGTERM: serve requests, keep the robot directory entry alive, log in again when needed."""
    from bosdyn.api import network_compute_bridge_service_pb2_grpc as grpc_api
    from bosdyn.client.directory_registration import DirectoryRegistrationClient, DirectoryRegistrationKeepAlive
    from bosdyn.client.server_util import GrpcServiceRunner
    port = int(args.port)
    if not allowed_port(port):
        raise ValueError('Live service port must be 21000-22000 (not 21443): the Core I/O firewall allows only those')
    credentials = _read_credentials(args.credential_fd)
    stopping = getattr(args, 'stop_event', None) or threading.Event()
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, lambda *_: stopping.set())
        signal.signal(signal.SIGINT, lambda *_: stopping.set())
    check_every = float(getattr(args, 'check_seconds', 30))
    retry_step = float(getattr(args, 'retry_seconds', 10))
    worker = Worker(store)
    base = {'service_id': getattr(args, 'service_id', None), 'service_name': SERVICE_NAME, 'model': MODEL_NAME,
            'port': port, 'registered': False, 'robot_reaches_service': None}
    store.set('live_status', dict(base, phase='starting', at=time.time(), last_poll=time.time()))
    runner = GrpcServiceRunner(servicer_for(worker), grpc_api.add_NetworkComputeBridgeWorkerServicer_to_server,
                               port=port, max_workers=4, force_sigint_capture=False)
    keepalive = None
    failures = 0
    try:
        while not stopping.is_set():
            try:
                robot = _authenticate(args.robot, credentials)
                host = local_address_towards(args.robot)
                keepalive = DirectoryRegistrationKeepAlive(
                    robot.ensure_client(DirectoryRegistrationClient.default_service_name), rpc_interval_seconds=10)
                keepalive.start(SERVICE_NAME, SERVICE_TYPE, AUTHORITY, host, port)
                reaches = None
                try:
                    reaches = robot_reaches_us(robot)
                except Exception as error:
                    reaches = 'check failed: ' + clean_error(error)[:120]
                state = dict(store.get('live_status') or {}, **base)
                state.update(phase='running', registered=True, host=host, robot_reaches_service=reaches,
                             registered_at=utcnow(), error=None, at=time.time(), last_poll=time.time())
                store.set('live_status', state)
                print('LIVE SERVICE REGISTERED | %s at %s:%d | robot reaches it: %s' % (SERVICE_NAME, host, port, reaches),
                      flush=True)
                failures = 0
                checked = time.monotonic()
                reach_checked = time.monotonic()
                while not stopping.is_set():
                    sleep(1.0)
                    if time.monotonic() - checked < check_every:
                        continue
                    checked = time.monotonic()
                    state = dict(store.get('live_status') or {})
                    if not keepalive.is_alive():
                        raise RuntimeError('Directory keep-alive stopped')
                    try:
                        robot.ensure_client('directory').get_entry(SERVICE_NAME, timeout=10)
                    except Exception as error:
                        raise RuntimeError('Our directory entry is no longer readable: ' + clean_error(error)[:120])
                    state.update(at=time.time(), last_poll=time.time(), phase='running')
                    if time.monotonic() - reach_checked >= 300:
                        reach_checked = time.monotonic()
                        try:
                            state['robot_reaches_service'] = robot_reaches_us(robot)
                        except Exception as error:
                            state['robot_reaches_service'] = 'check failed: ' + clean_error(error)[:120]
                        state['reach_checked_at'] = utcnow()
                    store.set('live_status', state)
            except Exception as error:
                failures += 1
                if keepalive is not None:
                    try:
                        keepalive.shutdown()
                    except Exception:
                        pass
                    keepalive = None
                wait = min(12 * retry_step, retry_step * failures)
                state = dict(store.get('live_status') or {}, **base)
                state.update(phase='retrying', registered=False, error=clean_error(error)[:240], retry_in=wait,
                             at=time.time(), last_poll=time.time())
                store.set('live_status', state)
                print('LIVE SERVICE: %s; retrying in %d s' % (clean_error(error)[:240], wait), flush=True)
                end = time.monotonic() + wait
                while not stopping.is_set() and time.monotonic() < end:
                    sleep(1.0)
    finally:
        if keepalive is not None:
            try:
                keepalive.shutdown()
                keepalive.unregister()
            except Exception:
                pass
        runner.stop()
        state = dict(store.get('live_status') or {}, **base)
        state.update(phase='stopped', registered=False, at=time.time())
        store.set('live_status', state)
        del credentials
