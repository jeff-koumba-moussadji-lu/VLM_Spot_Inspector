"""Optional additive publication to the robot Data Acquisition Store.

This is NOT an Orbit REST uploader. A successful receipt confirms robot storage;
late synchronization and rendering in the installed Orbit version need a live test.
No lease, image-acquisition request, navigation command, or alarm is generated.
SDK imports occur only when this optional publication path is invoked.
"""
import copy
import io
import json
import time

from .util import atomic_bytes, confined, encode, lock, sha, utcnow
from .collector import _failure_text

CHANNEL_PREFIX = 'project-gauge-ai/'
KEY_RESULTS_CHANNEL = CHANNEL_PREFIX + 'key-results'
PUBLICATION_CONTRACT = 'project-gauge-ai/three-artifact/1'
MAX_MARKED_PIXELS = 16_000_000
NOTE = ('Stored in the robot Data Acquisition Store. Native Orbit late synchronization '
        'and display are UNVERIFIED until checked on the installed instance.')


class PublicationUncertain(RuntimeError):
    """A write might have reached the robot; automatic resubmission is forbidden."""


STATUS_WORDS = {'ok': 'READ', 'needs_review': 'REVIEW', 'unreadable': 'NO READING', 'error': 'NO READING'}


def reading_summary(row):
    """The few lines a person wants first: status, each value with its unit, time taken."""
    card = row.get('card') if isinstance(row.get('card'), dict) else {}
    fields = [{'label': f.get('label'), 'value': f.get('text'), 'unit': f.get('unit'),
               'status': STATUS_WORDS.get(f.get('status'), 'REVIEW')} for f in card.get('fields') or []]
    text = '; '.join(' '.join(str(v) for v in (f['label'], f['value'], f['unit']) if v not in (None, '')) for f in fields)
    details = {str(k): v for k, v in (card.get('details') or []) if v not in (None, '')} \
        if isinstance(card.get('details'), list) else {}
    return {'status': STATUS_WORDS.get(row.get('status'), 'NO READING'), 'text': text or 'No reading',
            'readings': fields, 'details': details, 'notes': list(card.get('notes') or [])[:3],
            'inference_seconds': (row.get('timings') or {}).get('total_seconds')}


def orbit_key_results(document):
    """READ values as Orbit key results [{name, value, units, roi}]; see key_results.py."""
    from .key_results import from_document
    return from_document(document)


def orbit_record(key_results):
    from .key_results import orbit_record as record
    return record(key_results)


def receipts(store, job_id):
    return store.get('daq_publish:' + job_id, {'job_id': job_id, 'artifacts': {}, 'note': NOTE})


def _input(store, job, robot_serial):
    if not robot_serial or not job.get('source_key', '').startswith('spot:' + robot_serial + ':'):
        raise ValueError('Publishing requires the same robot serial as the captured source')
    if job.get('mode') != 'live' or job.get('metadata', {}).get('provenance') != 'live_daq_store':
        raise ValueError('Only original live DAQ captures may be published to the robot')
    if job.get('state') != 'done' or not isinstance(job.get('result'), dict):
        raise ValueError('Publish only a completed job with a stored result')
    original_id = job['metadata'].get('data_id')
    if not isinstance(original_id, dict) or not original_id.get('action_id') or not original_id.get('channel'):
        raise ValueError('Original full DataIdentifier is required')
    try:
        capture_id = int(original_id.get('id', 0))
    except (TypeError, ValueError):
        capture_id = 0
    if capture_id <= 0 or job['source_key'].rsplit(':', 1)[-1] != str(capture_id):
        raise ValueError('Original capture ID must match the durable source identity')
    action = original_id['action_id']
    if not action.get('group_name') or not action.get('action_name') or not action.get('timestamp'):
        raise ValueError('Original action group, name and timestamp are required')
    if str(original_id.get('channel', '')).startswith(CHANNEL_PREFIX):
        raise ValueError('Derived AI captures must not be reprocessed and republished')
    original = confined(store.root, job['image_path'])
    if sha(original.read_bytes()) != job['image_sha256']:
        raise ValueError('Original image checksum mismatch')
    answer = job['result']
    if not isinstance(answer.get('result'), dict):
        raise ValueError('Completed reader output lacks result object')
    # JSON serialization checks finite numbers before any robot write.
    encode(answer)
    return original_id, answer


