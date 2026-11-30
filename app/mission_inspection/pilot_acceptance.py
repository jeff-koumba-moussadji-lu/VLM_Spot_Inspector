"""Read-only pilot extraction assessment against separately reviewed references.

No reference is loaded by a reader or sent to a model. Qualification applies to
the declared pilot cohort and API-retrieved artifacts, not autonomous decisions
or general accuracy on future missions. No labels means accuracy is unmeasured.
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import sqlite3
import zipfile
from collections import Counter
from pathlib import Path

from .evaluate import finite, metric, timestamp, time_summary

COHORT_SCHEMA = 'project-gauge-ai/pilot-cohort/1'
REFERENCE_SCHEMA = 'project-gauge-ai/pilot-references/1'
KINDS = ('analog', 'digital', 'text')
ROLES = ('measurement', 'setpoint', 'header', 'unknown')
FRAME = 'exif_transposed_original_pixels'
DECLARATIONS = ('held_out_mission_preselected', 'reference_annotation_blind_to_predictions',
                'no_tuning_on_held_out', 'labels_never_used_as_inference_inputs',
                'representative_missions', 'same_deployed_configuration')


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def hex_string(value, size):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{%d}' % size, value) is not None


def text(value):
    return isinstance(value, str) and bool(value.strip())


def canonical_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def read_json(path):
    with Path(path).open('rb') as stream:
        raw = stream.read(16 * 1024 ** 2 + 1)
    if len(raw) > 16 * 1024 ** 2:
        raise ValueError('Assessment input exceeds 16 MiB')
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError('Assessment inputs must be JSON objects')
    return value


def write_new(path, value):
    data = json.dumps(value, indent=2, allow_nan=False) + '\n'
    fd = os.open(str(Path(path).expanduser()), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as stream:
        stream.write(data)


def snapshot(spool):
    """Read one existing SQLite snapshot without Store's schema/writer setup."""
    path = Path(spool).resolve() / 'queue.sqlite3'
    if not path.is_file():
        raise ValueError('Existing queue.sqlite3 not found; no queue was created')
    db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.execute('BEGIN')
        rows = db.execute('SELECT id,source_key,image_path,image_sha256,metadata,mode,state,created,updated,attempts,result '
                          'FROM jobs ORDER BY created,id LIMIT 100001').fetchall()
        if len(rows) > 100000:
            raise ValueError('More than 100000 local jobs; export a bounded pilot database before assessment')
        jobs = {}
        for raw in rows:
            job = dict(raw)
            job['metadata'] = json.loads(job['metadata'])
            job['result'] = json.loads(job['result']) if job['result'] else None
            jobs[job['id']] = job
        receipts = {}
        for raw in db.execute("SELECT key,value FROM kv WHERE key LIKE 'orbit_delivery:%' OR key LIKE 'daq_publish:%' OR key='unattended_status'"):
            receipts[raw['key']] = json.loads(raw['value'])
        return jobs, receipts
    finally:
        db.close()


def in_scope(job, scope):
    meta = job.get('metadata') or {}
    data = meta.get('data_id') or {}
    action = data.get('action_id') or {}
    capture = meta.get('robot_capture_id', data.get('id'))
    try:
        capture = int(capture)
    except (TypeError, ValueError):
        return False
    return (job.get('mode') == 'live' and meta.get('provenance') == 'live_daq_store'
            and job.get('source_key', '').startswith('spot:' + scope['robot_serial'] + ':')
            and (meta.get('group_name') or action.get('group_name')) == scope['group_name']
            and not str(data.get('channel', meta.get('channel', ''))).startswith('project-gauge-ai/')
            and scope['capture_id_start'] <= capture <= scope['capture_id_end'])


def observed_scopes(jobs):
    grouped = {}
    for job in jobs.values():
        meta = job.get('metadata') or {}
        data = meta.get('data_id') or {}
        action = data.get('action_id') or {}
        source = job.get('source_key', '').split(':')
        group = meta.get('group_name') or action.get('group_name')
        if len(source) < 3 or source[0] != 'spot' or not source[1] or not text(group):
            continue
        try:
            capture = int(meta.get('robot_capture_id', data.get('id')))
        except (TypeError, ValueError):
            continue
        scope = {'robot_serial': source[1], 'group_name': group,
                 'capture_id_start': capture, 'capture_id_end': capture}
        if capture < 1 or not in_scope(job, scope):
            continue
        row = grouped.setdefault((source[1], group), {'robot_serial': source[1], 'group_name': group,
                     'observed_capture_id_min': capture, 'observed_capture_id_max': capture,
                     'observed_images': 0, 'states': Counter(), 'latest_collected_at': job['created']})
        row['observed_capture_id_min'] = min(row['observed_capture_id_min'], capture)
        row['observed_capture_id_max'] = max(row['observed_capture_id_max'], capture)
        row['observed_images'] += 1
        row['states'][job['state']] += 1
        row['latest_collected_at'] = max(row['latest_collected_at'], job['created'])
    return sorted(grouped.values(), key=lambda row: row['latest_collected_at'], reverse=True)


def validate_scope(scope):
    if not isinstance(scope, dict) or not text(scope.get('robot_serial')) or not text(scope.get('group_name')):
        raise ValueError('Cohort scope requires exact robot_serial and group_name')
    start, end = scope.get('capture_id_start'), scope.get('capture_id_end')
    if type(start) is not int or type(end) is not int or not 0 < start <= end:
        raise ValueError('Cohort scope requires positive inclusive capture_id_start/end bounds')
    if not text(scope.get('orbit_run_uuid')):
        raise ValueError('Cohort scope requires the selected Orbit run UUID')


