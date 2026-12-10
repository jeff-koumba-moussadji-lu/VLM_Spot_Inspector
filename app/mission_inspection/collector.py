"""Read-only polling of Spot's Data Acquisition Store (not Image/RobotCommand APIs).

Only data already saved by an existing mission or teleop acquisition is downloaded.
No mission is uploaded, edited, played, paused or cancelled by this module.
"""
import getpass
import datetime
import json
import os
import time
from .util import clean_error, encode, lock, sha


try:
    from gauge_reader.hints import is_inspection
except ImportError:   # the reader package is optional for a capture-only installation
    def is_inspection(action_name, channel):
        return True

LIVE_SERVICE_CHANNEL = 'spot-gauge-ai-reader'   # live_service.SERVICE_NAME; Spot names its captures after it


def scalar_max(value):
    # The official Python client returns an int, not QueryMaxCaptureIdResponse.
    return int(value if isinstance(value, int) else value.max_capture_id)


def decode_record(record, time_converter=None):
    from google.protobuf.json_format import MessageToDict
    ident = record.data_id
    base = {'data_id': MessageToDict(ident, preserving_proto_field_name=True),
            'action_name': ident.action_id.action_name,
            'group_name': ident.action_id.group_name,
            'channel': ident.channel, 'data_name': ident.data_name,
            'robot_capture_id': int(ident.id),
            'timestamp': ident.action_id.timestamp.ToJsonString(),
            'provenance': 'live_daq_store',
            'mission_id': None,  # group_name is not falsely relabeled as an Orbit mission ID.
            'alignment_status': 'NOT_REPORTED', 'timestamp_clock': 'robot_unsynchronized'}
    if time_converter is not None:
        base['robot_timestamp'] = base['timestamp']
        local_seconds = time_converter.local_seconds_from_robot_timestamp(ident.action_id.timestamp)
        base['timestamp'] = datetime.datetime.fromtimestamp(local_seconds, datetime.timezone.utc).isoformat()
        base['timestamp_clock'] = 'local_utc'
    if record.HasField('image'):
        capture = type(record.image)()
        capture.CopyFrom(record.image)
        data = bytes(capture.image.data)
        capture.image.ClearField('data')
        base['image_capture'] = MessageToDict(capture, preserving_proto_field_name=True)
        return int(ident.id), 'image', data, base
    if record.HasField('metadata'):
        base['associated_metadata'] = MessageToDict(record.metadata, preserving_proto_field_name=True)
        return int(ident.id), 'metadata', None, base
    raise RuntimeError('Unexpected capture type; cursor NOT advanced')