def _marked_path(store, job):
    row = job['result']['result']
    if row.get('marked_image_path'):
        return confined(store.root, row['marked_image_path'])
    if row.get('marked_image'):
        workspace = confined(store.root, 'attempts/' + job['id'] + '/' +
                             str(job['attempts']) + '/workspace')
        return confined(workspace, row['marked_image'])
    return None


def _struct_safe(value):
    """Keep large integral identifiers exact across protobuf Struct and JSON.

    Struct represents all numeric values as IEEE-754 doubles. Decimal strings
    preserve integers outside that exact range; ordinary readings stay numeric.
    """
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int) and abs(value) > 2 ** 53 - 1:
        return str(value)
    if isinstance(value, list):
        return [_struct_safe(x) for x in value]
    if isinstance(value, dict):
        return {key: _struct_safe(item) for key, item in value.items()}
    return value


def _frozen_document(store, job, original_id, answer):
    folder = confined(store.root, 'publications/' + job['id'] + '/a' + str(job['attempts']))
    document_path = folder / 'document.json'
    if not document_path.exists():
        return folder, None, None
    raw = document_path.read_bytes()
    if len(raw) > 1024 ** 2:
        raise ValueError('Frozen result document exceeds 1 MiB')
    document = json.loads(raw)
    expected_answer = _struct_safe(answer) if document.get('publication_contract') == PUBLICATION_CONTRACT else answer
    expected_id = _struct_safe(original_id) if document.get('publication_contract') == PUBLICATION_CONTRACT else original_id
    if (document.get('job_id') != job['id'] or document.get('source_image_sha256') != job['image_sha256'] or
            document.get('source_data_id') != expected_id or document.get('reader_output') != expected_answer or
            document.get('attempt', job['attempts']) != job['attempts']):
        raise RuntimeError('Frozen publication no longer matches its source/result; preserved for reconciliation')
    receipt = receipts(store, job['id'])
    expected_hash = receipt.get('artifacts', {}).get('metadata', {}).get('payload_sha256')
    if expected_hash is not None and sha(raw) != expected_hash:
        raise RuntimeError('Frozen document differs from its existing receipt')
    return folder, document, raw


