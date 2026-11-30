"""Verify exact published artifacts through Orbit GETs. Never writes to Orbit.

A robot DAQ receipt alone is not Orbit delivery. This verifier uses the selected
run's linked events/captures and its returned metadataFileUrl, checks the DAQ
export's nested source association, and compares exact original/marked image
bytes plus the complete JSON document. Native UI rendering remains unverified.
"""
import argparse
import datetime
import json
import math
import os
import re
import ssl
import sys
from pathlib import Path
from urllib.parse import quote

from .daq_publish import CHANNEL_PREFIX, receipts
from .orbit import API, IMAGE_LIMIT, OrbitContractError, OrbitHTTPError
from .orbit_probe import check_schema, identifier, linked_rows, make_client, settings, transport
from .store import Store
from .util import atomic_json, confined, encode, read_json, sha, utcnow

MAX_METADATA_BYTES = 16 * 1024 ** 2
MAX_IMAGE_BYTES = 512 * 1024 ** 2
MAX_IMAGES = 1000


def canonical(value):
    """Struct JSON changes integral numbers to floats. Normalize only that detail.

    Booleans stay distinct from numeric values, strings stay exact, array order
    stays exact, and nonfinite/oversized numbers cannot compare successfully.
    """
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise OrbitContractError('Nonfinite JSON number in result document')
        return int(value) if value == int(value) else value
    if isinstance(value, list):
        return [canonical(x) for x in value]
    if isinstance(value, dict) and all(isinstance(k, str) for k in value):
        return {k: canonical(v) for k, v in value.items()}
    raise OrbitContractError('Invalid JSON value in result document')


def same_document(left, right):
    return encode(canonical(left)) == encode(canonical(right))


def stamp(value):
    """Keep nanoseconds while treating equivalent UTC timestamp spellings equally."""
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)', value)
    if not match:
        return None
    try:
        whole = datetime.datetime.fromisoformat(match[1] + match[3].replace('Z', '+00:00'))
        return int(whole.timestamp()) * 10 ** 9 + int((match[2] or '').ljust(9, '0'))
    except (ValueError, OverflowError):
        return None


def same_identifier(left, right, include_record_id=False):
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    la, ra = left.get('action_id'), right.get('action_id')
    if not isinstance(la, dict) or not isinstance(ra, dict):
        return False
    if (not la.get('group_name') or not la.get('action_name') or
            la.get('group_name') != ra.get('group_name') or la.get('action_name') != ra.get('action_name') or
            stamp(la.get('timestamp')) is None or stamp(la.get('timestamp')) != stamp(ra.get('timestamp')) or
            not left.get('channel') or left.get('channel') != right.get('channel') or
            left.get('data_name', '') != right.get('data_name', '')):
        return False
    # Exports from older versions omit the robot-local numeric capture ID. The
    # original full ID is still required inside our exact result document.
    if include_record_id or (left.get('id') and right.get('id')):
        return str(left.get('id', '')) == str(right.get('id', ''))
    return True


def associated_documents(metadata, original_id, data_name):
    """Read only the documented image-nested metadata channel, never global text.

    metadata.json -> actions[] -> data[source channel][] -> metadata[AI channel][]
    A similarly named or identical result elsewhere does not establish association.
    """
    actions = metadata.get('actions') if isinstance(metadata, dict) else None
    if actions is None and isinstance(metadata, dict) and 'action_id' in metadata:
        actions = [metadata]
    if not isinstance(actions, list):
        return []
    found = []
    for action in actions:
        if not isinstance(action, dict) or not isinstance(action.get('data'), dict):
            continue
        images = action['data'].get(original_id['channel'], [])
        if not isinstance(images, list):
            continue
        for image in images:
            if not isinstance(image, dict) or not same_identifier(image.get('data_id'), original_id):
                continue
            associated = image.get('metadata', {}).get(CHANNEL_PREFIX + 'reading', []) if isinstance(image.get('metadata'), dict) else []
            if not isinstance(associated, list):
                continue
            for entry in associated:
                if not isinstance(entry, dict):
                    continue
                expected_id = dict(action_id=original_id['action_id'], channel=CHANNEL_PREFIX + 'reading', data_name=data_name)
                if not same_identifier(entry.get('data_id'), expected_id):
                    continue
                data = entry.get('data')
                document = data.get('project_gauge_ai') if isinstance(data, dict) else None
                if isinstance(document, dict):
                    found.append(document)
    return found