class Poller:
    def __init__(self, store, client, query_factory, namespace, group=None, decoder=decode_record):
        self.store, self.client, self.factory = store, client, query_factory
        self.namespace, self.group, self.decode = namespace, group, decoder
        self.key = 'daq_cursor:' + namespace
        self.semantics = None
        self.skip_snapshots = True

    def query(self, **fields):
        q = self.factory(**fields)
        if self.group:
            q.action_ids.add(group_name=self.group)
        return q

    def initialise(self, start_now=False, after_id=None):
        old = self.store.get(self.key)
        if old is not None:
            # start_now must NEVER reset a saved cursor on restart.
            return int(old)
        if start_now == (after_id is not None):
            raise ValueError('First connection requires exactly one of --start-now or --after-id N')
        cursor = scalar_max(self.client.query_max_capture_id(timeout=15)) if start_now else int(after_id)
        if cursor < 0:
            raise ValueError('after-id must be >= 0')
        self.store.set(self.key, cursor)
        self.store.event('collector_initialised', {'namespace': self.namespace, 'after_id': cursor,
                                                 'start_now': start_now})
        return cursor

    def detect_semantics(self, maximum):
        # Documentation describes both >= and >. Probe an existing global maximum ID,
        # with identifiers only, so we can handle either implementation without skipping an ID.
        q = self.factory(captures_from_id=maximum, only_include_identifiers=True,
                         include_images=True, include_data=True, include_metadata=True,
                         include_alerts=True, include_large=True, order_descending=False)
        result = self.client.query_stored_captures(q, timeout=15)
        ids = [int(r.data_id.id) for r in result.results]
        if any(i < maximum for i in ids):
            raise RuntimeError('Capture-ID filter not respected; refusing to collect')
        if maximum == 0:
            return  # No existing ID from which to infer cursor semantics.
        self.semantics = 'inclusive' if maximum in ids else 'exclusive'
        self.store.event('cursor_semantics', {'namespace': self.namespace, 'mode': self.semantics,
                                            'probe_id': maximum})

    def once(self):
        cursor = self.store.get(self.key)
        if cursor is None:
            raise RuntimeError('Collector cursor has not been initialised')
        maximum = scalar_max(self.client.query_max_capture_id(timeout=15))
        if maximum < cursor:
            raise RuntimeError('Robot capture IDs moved backwards. Stop and use a new --epoch after review.')
        if maximum == 0 or maximum == cursor:
            return 0
        if self.semantics is None:
            self.detect_semantics(maximum)
        begin = cursor + 1 if self.semantics == 'inclusive' else cursor
        q = self.query(captures_from_id=begin, include_images=True, include_metadata=True,
                       order_descending=False)
        response = self.client.query_stored_captures(q, timeout=30)
        items = list(response.results)
        ids = [int(r.data_id.id) for r in items]
        if ids != sorted(ids) or len(ids) != len(set(ids)):
            raise RuntimeError('Unordered or duplicate capture IDs returned; cursor unchanged')
        count = 0
        for item in items:
            ident, kind, data, meta = self.decode(item)
            if ident <= cursor:
                continue
            if ident <= 0:
                raise RuntimeError('Missing stable capture ID')
            key = self.namespace + ':' + str(ident)
            if kind == 'image' and str(meta.get('channel', '')).startswith('project-gauge-ai/'):
                self.store.record(key, 'derived_output_ignored', meta)
            elif kind == 'image' and (str(meta.get('channel', '')).startswith(LIVE_SERVICE_CHANNEL)
                                      or (data and self.store.get('live_output:' + sha(data)))):
                # images the robot stores from our own live-service answer (and the copy of its input):
                # already read by the live service; the step's plain PTZ photo carries the card
                self.store.record(key, 'live_service_output_ignored', meta)
            elif kind == 'image' and self.skip_snapshots and not is_inspection(meta.get('action_name'), meta.get('channel')):
                # body-camera snapshots stored when a mission pauses, resumes or waits are not inspections, and
                # images from other cameras/extensions (acoustic, thermal) are not instruments
                self.store.record(key, 'skipped_not_inspection', meta)
            elif kind == 'image':
                _, new = self.store.enqueue(key, data, meta, mode='live')
                count += int(new)
            elif kind == 'metadata':
                self.store.record(key, kind, meta)
            else:
                raise RuntimeError('Unsupported record type; cursor unchanged')
            # Advance only after this item is durably stored, never to response.max_capture_id.
            self.store.set(self.key, ident)
            cursor = ident
        return count


_QUERY_FIELDS = ('captures_from_id', 'only_include_identifiers', 'include_images', 'include_metadata',
                 'include_data', 'include_alerts', 'include_large', 'order_descending', 'action_ids')


def sdk_query_fields(query_type):
    """Use the same schema check at preflight and connection, across protobuf backends."""
    names = set(query_type.DESCRIPTOR.fields_by_name.keys())
    return {field: field in names for field in _QUERY_FIELDS}


def _failure_text(error):
    # SDK exceptions can contain whole response protos and request headers. Never log their bodies.
    if type(error).__module__.split('.')[0] in ('bosdyn', 'grpc'):
        return type(error).__name__ + ' (SDK response omitted)'
    return clean_error(error)


def retryable_read_error(error):
    """Only retry transport failures, never malformed captures or local disk errors.

    The existing authenticated gRPC channel reconnects on the next read. Reusing
    it does not retain or request the robot password again. A timeout during a
    *write* is deliberately not handled here: its result may be uncertain.
    """
    if isinstance(error, (TimeoutError, ConnectionError)):
        return True
    try:
        from bosdyn.client.exceptions import RetryableRpcError, ResponseTooLargeError
    except ImportError:
        return False
    # Repeating an oversized response cannot fix the query or its memory bound.
    return isinstance(error, RetryableRpcError) and not isinstance(error, ResponseTooLargeError)