def validate_cohort(cohort):
    if cohort.get('schema') != COHORT_SCHEMA or not text(cohort.get('pilot_id')):
        raise ValueError('Unsupported or unidentified pilot cohort')
    validate_scope(cohort.get('scope'))
    entries = cohort.get('jobs')
    if not isinstance(entries, list) or not entries or len(entries) > 1000:
        raise ValueError('A frozen pilot cohort needs 1..1000 jobs')
    ids = set()
    for item in entries:
        if not isinstance(item, dict) or not hex_string(item.get('job_id'), 32) or \
                not hex_string(item.get('source_sha256'), 64) or type(item.get('attempt')) is not int or item['attempt'] < 1:
            raise ValueError('Each cohort job requires job_id, source_sha256 and the predetermined positive attempt')
        if item['job_id'] in ids:
            raise ValueError('Duplicate cohort job; each capture counts once')
        if item.get('execution_identity_sha256') is not None and not hex_string(item['execution_identity_sha256'], 64):
            raise ValueError('Invalid frozen execution identity hash')
        ids.add(item['job_id'])
    return ids


def freeze_cohort(jobs, scope, pilot_id, declared_by, mission_complete=False, session_id=None,
                  collection_complete=False, controller_observation=None):
    validate_scope(scope)
    rows = [job for job in jobs.values() if in_scope(job, scope)]
    observed = None
    if controller_observation:
        controller = controller_observation.get('controller') or {}
        observed_session = controller.get('session_id')
        if not text(observed_session) or not hex_string(controller.get('configuration_fingerprint'), 64):
            raise ValueError('Stored unattended controller observation is incomplete')
        if session_id and session_id != observed_session:
            raise ValueError('Requested session does not match the observed unattended controller')
        session_id = observed_session
        observed = {key: controller.get(key) for key in ('session_id', 'release', 'configuration_fingerprint')}
        observed.update(model_run_id=controller_observation.get('model_run_id'),
                        observed_at=controller_observation.get('at'),
                        basis='Controller observed at cohort freeze; not historical proof that every job belonged to this session')
    value = {'schema': COHORT_SCHEMA, 'pilot_id': pilot_id, 'session_id': session_id,
             'scope': scope, 'frozen_at': utcnow(), 'declared_by': declared_by,
             'mission_complete_declared': mission_complete,
             'collection_complete_declared': collection_complete,
             'jobs': [{'job_id': job['id'], 'source_sha256': job['image_sha256'],
                       'attempt': max(1, job['attempts'] + (1 if job['state'] == 'queued' else 0)),
                       **({'execution_identity_sha256': canonical_hash(execution_identity(job))}
                          if isinstance(job.get('result'), dict) else {})} for job in rows]}
    if observed:
        value['deployment_observed_at_freeze'] = observed
    validate_cohort(value)
    return value


def execution_identity(job):
    """Pin recorded model/reader evidence, without reconstructing absent history."""
    answer = job.get('result') or {}
    provenance = answer.get('provenance') or {}
    result = {key: answer.get(key) for key in ('adapter_sha256', 'bridge_sha256', 'reader_identity',
                                               'pinned_model_run_id', 'model_generation_verified')}
    result['provenance'] = {key: provenance.get(key) for key in ('configuration_hashes', 'legacy_code_sha256',
                          'strategy', 'reader', 'labels_used', 'pinned_model_run_id')}
    return result


def reference_template(cohort, jobs=None):
    validate_cohort(cohort)
    return {'schema': REFERENCE_SCHEMA, 'pilot_id': cohort['pilot_id'],
            'required_kinds': list(KINDS), 'marks_iou_threshold': 0.5,
            'declaration': dict({key: False for key in DECLARATIONS}, declared_by=None,
                                prespecified_at=None, capture_clocks_synchronized=False),
            'instructions': 'References may be annotated after collection, blind to model predictions; the held-out mission must have been preselected. '
                            'Annotate originals independently, including every expected field. Do not copy model readings. '
                            'Use original EXIF-transposed pixel boxes. Empty fields are unannotated, not zero expected readings.',
            'images': [{'job_id': item['job_id'], 'source_sha256': item['source_sha256'],
                        'original_image_path': (jobs or {}).get(item['job_id'], {}).get('image_path'),
                        'split': 'held_out', 'complete': False, 'approved': False,
                        'approved_by': None, 'fields': []} for item in cohort['jobs']],
            'field_schema': {'reference_id': 'human identifier', 'kind': 'analog|digital|text',
                             'role': 'measurement|setpoint|header|unknown', 'readable': 'boolean',
                             'value': 'number or null', 'text': 'exact text or null',
                             'unit': 'exact visible unit or null for no unit',
                             'tolerance': 'nonnegative absolute numeric tolerance',
                             'box': '[x0,y0,x1,y1] in original EXIF-transposed pixels'},
            'orbit_ui_reviews': []}


def box(value):
    return (isinstance(value, list) and len(value) == 4 and all(finite(x) and x >= 0 for x in value)
            and value[2] > value[0] and value[3] > value[1])