def local_evidence(store, job):
    receipt = receipts(store, job['id'])
    if receipt.get('state') != 'stored_on_robot':
        raise ValueError('Robot publication is not fully confirmed for this job')
    artifacts = receipt.get('artifacts', {})
    if not artifacts or any(x.get('state') != 'confirmed' for x in artifacts.values()):
        raise ValueError('A pending or uncertain DAQ artifact prevents delivery verification')
    meta = artifacts.get('metadata', {})
    if meta.get('channel') != CHANNEL_PREFIX + 'reading':
        raise ValueError('Confirmed structured reading receipt is missing')
    folder = confined(store.root, 'publications/' + job['id'] + '/a' + str(job['attempts']))
    raw = (folder / 'document.json').read_bytes()
    if sha(raw) != meta.get('payload_sha256'):
        raise ValueError('Saved outgoing result document does not match its DAQ receipt')
    document = json.loads(raw)
    if (document.get('job_id') != job['id'] or document.get('source_image_sha256') != job['image_sha256'] or
            not same_identifier(document.get('source_data_id'), job['metadata'].get('data_id'), True)):
        raise ValueError('Saved outgoing result document does not identify this original capture')
    original = confined(store.root, job['image_path']).read_bytes()
    if sha(original) != job['image_sha256']:
        raise ValueError('Local original image checksum mismatch')
    marked_hash = document.get('derived_image_sha256')
    if marked_hash:
        marked = artifacts.get('marked_image', {})
        if (marked.get('channel') != CHANNEL_PREFIX + 'marked-image' or
                marked.get('payload_sha256') != marked_hash or sha((folder / 'marked.jpg').read_bytes()) != marked_hash):
            raise ValueError('Saved outgoing marked image does not match its DAQ receipt')
    elif 'marked_image' in artifacts:
        raise ValueError('Marked image receipt and document disagree')
    contract = document.get('publication_contract')
    if contract is not None and contract != 'project-gauge-ai/three-artifact/1':
        raise ValueError('Unsupported publication contract')
    if contract:
        attachment = artifacts.get('result_json', {})
        if (document.get('attempt') != job['attempts'] or
                document.get('result_file_channel') != CHANNEL_PREFIX + 'result-json' or
                attachment.get('channel') != document.get('result_file_channel') or
                attachment.get('data_name') != document.get('result_file_data_name') or
                attachment.get('method') != 'store_data' or
                attachment.get('payload_sha256') != sha(raw)):
            raise ValueError('Confirmed JSON attachment and frozen document disagree')
    elif 'result_json' in artifacts:
        raise ValueError('JSON attachment receipt lacks its explicit publication contract')
    return receipt, document


def select_jobs(store, run, job_ids):
    if job_ids:
        rows = []
        for ident in dict.fromkeys(job_ids):
            job = store.job(ident)
            if job is None:
                raise ValueError('Requested local job does not exist: ' + ident)
            rows.append(job)
        return rows
    start, end = stamp(run.get('startTime')), stamp(run.get('endTime'))
    if start is None or end is None:
        raise ValueError('For an active or untimed run, select exact local jobs with --job-id')
    rows = []
    for job in store.jobs(100000):
        meta = job.get('metadata', {})
        when = stamp(meta.get('timestamp'))
        if (job['mode'] == 'live' and meta.get('provenance') == 'live_daq_store' and
                meta.get('timestamp_clock') in ('local_utc', 'orbit_api_utc') and when is not None and
                start <= when <= end and job.get('source_key', '').startswith('spot:' + run['robotSerial'] + ':')):
            rows.append(job)
    if not rows:
        raise ValueError('No local captures match this run time and robot. Select an exact job with --job-id from RESULTS.sh.')
    return rows