def _build_payloads(store, job, original_id, answer):
    try:
        from bosdyn.api import data_acquisition_pb2, image_pb2
        from google.protobuf.json_format import ParseDict
    except ImportError as error:
        raise RuntimeError('Optional DAQ publication needs bosdyn-api in this interpreter') from error
    original = ParseDict(original_id, data_acquisition_pb2.DataIdentifier())
    folder, document, encoded = _frozen_document(store, job, original_id, answer)
    marked = _marked_path(store, job)
    image_bytes = None
    annotation_hash = None
    if document is not None:
        # Never regenerate a committed JPEG with another encoder or retrofit a
        # new artifact into an older, already-published result contract.
        if document.get('derived_image_sha256'):
            image_bytes = (folder / 'marked.jpg').read_bytes()
            if sha(image_bytes) != document['derived_image_sha256']:
                raise RuntimeError('Frozen marked JPEG differs from its result document')
            if document.get('annotation_source_sha256'):
                if marked is None or sha(marked.read_bytes()) != document['annotation_source_sha256']:
                    raise RuntimeError('Original annotation changed after publication preparation')
    elif marked is not None:
        try:
            from PIL import Image
        except ImportError as error:
            raise RuntimeError('Publishing the marked image requires Pillow') from error
        raw = marked.read_bytes()
        if len(raw) > 24 * 1024 ** 2:
            raise ValueError('Marked image exceeds 24 MiB')
        annotation_hash = sha(raw)
        with Image.open(io.BytesIO(raw)) as src:
            if src.width * src.height > MAX_MARKED_PIXELS:
                raise ValueError('Marked image exceeds 16 million pixels')
            src.load()
            buffer = io.BytesIO()
            src.convert('RGB').save(buffer, format='JPEG', quality=95)
            image_bytes = buffer.getvalue()
    data_name = job['id'] + '-a' + str(job['attempts'])
    marked_digest = sha(image_bytes) if image_bytes is not None else None
    if document is None:
        safe_id, safe_answer = _struct_safe(original_id), _struct_safe(answer)
        document = {
            'schema': 'project-gauge-ai/result/1', 'job_id': job['id'], 'attempt': job['attempts'],
            'publication_contract': PUBLICATION_CONTRACT,
            'source_image_sha256': job['image_sha256'], 'source_data_id': safe_id,
            'reader_output': safe_answer, 'derived_image_sha256': marked_digest,
            'derived_image_channel': CHANNEL_PREFIX + 'marked-image' if image_bytes is not None else None,
            'derived_image_data_name': data_name if image_bytes is not None else None,
            'annotation_source_sha256': annotation_hash,
            'result_file_channel': CHANNEL_PREFIX + 'result-json', 'result_file_data_name': data_name,
            'marked_image_available': image_bytes is not None,
            'requested_artifacts_complete': image_bytes is not None,
            'annotation_unavailable': answer['result'].get('annotation_unavailable') if image_bytes is None else None,
            'large_integer_encoding': 'Integers outside the exact IEEE-754 range are decimal strings',
            'review_policy': 'Preserve reader status; a candidate is not a validated reading',
            'orbit_display_note': NOTE,
        }
        row = safe_answer['result']
        if isinstance(row.get('readings'), list):
            document.update(schema='project-gauge-ai/result/2', readings=row['readings'], summary=reading_summary(row),
                            physical_asset_id=row.get('physical_asset_id'),
                            identity_scope=row.get('identity_scope', 'capture'),
                            source_context={key: _struct_safe(job['metadata'].get(key)) for key in (
                                'timestamp', 'timestamp_clock', 'action_name', 'channel', 'group_name',
                                'robot_serial', 'orbit_run_uuid', 'orbit_run_event_uuid', 'orbit_capture_uuid')
                                if job['metadata'].get(key) is not None})
        encoded = encode(document).encode('utf-8')
    if len(encoded) > 1024 ** 2:
        raise ValueError('Result metadata exceeds 1 MiB')
    payloads = []
    if image_bytes is not None:
        from PIL import Image
        if len(image_bytes) > 24 * 1024 ** 2:
            raise ValueError('Outgoing marked JPEG exceeds 24 MiB')
        with Image.open(io.BytesIO(image_bytes)) as image:
            if image.width * image.height > MAX_MARKED_PIXELS:
                raise ValueError('Outgoing marked JPEG exceeds 16 million pixels')
            image.load()
            capture = image_pb2.ImageCapture()
            capture.acquisition_time.CopyFrom(original.action_id.timestamp)
            capture.image.data = image_bytes
            capture.image.rows, capture.image.cols = image.height, image.width
            capture.image.format = image_pb2.Image.FORMAT_JPEG
            capture.image.pixel_format = image_pb2.Image.PIXEL_FORMAT_RGB_U8
        image_id = data_acquisition_pb2.DataIdentifier(action_id=original.action_id,
            channel=CHANNEL_PREFIX + 'marked-image', data_name=data_name)
        payloads.append(('marked_image', 'store_image', capture, image_id, marked_digest))
    metadata = data_acquisition_pb2.AssociatedMetadata()
    metadata.reference_id.CopyFrom(original)
    metadata.metadata.data.update({'project_gauge_ai': document})
    metadata_id = data_acquisition_pb2.DataIdentifier(action_id=original.action_id,
        channel=CHANNEL_PREFIX + 'reading', data_name=data_name)
    payloads.append(('metadata', 'store_metadata', metadata, metadata_id, sha(encoded)))
    if document.get('publication_contract') == PUBLICATION_CONTRACT:
        file_id = data_acquisition_pb2.DataIdentifier(action_id=original.action_id,
            channel=CHANNEL_PREFIX + 'result-json', data_name=data_name)
        payloads.append(('result_json', 'store_data', encoded, file_id, sha(encoded)))
    # Orbit's Key Results: READ values only, as associated metadata that refers to the
    # original inspection photo, nested under "metadata" (form B, proven 23 Nov 2026).
    key_results = orbit_key_results(document)
    if key_results:
        record = orbit_record(key_results)
        kr = data_acquisition_pb2.AssociatedMetadata()
        kr.reference_id.CopyFrom(original)
        kr.metadata.data.update(record)
        kr_id = data_acquisition_pb2.DataIdentifier(action_id=original.action_id,
            channel=KEY_RESULTS_CHANNEL, data_name=data_name)
        payloads.append(('key_results', 'store_metadata', kr, kr_id, sha(encode(record).encode('utf-8'))))
    # Commit exact immutable bytes before the first non-idempotent robot RPC.
    snapshots = {'document.json': encoded}
    if image_bytes is not None:
        snapshots['marked.jpg'] = image_bytes
    for name, data in snapshots.items():
        path = folder / name
        if path.exists() and path.read_bytes() != data:
            raise RuntimeError('Outgoing publication snapshot changed; manual reconciliation required')
    # The document is the commit marker: a crash before its rename leaves no
    # published snapshot that references a not-yet-written marked image.
    for name in sorted(snapshots, key=lambda value: value == 'document.json'):
        path = folder / name
        if not path.exists():
            atomic_bytes(path, snapshots[name])
    return payloads