def validate_references(refs, cohort):
    if refs.get('schema') != REFERENCE_SCHEMA or refs.get('pilot_id') != cohort['pilot_id']:
        raise ValueError('References do not identify this pilot cohort')
    required = refs.get('required_kinds', list(KINDS))
    if not isinstance(required, list) or not required or len(set(required)) != len(required) or any(k not in KINDS for k in required):
        raise ValueError('required_kinds must explicitly list supported instrument kinds')
    threshold = refs.get('marks_iou_threshold', .5)
    if not finite(threshold) or not .5 <= threshold <= 1:
        raise ValueError('Marks overlap threshold must be between 0.5 and 1.0')
    images = refs.get('images')
    if not isinstance(images, list):
        raise ValueError('References require images[]')
    cohort_hashes = {row['job_id']: row['source_sha256'] for row in cohort['jobs']}
    cohort_ids, indexed = set(cohort_hashes), {}
    for image in images:
        if not isinstance(image, dict) or image.get('job_id') not in cohort_ids or image['job_id'] in indexed:
            raise ValueError('Reference images must identify unique jobs in the full cohort')
        if not hex_string(image.get('source_sha256'), 64) or image.get('split') not in ('held_out', 'development'):
            raise ValueError('Reference image requires source checksum and held_out/development split')
        if image['source_sha256'] != cohort_hashes[image['job_id']]:
            raise ValueError('Reference image checksum does not match its frozen original')
        fields = image.get('fields')
        if not isinstance(fields, list) or len(fields) > 100:
            raise ValueError('Reference image fields must be a list of at most 100 entries')
        seen = set()
        for field in fields:
            if not isinstance(field, dict) or not text(field.get('reference_id')) or field['reference_id'] in seen:
                raise ValueError('Reference field IDs must be nonempty and unique within each image')
            seen.add(field['reference_id'])
            if field.get('kind') not in KINDS or field.get('role') not in ROLES or type(field.get('readable')) is not bool or not box(field.get('box')):
                raise ValueError('Each reference field requires supported kind/role, readable boolean, and original-pixel box')
            if 'unit' not in field or (field['unit'] is not None and not text(field['unit'])):
                raise ValueError('References require an exact unit or explicit null for no unit')
            if field['readable']:
                if field['kind'] == 'text':
                    if not text(field.get('text')) or field.get('value') is not None:
                        raise ValueError('Readable text references require text and null numeric value')
                elif not finite(field.get('value')) or not finite(field.get('tolerance')) or field['tolerance'] < 0:
                    raise ValueError('Readable numeric references require value and nonnegative absolute tolerance')
            elif field.get('value') is not None or field.get('text') is not None:
                raise ValueError('Unreadable references cannot contain guessed values or text')
        indexed[image['job_id']] = image
    # A duplicate original cannot become held-out by changing its job ID.
    splits = {}
    for image in images:
        previous = splits.setdefault(image['source_sha256'], image['split'])
        if previous != image['split']:
            raise ValueError('The same original image cannot appear in development and held_out splits')
    return indexed, required, threshold


def iou(a, b):
    intersection = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))
    return intersection / ((a[2]-a[0])*(a[3]-a[1]) + (b[2]-b[0])*(b[3]-b[1]) - intersection)


def field_box(field):
    points = []
    for mark in field.get('reading_marks', []) if isinstance(field.get('reading_marks'), list) else []:
        if not isinstance(mark, dict) or mark.get('coordinate_frame') != FRAME or mark.get('field_id') not in (None, field.get('field_id')):
            continue
        polygon = mark.get('points')
        if isinstance(polygon, list) and len(polygon) >= 3 and all(isinstance(p, list) and len(p) == 2 and all(finite(v) and v >= 0 for v in p) for p in polygon):
            points.extend(polygon)
    if not points:
        return None
    value = [min(p[0] for p in points), min(p[1] for p in points), max(p[0] for p in points), max(p[1] for p in points)]
    return value if box(value) else None


def match_fields(references, predictions, dimensions=None):
    """One-to-one spatial matches only; expected values never affect matching."""
    boxes = [field_box(field) for field in predictions]
    if dimensions is not None:
        boxes = [region if region is not None and region[2] <= dimensions[0] and region[3] <= dimensions[1] else None
                 for region in boxes]
    pairs = sorted(((iou(ref['box'], region), r, p) for r, ref in enumerate(references)
                    for p, region in enumerate(boxes) if region is not None), reverse=True)
    matched, used = {}, set()
    for score, r, p in pairs:
        if score <= 0 or r in matched or p in used:
            continue
        # Equal-best overlapping boxes cannot be resolved by looking at values.
        if sum(abs(other-score) < 1e-12 for other, rr, _ in pairs if rr == r) > 1:
            continue
        matched[r] = (p, score)
        used.add(p)
    return matched