def verify_delivery(client, store, run_uuid, job_ids=None, report=None):
    report = report if report is not None else {}
    report.update(at=utcnow(), origin=client.url, run_uuid=run_uuid, orbit_writes=0,
                  orbit_api_delivery_verified=False, native_ui_rendering='unverified', jobs=[],
                  scope='Selected local captures only. This check does not establish that every mission inspection was captured.',
                  selection='explicit_job_ids' if job_ids else 'same_robot_and_synchronized_run_time')
    key = identifier(run_uuid, 'run UUID')
    report['stage'] = 'selected_run'
    run = client.get_json(API + 'runs/' + quote(key, safe=''))
    if run.get('uuid') != key or not run.get('robotSerial'):
        raise OrbitContractError('Run identity or robot serial missing')
    jobs = select_jobs(store, run, job_ids)
    if len(jobs) > 1000:
        raise ValueError('Select at most 1000 jobs per verification')
    pending = []
    for job in jobs:
        row = dict(job_id=job['id'], attempt=job['attempts'], source_image_sha256=job['image_sha256'],
                   status='unverified', orbit_api_delivery_verified=False, native_ui_rendering='unverified',
                   origin=client.url, run_uuid=key, checked_at=utcnow(), checks={})
        report['jobs'].append(row)
        try:
            receipt, document = local_evidence(store, job)
            if receipt.get('robot_serial') != run['robotSerial']:
                raise ValueError('Selected Orbit run belongs to a different robot')
            row['checks']['local_receipts_and_bytes'] = True
            row['document_sha256'] = receipt['artifacts']['metadata']['payload_sha256']
            row['marked_image_sha256'] = document.get('derived_image_sha256')
            row['result_json_sha256'] = (receipt['artifacts'].get('result_json') or {}).get('payload_sha256')
            row['requested_artifacts_complete'] = bool(document.get('requested_artifacts_complete',
                                                                      document.get('derived_image_sha256')))
            pending.append((job, receipt, document, row))
        except (ValueError, OSError, KeyError) as error:
            row['reason'] = str(error) if not isinstance(error, OSError) else 'Outgoing publication snapshot is unavailable. This verifier requires a v0.3 publication.'
    if pending:
        report['stage'] = 'linked_events_and_artifacts'
        events = linked_rows(client, 'run_events', 'runUuid', key)
        sources = {document['source_data_id']['channel'] for _, _, document, _ in pending}
        metadata_cache, image_cache = {}, {}
        metadata_bytes = image_bytes = image_count = 0
        evidence = []
        for event in events:
            # Exact action names are only an early filter. Never sufficient proof.
            if not any(event.get('actionName') == doc['source_data_id']['action_id']['action_name'] for _, _, doc, _ in pending):
                continue
            caps = linked_rows(client, 'run_captures', 'runEventUuid', event['uuid'])
            meta_url = event.get('metadataFileUrl')
            exported = None
            if meta_url:
                if meta_url not in metadata_cache:
                    raw = client.get_bytes(meta_url, limit=min(4 * 1024 ** 2, MAX_METADATA_BYTES - metadata_bytes))
                    metadata_bytes += len(raw)
                    if metadata_bytes >= MAX_METADATA_BYTES:
                        raise OrbitContractError('Selected run metadata exceeds proof byte limit')
                    try:
                        exported = json.loads(raw)
                    except (ValueError, UnicodeError):
                        raise OrbitContractError('Event metadataFileUrl did not return JSON') from None
                    metadata_cache[meta_url] = exported
                exported = metadata_cache[meta_url]
            images = []
            for cap in caps:
                channel = cap.get('channelName')
                if channel not in sources | {CHANNEL_PREFIX + 'marked-image', CHANNEL_PREFIX + 'result-json'} or not cap.get('dataUrl'):
                    continue
                url = cap['dataUrl']
                if url not in image_cache:
                    image_count += 1
                    if image_count > MAX_IMAGES:
                        raise OrbitContractError('Selected run exceeds image proof count limit')
                    limit = 1024 ** 2 if channel == CHANNEL_PREFIX + 'result-json' else IMAGE_LIMIT
                    raw = client.get_bytes(url, limit=min(limit, MAX_IMAGE_BYTES - image_bytes))
                    image_bytes += len(raw)
                    if image_bytes >= MAX_IMAGE_BYTES:
                        raise OrbitContractError('Selected run exceeds image proof byte limit')
                    image_cache[url] = sha(raw)
                images.append(dict(uuid=cap['uuid'], channel=channel, sha256=image_cache[url],
                                   key_results=cap.get('keyResults') if isinstance(cap.get('keyResults'), list) else []))
            evidence.append((event, exported, images))
        report['coverage'] = dict(events_checked=len(evidence), metadata_bytes=metadata_bytes,
                                  image_bytes=image_bytes, image_downloads=image_count)
        for job, receipt, document, row in pending:
            matches = []
            source_id = document['source_data_id']
            for event, exported, images in evidence:
                if event.get('actionName') != source_id['action_id']['action_name']:
                    continue
                docs = associated_documents(exported, source_id, receipt['artifacts']['metadata']['data_name'])
                docs = [doc for doc in docs if same_document(doc, document)]
                originals = [im for im in images if im['channel'] == source_id['channel'] and im['sha256'] == document['source_image_sha256']]
                marked = [im for im in images if im['channel'] == CHANNEL_PREFIX + 'marked-image' and im['sha256'] == document.get('derived_image_sha256')]
                needs_attachment = document.get('publication_contract') == 'project-gauge-ai/three-artifact/1'
                attachments = [im for im in images if im['channel'] == CHANNEL_PREFIX + 'result-json' and
                               im['sha256'] == receipt['artifacts']['metadata']['payload_sha256']]
                # A duplicated source/document is ambiguous, even if the values agree.
                if (len(docs) == 1 and len(originals) == 1 and
                        (not document.get('derived_image_sha256') or len(marked) == 1) and
                        (not needs_attachment or len(attachments) == 1)):
                    matches.append((event, originals[0], marked[0] if marked else None,
                                    attachments[0] if needs_attachment else None))
            if len(matches) == 1:
                event, original, marked, attachment = matches[0]
                row.update(status='verified', orbit_api_delivery_verified=True, verified_at=utcnow(),
                           event_uuid=event['uuid'], original_capture_uuid=original['uuid'],
                           marked_capture_uuid=marked['uuid'] if marked else None,
                           result_json_capture_uuid=attachment['uuid'] if attachment else None,
                           publication_contract=document.get('publication_contract', 'legacy-associated-metadata'),
                           metadata_source='RunEvent.metadataFileUrl, source-image nested AssociatedMetadata')
                # Read-only report: did Orbit turn our metadata.key_results into native key results?
                shown = {name: cap['key_results'] for name, cap in (('original', original), ('marked_image', marked),
                         ('result_json', attachment)) if cap and cap.get('key_results')}
                row['orbit_key_results'] = shown
                row['orbit_key_results_shown'] = bool(shown)
                row['checks'].update(original_bytes=True, metadata_content=True, source_association=True,
                                     marked_bytes=True if document.get('derived_image_sha256') else 'not_produced',
                                     result_json_bytes=True if attachment else 'not_part_of_legacy_contract')
            else:
                row['reason'] = ('Multiple exact matches are ambiguous' if len(matches) > 1 else
                                 'Exact original image, nested reading metadata, marked image and required JSON attachment were not all found together. Wait for sync, then retry. Channel names alone are insufficient.')
    for row in report['jobs']:
        store.set('orbit_delivery:' + row['job_id'], row)
    report['orbit_api_delivery_verified'] = bool(report['jobs']) and all(x['orbit_api_delivery_verified'] for x in report['jobs'])
    report['stage'] = 'exact_artifacts_verified' if report['orbit_api_delivery_verified'] else 'delivery_unverified'
    return report