def connect(hostname, username=None, credential_fd=None, progress=None):
    stage = progress or (lambda phase: None)
    stage('sdk_schema')
    try:
        import bosdyn.client
        from bosdyn.api import data_acquisition_store_pb2
        from bosdyn.client.data_acquisition_store import DataAcquisitionStoreClient
        from bosdyn.client.directory import DirectoryClient
    except ImportError as error:
        raise RuntimeError('Spot SDK missing in this Python. Run CHECK_SDK.sh; use an SDK-enabled interpreter. '
                           'No host packages were installed.') from error
    factory = data_acquisition_store_pb2.QueryParameters
    missing = [name for name, present in sdk_query_fields(factory).items() if not present]
    if missing:
        raise RuntimeError('SDK is missing required DAQ query fields: ' + ', '.join(missing))
    sdk = bosdyn.client.create_standard_sdk('gauge-mission-readonly-testkit')
    robot = sdk.create_robot(hostname)
    stage('credentials')
    payload = None
    if credential_fd is not None:
        try:
            with os.fdopen(credential_fd, 'r') as pipe:
                raw = pipe.readline(4097)
            if len(raw) > 4096:
                raise ValueError
            credentials = json.loads(raw)
            if 'payload_guid' in credentials:
                payload = (credentials['payload_guid'], credentials['payload_secret'])
                username, password = 'payload', None
                if not all(isinstance(v, str) and v for v in payload):
                    raise ValueError
            else:
                username, password = credentials['username'], credentials['password']
                if not all(isinstance(v, str) and v for v in (username, password)):
                    raise ValueError
            del raw, credentials
        except (ValueError, OSError, TypeError, KeyError):
            raise ValueError('Invalid robot credential pipe; restart from START.sh') from None
    else:
        username = username or os.environ.get('SPOT_USERNAME') or input('Spot ROBOT account username (not Linux SSH): ')
        password = getpass.getpass('Spot ROBOT account password (not logged): ')
    stage('robot_auth')
    try:
        if payload is not None:
            # The Core I/O's own payload credential: one bounded attempt (the SDK helper would wait forever).
            from bosdyn.client.payload_registration import PayloadRegistrationClient
            registration = robot.ensure_client(PayloadRegistrationClient.default_service_name)
            robot.update_user_token(registration.get_payload_auth_token(payload[0], payload[1], timeout=15))
        else:
            robot.authenticate(username, password, timeout=15)
    except Exception as error:
        name = type(error).__name__
        if payload is not None:
            msg = ('Robot did not accept the Core I/O payload credential'
                   if name in ('PayloadNotAuthorizedError', 'PayloadDoesNotExistError', 'InvalidPayloadCredentialsError')
                   else 'Robot authentication with the payload credential did not complete; check that the robot is on')
        elif name == 'InvalidLoginError':
            msg = 'Robot rejected the Spot robot username/password (distinct from Core I/O SSH and Orbit)'
        elif name == 'TemporarilyLockedOutError':
            msg = 'Robot account temporarily locked; wait before retrying'
        else:
            msg = 'Robot authentication did not complete; check robot reachability and account'
        raise RuntimeError('%s [%s]' % (msg, name)) from None
    finally:
        del password, payload
    stage('robot_identity')
    identity = robot.get_cached_robot_id(timeout=15)
    if not identity.serial_number:
        raise RuntimeError('Robot serial unavailable; cannot safely namespace captures')
    stage('daq_directory')
    service = DataAcquisitionStoreClient.default_service_name
    # ensure_client normally resolves an uncached authority via a directory RPC. Perform
    # that read with an explicit timeout, then populate the client-side directory cache.
    entries = robot.ensure_client(DirectoryClient.default_service_name).list(timeout=15)
    if not any(entry.name == service and entry.authority for entry in entries):
        raise RuntimeError('Robot directory does not advertise the DAQ store service: ' + service)
    robot.sync_with_services_list(entries)
    client = robot.ensure_client(service)
    if not all(callable(getattr(client, method, None)) for method in ('query_stored_captures', 'query_max_capture_id')):
        raise RuntimeError('SDK DAQ query methods unavailable')
    return robot, client, factory, identity.serial_number