def file_hash(spool, relative, limit=24 * 1024 ** 2):
    if not isinstance(relative, str):
        return None
    root = Path(spool).resolve()
    path = (root / relative).resolve()
    if root not in path.parents or not path.is_file() or path.stat().st_size > limit:
        return None
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def delivery_evidence(spool, job, receipts, run_uuid):
    """Require persisted real verifier evidence and recheck its exact local bytes."""
    orbit = receipts.get('orbit_delivery:' + job['id']) or {}
    daq = receipts.get('daq_publish:' + job['id']) or {}
    artifacts = daq.get('artifacts') or {}
    meta, marks = artifacts.get('metadata') or {}, artifacts.get('marked_image') or {}
    folder = 'publications/%s/a%s/' % (job['id'], job['attempts'])
    checks = orbit.get('checks') or {}
    verified = (orbit.get('status') == 'verified' and orbit.get('orbit_api_delivery_verified') is True
                and orbit.get('job_id') == job['id'] and orbit.get('attempt') == job['attempts']
                and orbit.get('source_image_sha256') == job['image_sha256'] and orbit.get('run_uuid') == run_uuid
                and all(checks.get(key) is True for key in ('local_receipts_and_bytes', 'original_bytes', 'metadata_content', 'source_association', 'marked_bytes'))
                and daq.get('state') == 'stored_on_robot'
                and meta.get('state') == 'confirmed' and marks.get('state') == 'confirmed'
                and meta.get('data_name') == job['id'] + '-a' + str(job['attempts'])
                and meta.get('payload_sha256') == orbit.get('document_sha256'))
    reason = 'missing_or_stale_verified_artifacts'
    if verified:
        try:
            document_path = Path(spool).resolve() / (folder + 'document.json')
            digest = file_hash(spool, folder + 'document.json')
            document = read_json(document_path) if digest else {}
            from .daq_publish import PUBLICATION_CONTRACT, _struct_safe
            from .orbit_verify import same_document, same_identifier
            current_answer = _struct_safe(job.get('result')) if document.get('publication_contract') == PUBLICATION_CONTRACT else job.get('result')
            verified = (digest == meta.get('payload_sha256')
                        and document.get('job_id') == job['id']
                        and document.get('source_image_sha256') == job['image_sha256']
                        and same_identifier(document.get('source_data_id'), job['metadata'].get('data_id'), True)
                        and same_document(document.get('reader_output'), current_answer)
                        and hex_string(document.get('derived_image_sha256'), 64)
                        and document['derived_image_sha256'] == marks.get('payload_sha256')
                        and file_hash(spool, folder + 'marked.jpg') == document['derived_image_sha256'])
            if document.get('publication_contract') == PUBLICATION_CONTRACT:
                attachment = artifacts.get('result_json') or {}
                verified = bool(verified and document.get('attempt') == job['attempts'] and
                    attachment.get('state') == 'confirmed' and attachment.get('payload_sha256') == digest and
                    attachment.get('channel') == document.get('result_file_channel') == 'project-gauge-ai/result-json' and
                    attachment.get('data_name') == document.get('result_file_data_name') == meta.get('data_name') and
                    checks.get('result_json_bytes') is True and orbit.get('result_json_sha256') == digest)
        except (OSError, ValueError, TypeError, RuntimeError):
            verified = False
        reason = 'verified_api_artifacts' if verified else 'local_publication_changed_or_missing'
    return {'verified': bool(verified), 'reason': reason,
            'verified_at': orbit.get('verified_at') if verified else None,
            'document_sha256': orbit.get('document_sha256') if verified else None,
            'marked_image_sha256': marks.get('payload_sha256') if verified else None,
            'evidence_source': orbit.get('evidence_source', 'local_verifier_record'),
            'native_ui_rendering': 'not_established_by_api_retrieval'}


def portable_orbit_evidence(spool, jobs, receipts, scope, bundle_path, report_path):
    """Bind an operator-supplied verifier report to current immutable artifacts.

    This is an offline integrity check, not a signature or a fresh Orbit query.
    The caller retains that distinction in the final acceptance report.
    """
    from .orbit_proof import EvidenceStore, REPORT_SCHEMA, open_bundle
    from .orbit_probe import origin
    from .orbit_verify import local_evidence, same_identifier
    report = read_json(report_path)
    if (report.get('schema') != REPORT_SCHEMA or report.get('producer') != 'mission_inspection.orbit_proof' or
            report.get('error') or report.get('token_authenticated') is not True or
            report.get('stage') not in ('exact_artifacts_verified', 'delivery_unverified') or
            report.get('run_uuid') != scope['orbit_run_uuid'] or
            any(type(report.get(key)) is not int or report[key] != 0
                for key in ('robot_writes', 'orbit_writes', 'live_queue_mutations'))):
        raise ValueError('Portable report is not a completed read-only Orbit proof for this run')
    checked_origin = origin(report.get('origin', ''))
    rows = report.get('jobs')
    if not isinstance(rows, list) or not rows or any(not isinstance(row, dict) for row in rows):
        raise ValueError('Portable Orbit report has no exact job proof rows')
    ids = [row.get('job_id') for row in rows]
    if any(not hex_string(ident, 32) for ident in ids) or len(set(ids)) != len(ids):
        raise ValueError('Portable Orbit report has duplicate or invalid job identities')
    expected_overall = all(row.get('orbit_api_delivery_verified') is True for row in rows)
    if report.get('orbit_api_delivery_verified') is not expected_overall:
        raise ValueError('Portable report summary disagrees with its per-job proof')
    if report['stage'] != ('exact_artifacts_verified' if expected_overall else 'delivery_unverified'):
        raise ValueError('Portable report stage disagrees with its proof rows')
    local = EvidenceStore(Path(spool).resolve(), list(jobs.values()),
                          {key.split(':', 1)[1]: value for key, value in receipts.items() if key.startswith('daq_publish:')})
    augmented = dict(receipts)
    with open_bundle(bundle_path) as (bundled, digest):
        if report.get('bundle_sha256') != digest or set(ids) != {job['id'] for job in bundled.jobs()}:
            raise ValueError('Portable report is not for this exact bundle and job set')
        for row in rows:
            job, exported = jobs.get(row['job_id']), bundled.job(row['job_id'])
            if (job is None or job['state'] != 'done' or job['mode'] != 'live' or
                    job['attempts'] != exported['attempts'] or job['image_sha256'] != exported['image_sha256'] or
                    job['source_key'] != exported['source_key'] or
                    not same_identifier(job['metadata'].get('data_id'), exported['metadata'].get('data_id'), True)):
                raise ValueError('Portable proof job no longer matches its current local attempt')
            current_receipt, document = local_evidence(local, job)
            bundle_receipt, _ = local_evidence(bundled, exported)
            if (current_receipt.get('robot_serial') != scope['robot_serial'] or
                    any(current_receipt['artifacts'].get(name, {}).get('payload_sha256') !=
                        bundle_receipt['artifacts'].get(name, {}).get('payload_sha256')
                        for name in ('metadata', 'marked_image', 'result_json'))):
                raise ValueError('Portable proof artifact hashes or robot differ from current publication')
            expected_document = current_receipt['artifacts']['metadata']['payload_sha256']
            expected_json = (current_receipt['artifacts'].get('result_json') or {}).get('payload_sha256')
            if (type(row.get('attempt')) is not int or row['attempt'] != job['attempts'] or
                    row.get('source_image_sha256') != job['image_sha256'] or
                    row.get('run_uuid') != scope['orbit_run_uuid'] or row.get('origin') != checked_origin or
                    row.get('document_sha256') != expected_document or
                    row.get('marked_image_sha256') != document.get('derived_image_sha256') or
                    row.get('result_json_sha256') != expected_json):
                raise ValueError('Portable proof row is not bound to the current artifact bytes')
            verified = row.get('orbit_api_delivery_verified') is True
            if verified:
                checks = row.get('checks') or {}
                required = ['local_receipts_and_bytes', 'original_bytes', 'metadata_content', 'source_association']
                if document.get('derived_image_sha256'):
                    required.append('marked_bytes')
                if expected_json:
                    required.append('result_json_bytes')
                if (row.get('status') != 'verified' or not all(checks.get(key) is True for key in required) or
                        timestamp(row.get('verified_at')) is None or not text(row.get('event_uuid')) or
                        not text(row.get('original_capture_uuid')) or
                        (document.get('derived_image_sha256') and not text(row.get('marked_capture_uuid'))) or
                        (expected_json and not text(row.get('result_json_capture_uuid')))):
                    raise ValueError('Portable report asserts success without complete artifact proof')
            elif row.get('status') == 'verified':
                raise ValueError('Portable proof row has contradictory verification status')
            augmented['orbit_delivery:' + row['job_id']] = dict(row, evidence_source='operator_supplied_portable_verifier_report')
    evidence = {'bundle_sha256': digest, 'report_canonical_json_sha256': canonical_hash(report),
                'origin': checked_origin, 'run_uuid': scope['orbit_run_uuid'], 'jobs': len(rows),
                'binding_checked_against_current_local_bytes': True, 'live_queue_mutations': 0,
                'trust_basis': 'Operator-supplied verifier output; artifact-bound, not cryptographically signed. No fresh Orbit query during assessment.'}
    return augmented, evidence