def arguments(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--url', help='Orbit HTTPS origin, otherwise prompted')
    p.add_argument('--orbit-config', help='Optional existing private-token config')
    p.add_argument('--ca-file', help='Trusted private CA PEM file')
    p.add_argument('--token-file', help='Private mode-600 API-token file, otherwise hidden prompt')
    p.add_argument('--spec-file', help='Optional trusted instance OpenAPI JSON')
    p.add_argument('--run-uuid', required=True, help='Exact mission run UUID from CHECK_ORBIT.sh')
    p.add_argument('--job-id', action='append', help='Exact local job ID from RESULTS.sh; repeat as needed')
    p.add_argument('--spool', default=os.environ.get('MISSION_SPOOL', str(Path.home() / 'autowalk-ai-data')))
    p.add_argument('--report', help='Optional verification JSON path')
    return p.parse_args(argv)


def main(argv=None):
    opts = arguments(argv)
    report = dict(at=utcnow(), stage='configuration', orbit_writes=0, robot_writes=0,
                  orbit_api_delivery_verified=False, native_ui_rendering='unverified')
    code = 2
    try:
        root = Path(opts.spool).expanduser().resolve()
        if not (root / 'queue.sqlite3').is_file():
            raise ValueError('Existing queue.sqlite3 not found in --spool')
        cfg = settings(opts)
        report['origin'] = cfg['url']
        transport(cfg, report)
        client = make_client(cfg)
        report['stage'] = 'authenticate'
        raw = client.get_bytes(API + 'api_token/authenticate')
        if raw.lstrip().startswith(b'<'):
            raise OrbitContractError('Authentication returned markup')
        report['token_authenticated'] = True
        check_schema(client, report, opts.spec_file or client.config.get('spec_file'))
        verify_delivery(client, Store(root), opts.run_uuid, opts.job_id, report)
        code = 0 if report['orbit_api_delivery_verified'] else 2
    except (KeyboardInterrupt, EOFError):
        report['error'] = 'Cancelled'
    except OrbitHTTPError as error:
        report['http_status'] = error.status
        report['error'] = {401: 'Invalid or expired Orbit API token', 403: 'Token cannot read a required resource',
                           404: 'Required resource not found on this Orbit instance'}.get(error.status, 'Orbit rejected a required GET')
    except ssl.SSLCertVerificationError:
        report['error'] = 'TLS certificate verification failed. Check hostname, CA and local clock.'
    except (ValueError, OrbitContractError) as error:
        report['error'] = str(error)
    except Exception as error:
        report['error'] = type(error).__name__ + ': check this stage, connectivity and local publication files'
    if opts.report:
        atomic_json(opts.report, report)
    print(json.dumps(report, indent=2, ensure_ascii=True))
    return code


if __name__ == '__main__':
    sys.exit(main())