def publish_job(store, client, job, robot_serial=None):
    """Publish derived artifacts once; preserve receipts before and after each RPC.

    ``robot_serial`` must come from the authenticated robot's GetRobotId response.
    Repeated calls skip confirmed artifacts. A pending/uncertain receipt requires
    exact-content readback reconciliation before any further write. Reads may
    repair a receipt; an absent or ambiguous write is never resubmitted.
    """
    original_id, answer = _input(store, job, robot_serial)
    with lock(store.root / ('publish-' + job['id'] + '.lock')):
        # Construct and freeze ALL artifacts before the first robot mutation,
        # under the same per-job lock used for durable publication receipts.
        payloads = _build_payloads(store, job, original_id, answer)
        for _, method, _, _, _ in payloads:
            if not callable(getattr(client, method, None)):
                raise RuntimeError('SDK client lacks required method: ' + method)
        report = receipts(store, job['id'])
        if report.get('robot_serial') not in (None, robot_serial):
            raise ValueError('Publication receipt belongs to another robot')
        report['robot_serial'] = robot_serial
        report['attempt'] = job['attempts']
        report['publication_contract'] = PUBLICATION_CONTRACT if any(p[0] == 'result_json' for p in payloads) else 'legacy_two_artifact'
        from .daq_readback import schedule_readback
        schedule_readback(store, job)
        for name, method, payload, ident, digest in payloads:
            previous = report['artifacts'].get(name)
            if previous:
                if previous.get('payload_sha256') != digest:
                    raise RuntimeError('Artifact changed after publication began; do not overwrite its receipt')
                if previous.get('state') == 'confirmed':
                    continue
                raise PublicationUncertain('Prior ' + name + ' write is ' + previous.get('state', 'unknown') +
                                           '; inspect robot storage before manual reconciliation')
            receipt = {'state': 'pending', 'started_at': utcnow(), 'method': method,
                       'payload_sha256': digest, 'channel': ident.channel,
                       'data_name': ident.data_name, 'original_data_id': copy.deepcopy(original_id)}
            report['artifacts'][name] = receipt
            store.set('daq_publish:' + job['id'], report)
            try:
                kwargs = {'timeout': 30}
                if method == 'store_data':
                    kwargs['file_extension'] = 'json'
                response = getattr(client, method)(payload, ident, **kwargs)
                saved_id = int(getattr(response, 'id', 0))
                if saved_id <= 0:
                    raise RuntimeError('Store RPC returned no positive capture ID')
                receipt.update(state='confirmed', completed_at=utcnow(), robot_capture_id=str(saved_id))
                store.set('daq_publish:' + job['id'], report)
            except BaseException as error:
                receipt.update(state='uncertain', completed_at=utcnow(), error=_failure_text(error))
                # If this durable write itself fails, the earlier pending state still
                # blocks resubmission after restart.
                store.set('daq_publish:' + job['id'], report)
                raise PublicationUncertain('Result of ' + name + ' store is uncertain; no automatic retry') from error
        report['state'] = 'stored_on_robot'
        report['native_orbit_verified'] = False
        report['key_results_record'] = sum(1 for p in payloads if p[0] == 'key_results')
        if report['key_results_record'] and report['artifacts'].get('key_results', {}).get('state') == 'confirmed':
            tally = store.get('key_results_published') or {}
            done = set(tally.get('recent') or [])
            if job['id'] not in done:
                tally['count'] = int(tally.get('count') or 0) + 1
                tally['recent'] = (list(tally.get('recent') or []) + [job['id']])[-50:]
            tally['at'] = time.time()
            store.set('key_results_published', tally)
        report['marked_image_available'] = 'marked_image' in report['artifacts']
        report['requested_artifacts_complete'] = (report['marked_image_available'] and
            all(name in report['artifacts'] and report['artifacts'][name].get('state') == 'confirmed'
                for name in ('marked_image', 'metadata', 'result_json')))
        report.setdefault('robot_content_verified', False)
        store.set('daq_publish:' + job['id'], report)
        return report