def collect(store, args):
    from .daq_files import FilePoller, FileDiscoveryPoller
    state = {'service_id': getattr(args, 'service_id', None), 'connected': False, 'failed': False,
             'initialized': False, 'first_poll': None, 'last_poll': None, 'error': None}

    def update(phase, **details):
        state.update(details, phase=phase, at=time.time())
        store.set('collector_status', state)

    robot = None
    failures = 0
    try:
        robot, client, factory, serial = connect(args.robot, args.username, args.credential_fd, progress=update)
        expected_serial = getattr(args, 'expected_robot_serial', None)
        if expected_serial is not None and serial != expected_serial:
            raise RuntimeError('Authenticated robot serial differs from the enrolled robot; collection was not started')
        namespace = 'spot:' + serial + ':' + args.epoch + ':' + sha(encode({'group': args.group}).encode())[:12]
        update('collector_lock', namespace=namespace)
        time_converter = None
        poller = Poller(store, client, factory, namespace, args.group,
                        decoder=lambda record: decode_record(record, time_converter))
        file_poller = FilePoller(store, serial, args.epoch, poller)
        with lock(store.root / ('collector-' + sha(namespace.encode())[:12] + '.lock')):
            update('daq_cursor')
            cursor = poller.initialise(args.start_now, args.after_id)
            if getattr(args, 'discover_daq_files', False):
                file_poller = FileDiscoveryPoller(store, serial, args.epoch, poller, cursor)
            update('daq_query', initialized=True, after_id=cursor)
            # --start-now and an idle store skip the image query in once(). Verify
            # QueryStoredCaptures access even then. Never download image bytes for this check.
            maximum = scalar_max(client.query_max_capture_id(timeout=15))
            poller.detect_semantics(maximum)
            update('time_sync', daq_query_verified=True)
            try:
                sync = robot.time_sync
                sync.wait_for_sync(timeout_sec=10)
                time_converter = sync.endpoint.get_robot_time_converter()
            except Exception as error:
                store.event('clock_sync_unavailable', {'error': _failure_text(error)})
            print('READ-ONLY CAPTURE: robot=%s; after ID=%s; epoch=%s' % (serial, cursor, args.epoch), flush=True)
            print('Existing missions supply the photos. No model, motion, camera steering or mission commands.', flush=True)
            update('daq_poll')
            while True:
                poll_phase = 'daq_poll'
                try:
                    n = poller.once()
                    poll_phase = 'daq_file_poll'
                    file_images, file_channels = file_poller.once(time_converter)
                    n += file_images
                except Exception as error:
                    failures += 1
                    retryable = retryable_read_error(error)
                    update(poll_phase, connected=False, error=_failure_text(error),
                           consecutive_failures=failures, retrying=retryable and not args.once)
                    if args.once or not retryable:
                        raise
                    print('CAPTURE PAUSED:', state['error'], flush=True)
                else:
                    when = time.time()
                    failures = 0
                    update('polling', connected=True, first_poll=state['first_poll'] or when,
                           last_poll=when, new_images=n, new_file_images=file_images,
                           daq_file_channels=file_channels, error=None,
                           consecutive_failures=0, retrying=False)
                    if n:
                        print('Saved %s new image(s); queue=%s' % (n, store.summary()['states']), flush=True)
                    if args.once:
                        return
                # Outages pause collection without dropping a watermark. Keep
                # probing with a bounded backoff so a normal Wi-Fi reconnection
                # does not require another password or lose a running mission.
                time.sleep(min(60, max(2, args.interval) * min(12, 2 ** min(failures, 4))))
    except Exception as error:
        detail = _failure_text(error)
        update(state.get('phase', 'sdk_schema'), connected=False, failed=True, error=detail)
        raise RuntimeError('%s: %s' % (state['phase'], detail)) from None
    except KeyboardInterrupt:
        update('stopped', connected=False)
        raise
    finally:
        # Time sync is read-only; no robot lease was acquired. Accessing robot.time_sync
        # itself starts the thread, so only stop a thread that was already running.
        sync = getattr(robot, '_time_sync_thread', None)
        if sync is not None:
            sync.stop()