def score_field(ref, prediction, overlap, returned, threshold):
    prediction = prediction or {}
    candidate = prediction.get('candidate_value')
    if candidate is None:
        candidate = prediction.get('value')
    candidate_text = prediction.get('candidate_text')
    if candidate_text is None:
        candidate_text = prediction.get('text') or prediction.get('raw_text')
    available = returned and prediction.get('status') in ('ok', 'needs_review', 'conflict', 'unreadable')
    typed = available and prediction.get('kind') == ref['kind'] and prediction.get('role') == ref['role']
    unit = prediction.get('unit') == ref['unit']
    value = ((isinstance(candidate_text, str) and candidate_text == ref.get('text')) if ref['kind'] == 'text'
             else finite(candidate) and abs(candidate - ref.get('value', 0)) <= ref.get('tolerance', 0)) if ref['readable'] else False
    candidate_correct = bool(ref['readable'] and typed and unit and value)
    marks_correct = bool(available and overlap is not None and overlap >= threshold)
    accepted_value = (prediction.get('text') == ref.get('text') if ref['kind'] == 'text'
                      else finite(prediction.get('value')) and ref['readable']
                      and abs(prediction['value'] - ref.get('value', 0)) <= ref.get('tolerance', 0))
    accepted = prediction.get('status') == 'ok' and accepted_value
    return {'reference_id': ref['reference_id'], 'kind': ref['kind'], 'readable': ref['readable'],
            'prediction_present': bool(prediction), 'status': prediction.get('status'),
            'typed_value_unit_correct': candidate_correct, 'marks_correct': marks_correct,
            'marks_bbox_iou': overlap, 'extraction_correct': candidate_correct and marks_correct,
            'strict_accepted_correct': candidate_correct and marks_correct and accepted,
            'correct_unreadable_abstention': bool(not ref['readable'] and available and prediction.get('status') == 'unreadable'
                                                and not finite(candidate) and not text(candidate_text)),
            'false_reading_on_unreadable': bool(not ref['readable'] and available and (finite(candidate) or text(candidate_text)))}


def summarize_fields(rows):
    return {'fields': len(rows), 'readable': sum(row['readable'] for row in rows),
            'typed_value_unit_accuracy': metric(sum(row['typed_value_unit_correct'] for row in rows), len(rows)),
            'marks_accuracy': metric(sum(row['marks_correct'] for row in rows), len(rows)),
            'joint_extraction_accuracy': metric(sum(row['extraction_correct'] for row in rows), len(rows)),
            'strict_accepted_accuracy': metric(sum(row['strict_accepted_correct'] for row in rows), len(rows)),
            'missing_predictions': sum(not row['prediction_present'] for row in rows),
            'correct_unreadable_abstentions': sum(row['correct_unreadable_abstention'] for row in rows),
            'false_readings_on_unreadable': sum(row['false_reading_on_unreadable'] for row in rows)}


def assess(spool, cohort, refs=None, orbit_proof_bundle=None, orbit_proof_report=None):
    cohort_ids = validate_cohort(cohort)
    jobs, receipts = snapshot(spool)
    scope = cohort['scope']
    if bool(orbit_proof_bundle) != bool(orbit_proof_report):
        raise ValueError('Provide --orbit-proof-bundle and --orbit-proof-report together')
    portable = None
    if orbit_proof_bundle:
        receipts, portable = portable_orbit_evidence(spool, jobs, receipts, scope, orbit_proof_bundle, orbit_proof_report)
    local_universe = {job['id'] for job in jobs.values() if in_scope(job, scope)}
    references, required, threshold = ({}, list(KINDS), .5) if refs is None else validate_references(refs, cohort)
    declaration = refs.get('declaration') or {} if refs else {}
    report = {'schema': 'project-gauge-ai/pilot-acceptance/1', 'at': utcnow(), 'pilot_id': cohort['pilot_id'],
              'read_only': True, 'accuracy_status': 'not_measured', 'review_required': True,
              'cohort_canonical_json_sha256': canonical_hash(cohort),
              'references_canonical_json_sha256': canonical_hash(refs) if refs is not None else None,
              'reference_protocol': {key: declaration.get(key) for key in DECLARATIONS + ('declared_by', 'prespecified_at')},
              'portable_orbit_evidence': portable,
              'deployment_observed_at_freeze': cohort.get('deployment_observed_at_freeze'),
              'scope': scope, 'required_kinds': required, 'marks_iou_threshold': threshold,
              'cohort': {'images': len(cohort_ids), 'local_scope_images': len(local_universe),
                         'omitted_local_jobs': sorted(local_universe-cohort_ids),
                         'outside_scope_or_missing_jobs': sorted(cohort_ids-local_universe)},
              'images': [], 'fields': [], 'notes': [
                  'Accuracy includes missing, failed, unreadable and review-required fields in the declared reference denominator.',
                  'Unannotated images prevent qualification; their unknown field count is not guessed.',
                  'Matching uses original-image mark regions only, never expected values or model field ordering.',
                  'Marks are assessed by bounding-box overlap, not by exact analog needle or dial geometry.',
                  'The local capture scope cannot prove that every intended mission inspection took a photo.',
                  'Orbit timing is capture to verified API retrieval, an upper bound on delivery, not an exact upload timestamp.',
                  'A reviewed held-out declaration is an attestation, not proof of experimental independence.',
                  'Confidence intervals are descriptive field-count intervals; correlated fields/images are not independent mission samples.',
                  'Qualification is extraction-pilot quality with human review; it does not approve autonomous control.']}
    all_fields, held_fields, approved, measured_times, queue_times, orbit_times = [], [], [], [], [], []
    held_extras = {kind: 0 for kind in KINDS}
    held_extra_count = 0
    label_safe = []
    for entry in cohort['jobs']:
        job = jobs.get(entry['job_id'])
        ref_image = references.get(entry['job_id'])
        identity = bool(job and job['attempts'] == entry['attempt'] and job['image_sha256'] == entry['source_sha256'])
        original_intact = identity and file_hash(spool, job['image_path']) == entry['source_sha256']
        execution_matches = (entry.get('execution_identity_sha256') is None or
                             bool(job and canonical_hash(execution_identity(job)) == entry['execution_identity_sha256']))
        answer = (job.get('result') or {}) if identity else {}
        row = answer.get('result') or {}
        returned = bool(original_intact and job['state'] == 'done' and answer.get('ok') is True
                        and row.get('source_sha256') == entry['source_sha256'])
        duration = answer.get('worker_wall_seconds')
        duration = float(duration) if returned and finite(duration) and duration >= 0 else None
        if duration is not None:
            measured_times.append(duration)
        queue = answer.get('queue_wait_seconds')
        queue = float(queue) if returned and finite(queue) and queue >= 0 else None
        if queue is not None:
            queue_times.append(queue)
        delivery = delivery_evidence(spool, job, receipts, scope['orbit_run_uuid']) if identity and returned else {'verified': False, 'reason': 'missing_or_failed_attempt', 'verified_at': None}
        capture_elapsed = None
        if job and declaration.get('capture_clocks_synchronized') is True and job['metadata'].get('timestamp_clock') in ('local_utc', 'orbit_api_utc'):
            captured, verified = timestamp(job['metadata'].get('timestamp')), timestamp(delivery.get('verified_at'))
            if captured is not None and verified is not None and verified >= captured:
                capture_elapsed = verified - captured
                orbit_times.append(capture_elapsed)
        valid_reference = bool(ref_image and ref_image['source_sha256'] == entry['source_sha256'] and ref_image.get('complete') is True
                               and ref_image.get('approved') is True and text(ref_image.get('approved_by')) and ref_image['fields'])
        approved.append(valid_reference)
        labels_unused = (answer.get('provenance') or {}).get('labels_used') is False
        label_safe.append(labels_unused)
        predictions = row.get('readings')
        predictions = [p for p in predictions if isinstance(p, dict)] if isinstance(predictions, list) else []
        if not returned:
            predictions = []
        fields = ref_image['fields'] if ref_image else []
        dimensions = row.get('source_dimensions')
        dimensions_known = (isinstance(dimensions, list) and len(dimensions) == 2
                            and all(type(x) is int and x > 0 for x in dimensions))
        if returned and dimensions_known and any(ref['box'][2] > dimensions[0] or ref['box'][3] > dimensions[1] for ref in fields):
            raise ValueError('Reference region lies outside recorded original image dimensions')
        matches = match_fields(fields, predictions, dimensions) if dimensions_known else {}
        if ref_image and ref_image['split'] == 'held_out':
            used = {p for p, _ in matches.values()}
            held_extra_count += len(predictions) - len(used)
            for index, prediction in enumerate(predictions):
                if index not in used and prediction.get('kind') in held_extras:
                    held_extras[prediction['kind']] += 1
        image_fields = []
        for index, ref in enumerate(fields):
            matched = matches.get(index)
            field = score_field(ref, predictions[matched[0]] if matched else None,
                                matched[1] if matched else None, returned, threshold)
            field.update(job_id=entry['job_id'], split=ref_image['split'])
            image_fields.append(field)
            all_fields.append(field)
            if ref_image['split'] == 'held_out':
                held_fields.append(field)
        image = {'job_id': entry['job_id'], 'attempt': entry['attempt'], 'source_sha256': entry['source_sha256'],
                 'state': job.get('state') if job else 'missing', 'identity_current': identity,
                 'execution_identity_matches_frozen_record': execution_matches,
                 'execution_identity': execution_identity(job) if job else None,
                 'original_bytes_intact': bool(original_intact), 'returned': returned,
                 'reference_complete_and_approved': valid_reference, 'expected_fields': len(fields) if ref_image else None,
                 'predicted_fields': len(predictions), 'unmatched_predictions': len(predictions)-len(matches),
                 'model_reported_complete': row.get('readings_complete') is True,
                 'source_dimensions_recorded': dimensions_known,
                 'labels_explicitly_unused': labels_unused, 'inference_seconds': duration,
                 'capture_at': job['metadata'].get('timestamp') if job else None,
                 'capture_clock': job['metadata'].get('timestamp_clock', 'unknown') if job else 'unknown',
                 'result_completed_at': answer.get('completed_at'),
                 'inference_under_300_seconds': duration is not None and duration < 300,
                 'queue_wait_seconds': queue, 'capture_to_orbit_verified_seconds': capture_elapsed,
                 'orbit': delivery, 'all_expected_fields_correct': bool(fields) and all(f['extraction_correct'] for f in image_fields)}
        report['images'].append(image)
    report['fields'] = all_fields
    report['all_referenced_fields'] = summarize_fields(all_fields)
    report['held_out'] = summarize_fields(held_fields)
    report['by_kind_held_out'] = {kind: summarize_fields([row for row in held_fields if row['kind'] == kind]) for kind in KINDS}
    report['held_out']['spurious_predictions'] = held_extra_count
    report['held_out']['joint_extraction_quality'] = metric(sum(row['extraction_correct'] for row in held_fields), len(held_fields)+held_extra_count)
    for kind in KINDS:
        group = report['by_kind_held_out'][kind]
        group['spurious_predictions'] = held_extras[kind]
        group['joint_extraction_quality'] = metric(group['joint_extraction_accuracy']['correct'], group['fields']+held_extras[kind])
    report['accuracy_status'] = 'measured' if all_fields else 'not_measured'
    report['timing'] = {'inference': time_summary(measured_times), 'queue_wait': time_summary(queue_times),
                        'capture_to_verified_orbit_api': time_summary(orbit_times),
                        'image_denominator': len(cohort_ids), 'missing_or_failed_inference_times': len(cohort_ids)-len(measured_times),
                        'under_300_seconds': sum(image['inference_under_300_seconds'] for image in report['images']),
                        'capture_to_orbit_unknown': len(cohort_ids)-len(orbit_times)}
    fraction = report['held_out']['joint_extraction_quality']['fraction']
    prespecified = timestamp(declaration.get('prespecified_at'))
    starts = [jobs[ident]['created'] for ident in cohort_ids if ident in jobs]
    frozen = timestamp(cohort.get('frozen_at'))
    gates = {'full_local_capture_scope_included': local_universe == cohort_ids,
             'mission_completion_declared': cohort.get('mission_complete_declared') is True and text(cohort.get('declared_by')),
             'collection_completion_declared': cohort.get('collection_complete_declared') is True and text(cohort.get('declared_by')),
             'cohort_finalized_before_evaluation': frozen is not None and frozen <= timestamp(report['at']),
             'all_cohort_references_complete_and_approved': bool(approved) and all(approved),
             'held_out_fields_present': bool(held_fields),
             'held_out_joint_accuracy_strictly_above_85_percent': fraction is not None and fraction > .85,
             'each_required_kind_strictly_above_85_percent': all(report['by_kind_held_out'][kind]['joint_extraction_quality']['fraction'] is not None
                                                               and report['by_kind_held_out'][kind]['joint_extraction_quality']['fraction'] > .85 for kind in required),
             'all_images_measured_inference_under_300_seconds': all(image['inference_under_300_seconds'] for image in report['images']),
             'all_images_have_exact_orbit_api_artifacts': all(image['orbit']['verified'] for image in report['images']),
             'all_originals_and_attempts_match': all(image['original_bytes_intact'] for image in report['images']),
             'all_frozen_execution_identities_match': all(image['execution_identity_matches_frozen_record'] for image in report['images']),
             'labels_explicitly_unused_by_all_workers': bool(label_safe) and all(label_safe),
             'declared_prespecification_precedes_cohort_collection': bool(starts) and prespecified is not None and prespecified <= min(starts),
             'held_out_declaration_complete': all(declaration.get(key) is True for key in DECLARATIONS) and text(declaration.get('declared_by'))}
    report['qualification'] = {'status': 'qualified_extraction_pilot' if all(gates.values()) else 'not_qualified',
                               'gates': gates, 'failed_gates': [key for key, value in gates.items() if not value],
                               'autonomous_decisions_qualified': False, 'human_review_required': True}
    reviews = refs.get('orbit_ui_reviews', []) if refs else []
    verified_ui = set()
    for review in reviews if isinstance(reviews, list) else []:
        if not isinstance(review, dict):
            continue
        for entry in cohort['jobs']:
            if (review.get('job_id') == entry['job_id'] and review.get('attempt') == entry['attempt']
                    and review.get('source_sha256') == entry['source_sha256'] and review.get('run_uuid') == scope['orbit_run_uuid']
                    and text(review.get('reviewed_by')) and timestamp(review.get('reviewed_at')) is not None
                    and all(review.get(key) is True for key in ('original_visible', 'reading_metadata_visible', 'marked_image_visible'))):
                verified_ui.add(entry['job_id'])
    report['native_orbit_ui'] = {'status': 'operator_attested' if verified_ui == cohort_ids else 'not_verified',
                                  'reviewed_images': len(verified_ui), 'denominator': len(cohort_ids),
                                  'basis': 'Separate explicit human visual checks; API bytes do not prove UI rendering'}
    return report


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                epilog='''Examples (run from the installed app directory):
  bash PILOT_ACCEPTANCE.sh --list-scopes
  bash PILOT_ACCEPTANCE.sh --freeze-cohort pilot-cohort.json --pilot-id mission-001 \\
    --robot-serial ROBOT --group-name GROUP --capture-start FIRST --capture-end LAST \\
    --run-uuid RUN_UUID --declared-by OPERATOR --mission-complete --collection-complete
  bash PILOT_ACCEPTANCE.sh --cohort pilot-cohort.json --write-template pilot-references.json
  # Independently annotate every original listed in the template; review the declarations.
  bash PILOT_ACCEPTANCE.sh --cohort pilot-cohort.json --references pilot-references.json \\
    --output pilot-acceptance.json
  # If Orbit was verified on another host, copy both exact proof files back:
  bash PILOT_ACCEPTANCE.sh --cohort pilot-cohort.json --references pilot-references.json \\
    --orbit-proof-bundle mission-proof.zip --orbit-proof-report orbit-proof-report.json \\
    --output pilot-acceptance.json

Reference boxes are [left,top,right,bottom] in EXIF-oriented original-image pixels.
Use kind analog/digital/text, exact visible unit (or null), numeric value+tolerance
or exact text. Missing/unreadable fields stay in the denominator. Never use model
values to write reference labels. Approval and preselection are human attestations.
Exit 2 means not qualified or missing evidence; it is not permission to retry inference.''')
    p.add_argument('--spool', default=os.environ.get('MISSION_SPOOL', str(Path.home() / 'autowalk-ai-data')))
    p.add_argument('--cohort', help='Frozen exact mission cohort JSON')
    p.add_argument('--references', help='Independent reviewed references; never supplied to inference')
    p.add_argument('--output', help='Create a new private acceptance report; existing files are preserved')
    p.add_argument('--orbit-proof-bundle', help='Exact portable evidence bundle verified on an Orbit-reachable host')
    p.add_argument('--orbit-proof-report', help='Matching portable verifier JSON; requires --orbit-proof-bundle')
    p.add_argument('--write-template', help='Create a blank reference template from --cohort, without copying predictions')
    p.add_argument('--freeze-cohort', help='Create cohort from all original local captures inside exact inclusive DAQ ID bounds')
    p.add_argument('--list-scopes', action='store_true', help='Preview observed local groups and ID ranges; does not establish final mission boundaries')
    p.add_argument('--pilot-id')
    p.add_argument('--session-id')
    p.add_argument('--robot-serial')
    p.add_argument('--group-name')
    p.add_argument('--capture-start', type=int)
    p.add_argument('--capture-end', type=int)
    p.add_argument('--run-uuid')
    p.add_argument('--declared-by')
    p.add_argument('--mission-complete', action='store_true')
    p.add_argument('--collection-complete', action='store_true')
    args = p.parse_args(argv)
    try:
        spool = Path(args.spool).expanduser().resolve()
        if args.list_scopes:
            jobs, saved = snapshot(spool)
            print(json.dumps({'read_only': True, 'qualified': False, 'observed_local_groups': observed_scopes(jobs),
                              'observed_controller_session_id': (saved.get('unattended_status', {}).get('controller') or {}).get('session_id'),
                              'note': 'Observed local images only. Confirm final mission boundaries and collection completeness before freezing a cohort.'}, indent=2))
            return 0
        if args.freeze_cohort:
            jobs, saved = snapshot(spool)
            scope = {'robot_serial': args.robot_serial, 'group_name': args.group_name,
                     'capture_id_start': args.capture_start, 'capture_id_end': args.capture_end,
                     'orbit_run_uuid': args.run_uuid}
            cohort = freeze_cohort(jobs, scope, args.pilot_id, args.declared_by, args.mission_complete, args.session_id,
                                    args.collection_complete, saved.get('unattended_status'))
            write_new(args.freeze_cohort, cohort)
            print(json.dumps({'cohort': args.freeze_cohort, 'images': len(cohort['jobs']), 'qualified': False}))
            return 0
        if not args.cohort:
            raise ValueError('--cohort is required for assessment or a blank template')
        cohort = read_json(args.cohort)
        if args.write_template:
            jobs, _ = snapshot(spool)
            write_new(args.write_template, reference_template(cohort, jobs))
            print(json.dumps({'blank_reference_template': args.write_template, 'accuracy': 'not_measured'}))
            return 0
        report = assess(spool, cohort, read_json(args.references) if args.references else None,
                        args.orbit_proof_bundle, args.orbit_proof_report)
        if args.output:
            write_new(args.output, report)
        print(json.dumps(report, indent=2, allow_nan=False))
        return 0 if report['qualification']['status'] == 'qualified_extraction_pilot' else 2
    except (OSError, ValueError, sqlite3.Error, zipfile.BadZipFile, RuntimeError, KeyError) as error:
        print(json.dumps({'status': 'not_qualified', 'error': str(error)}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
