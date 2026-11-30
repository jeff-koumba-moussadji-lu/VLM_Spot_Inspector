"""Bounded Spot DAQ content proof and exact-match uncertain-write reconciliation.

All robot operations in this module are reads. A missing or ambiguous record
never authorizes repeating a Store RPC. Local receipts may be repaired only by
one exact original action/channel/data-name match with verified content.
"""
import copy
import json
import math
import time

from .util import encode, lock, sha, utcnow

MAX_IDENTIFIERS = 256
MAX_PAGES = 32
MAX_SECONDS = 90
MAX_JSON = 1024 ** 2
MAX_IMAGE = 24 * 1024 ** 2


class ProofError(RuntimeError):
    def __init__(self, state, message):
        super().__init__(message)
        self.state = state


def _queue(store):
    with store.connection() as db:
        db.execute('CREATE TABLE IF NOT EXISTS daq_readback_queue '
                   '(job_id TEXT PRIMARY KEY,attempt INTEGER NOT NULL,state TEXT NOT NULL,'
                   'next_check REAL NOT NULL,last_checked REAL,error TEXT,priority INTEGER NOT NULL DEFAULT 0)')
        if 'priority' not in {row['name'] for row in db.execute('PRAGMA table_info(daq_readback_queue)')}:
            db.execute('ALTER TABLE daq_readback_queue ADD COLUMN priority INTEGER NOT NULL DEFAULT 0')
        db.execute('CREATE INDEX IF NOT EXISTS due_daq_readback ON daq_readback_queue(state,next_check)')


def schedule_readback(store, job):
    _queue(store)
    with store.connection() as db:
        db.execute('INSERT OR IGNORE INTO daq_readback_queue VALUES (?,?,\'pending\',?,NULL,NULL,0)',
                   (job['id'], job['attempts'], time.time()))
        db.execute("UPDATE daq_readback_queue SET attempt=?,state='pending',next_check=?,last_checked=NULL,error=NULL,priority=0 "
                   'WHERE job_id=? AND attempt!=?', (job['attempts'], time.time(), job['id'], job['attempts']))


def backfill_readbacks(store):
    """One startup migration of existing receipts, with no all-history polling."""
    _queue(store)
    with store.connection() as db:
        db.execute("INSERT OR IGNORE INTO daq_readback_queue "
                   "SELECT j.id,j.attempts,'pending',j.updated,NULL,NULL,1 FROM jobs j "
                   "JOIN kv k ON k.key='daq_publish:'||j.id WHERE j.mode='live' AND j.state='done'")


def readback_jobs(store, limit=1):
    _queue(store)
    with store.connection() as db:
        rows = db.execute("SELECT q.job_id FROM daq_readback_queue q JOIN jobs j ON j.id=q.job_id "
                          "WHERE q.state='pending' AND q.next_check<=? AND j.state='done' "
                          'ORDER BY q.priority,q.next_check,q.job_id LIMIT ?', (time.time(), int(limit))).fetchall()
    return [store.job(row['job_id']) for row in rows]


def defer_readback(store, job, error=None, verified=False, delay=60):
    schedule_readback(store, job)
    with store.connection() as db:
        db.execute('UPDATE daq_readback_queue SET state=?,next_check=?,last_checked=?,error=? WHERE job_id=?',
                   ('verified' if verified else 'pending', time.time() + delay, time.time(), error, job['id']))


def _canonical(value):
    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise ValueError('Nonfinite publication number')
        return int(value) if value == int(value) else value
    if isinstance(value, list):
        return [_canonical(x) for x in value]
    if isinstance(value, dict) and all(isinstance(k, str) for k in value):
        return {k: _canonical(v) for k, v in value.items()}
    raise ValueError('Unsupported publication JSON value')


def _query(factory, ident, begin=0, identifiers=False):
    # All four are intentional: the original transport verifier hid images and
    # AssociatedMetadata by requesting only data/large-data.
    query = factory(captures_from_id=begin, only_include_identifiers=identifiers,
                    include_images=True, include_metadata=True, include_data=True,
                    include_large=True, order_descending=False)
    query.action_ids.add().CopyFrom(ident.action_id)
    query.channels.append(ident.channel)
    return query


class Reader:
    def __init__(self, client, page=None, heartbeat=None, clock=time.monotonic):
        from bosdyn.api.data_acquisition_store_pb2 import QueryParameters
        from .collector import scalar_max
        if page is None:
            from .daq_history import BoundedDAQ
            self.transport = BoundedDAQ(client)
            page = self.transport.page
        self.page, self.factory = page, QueryParameters
        self.clock, self.deadline = clock, clock() + MAX_SECONDS
        self.heartbeat = heartbeat or (lambda: None)
        self.maximum = scalar_max(client.query_max_capture_id(timeout=15))
        self.heartbeat()
        self.calls = 0

    def get(self, query):
        self.calls += 1
        if self.calls > MAX_PAGES or self.clock() >= self.deadline:
            raise ProofError('unavailable', 'DAQ readback query/time budget exhausted')
        response = self.page(query)
        self.heartbeat()
        if len(response.results) > MAX_IDENTIFIERS * 4:
            raise ProofError('unavailable', 'DAQ readback response has too many records')
        return response

    def inventory(self, ident):
        found, after, inclusive, seen = [], 0, None, set()
        while True:
            begin = after + int(inclusive is True and after > 0)
            rows = self.get(_query(self.factory, ident, begin, True)).results
            if not rows:
                return found
            previous, advanced = None, False
            for row in rows:
                actual = row.data_id
                capture_id = int(actual.id)
                if (capture_id <= 0 or actual.action_id != ident.action_id or actual.channel != ident.channel or
                        capture_id < begin or (previous is not None and capture_id <= previous)):
                    raise ProofError('ambiguous', 'DAQ identifier response changed scope, order or repeated an ID')
                previous = capture_id
                if after and inclusive is None:
                    inclusive = capture_id == after
                if capture_id == after:
                    continue
                if capture_id < after:
                    raise ProofError('ambiguous', 'DAQ readback pagination moved backwards')
                if capture_id > self.maximum:
                    return found
                if capture_id in seen:
                    raise ProofError('ambiguous', 'DAQ readback repeated an identity')
                seen.add(capture_id)
                if len(seen) > MAX_IDENTIFIERS:
                    raise ProofError('unavailable', 'DAQ action/channel exceeds readback inventory limit')
                after, advanced = capture_id, True
                if actual.data_name == ident.data_name:
                    clone = type(actual)()
                    clone.CopyFrom(actual)
                    found.append(clone)
                if after == self.maximum:
                    return found
            if not advanced and inclusive is not True:
                raise ProofError('unavailable', 'DAQ readback pagination made no progress')
            # Inclusive pages with only the anchor continue at anchor+1. This
            # remains correct even when the server caps identifier pages at one.

    def body(self, actual):
        target = int(actual.id)
        for begin in (target - 1, target):
            rows = self.get(_query(self.factory, actual, begin, False)).results
            selected = [row for row in rows if int(row.data_id.id) == target]
            if any(row.data_id != actual for row in selected):
                raise ProofError('mismatch', 'DAQ full identity changed between inventory and body read')
            if selected:
                return selected
        raise ProofError('missing', 'Stored artifact body is not available for the verified identity')


def _file_bytes(rows):
    kind = rows[0].WhichOneof('result')
    if any(row.WhichOneof('result') != kind for row in rows):
        raise ProofError('ambiguous', 'Mixed file payload types')
    if kind == 'data' and len(rows) == 1:
        if rows[0].data.file_extension.lstrip('.').lower() != 'json':
            raise ProofError('mismatch', 'JSON attachment extension differs')
        raw = bytes(rows[0].data.data)
        if len(raw) > MAX_JSON:
            raise ProofError('mismatch', 'JSON attachment exceeds its bound')
        return raw
    if kind == 'large_data':
        chunks = sorted((row.large_data for row in rows), key=lambda item: item.offset)
        expected, offset, parts = chunks[0].chunk.total_size, 0, []
        if expected > MAX_JSON:
            raise ProofError('mismatch', 'Large JSON attachment exceeds its bound')
        for chunk in chunks:
            if (chunk.offset != offset or chunk.chunk.total_size != expected or
                    chunk.file_extension.lstrip('.').lower() != 'json'):
                raise ProofError('ambiguous', 'Invalid JSON chunk offsets, total or extension')
            parts.append(bytes(chunk.chunk.data))
            offset += len(parts[-1])
        if offset != expected:
            raise ProofError('missing', 'JSON attachment is truncated')
        return b''.join(parts)
    raise ProofError('ambiguous', 'Unexpected JSON body type or duplicate payload')


def _content(rows, name, expected, document):
    from google.protobuf.json_format import MessageToDict
    if name == 'result_json':
        return sha(_file_bytes(rows))
    if len(rows) != 1:
        raise ProofError('ambiguous', 'Duplicate artifact bodies')
    row = rows[0]
    if name == 'marked_image':
        if row.WhichOneof('result') != 'image':
            raise ProofError('mismatch', 'Marked image has the wrong DAQ payload type')
        image = row.image
        if (image.acquisition_time != expected.acquisition_time or
                image.image.format != expected.image.format or image.image.pixel_format != expected.image.pixel_format or
                image.image.rows != expected.image.rows or image.image.cols != expected.image.cols or
                len(image.image.data) > MAX_IMAGE):
            raise ProofError('mismatch', 'Marked image capture properties differ')
        return sha(bytes(image.image.data))
    if name == 'metadata':
        if row.WhichOneof('result') != 'metadata' or row.metadata.reference_id != expected.reference_id:
            raise ProofError('mismatch', 'Associated metadata references another capture or has the wrong type')
        observed = MessageToDict(row.metadata.metadata.data)
        # 1.1.1-1.2.3 also wrote a flat 'key_results' copy here (Orbit ignored it); still accepted.
        if (set(observed) - {'key_results'} != {'project_gauge_ai'} or
                encode(_canonical(observed['project_gauge_ai'])) != encode(_canonical(document))):
            raise ProofError('mismatch', 'Associated metadata contents differ from the frozen result document')
        return sha(encode(document).encode('utf-8'))
    if name == 'key_results':
        if row.WhichOneof('result') != 'metadata' or row.metadata.reference_id != expected.reference_id:
            raise ProofError('mismatch', 'Key results refer to another capture or have the wrong type')
        observed = MessageToDict(row.metadata.metadata.data)
        wanted = MessageToDict(expected.metadata.data)
        if encode(_canonical(observed)) != encode(_canonical(wanted)):
            raise ProofError('mismatch', 'Key results differ from the outgoing record')
        return sha(encode(wanted).encode('utf-8'))
    raise ProofError('mismatch', 'Unknown publication artifact')


def verify_publication(store, client, job, robot_serial, reconcile=True, page=None, heartbeat=None):
    """Read exact contents; repair receipts only for unique verified matches.

    ``page`` is a bounded query injection point for tests. Normal execution uses
    authenticated SDK chunks with enforced byte/record budgets. The caller must
    supply the serial obtained from this authenticated robot's GetRobotId.
    """
    from .daq_publish import PUBLICATION_CONTRACT, _input, _build_payloads, receipts
    original_id, answer = _input(store, job, robot_serial)
    with lock(store.root / ('publish-' + job['id'] + '.lock')):
        payloads = _build_payloads(store, job, original_id, answer)
        prior = receipts(store, job['id'])
        if prior.get('robot_serial') not in (None, robot_serial):
            raise ValueError('Publication receipt belongs to another robot')
        if prior.get('state') == 'stored_on_robot' and 'key_results' not in prior.get('artifacts', {}):
            # Published before 1.2.4 wrote Orbit Key Results: nothing of that kind to prove.
            payloads = [p for p in payloads if p[0] != 'key_results']
        folder = store.root / 'publications' / job['id'] / ('a' + str(job['attempts']))
        raw_document = (folder / 'document.json').read_bytes()
        document = json.loads(raw_document)
        report = {'schema': 'project-gauge-ai/daq-readback/1', 'job_id': job['id'], 'attempt': job['attempts'],
                  'robot_serial': robot_serial, 'source_image_sha256': job['image_sha256'],
                  'checked_at': utcnow(), 'robot_identifiers_verified': False, 'robot_content_verified': False,
                  'requested_artifacts_complete': False, 'native_orbit_verified': False,
                  'publication_contract': document.get('publication_contract', 'legacy_two_artifact'),
                  'artifacts': {}, 'robot_writes': 0,
                  'scope': 'derived_artifact_contents_and_original_reference',
                  'original_image_re_read': False}
        reader = Reader(client, page, heartbeat)
        report['snapshot_max_capture_id'] = str(reader.maximum)
        repaired = []
        for name, method, payload, ident, digest in payloads:
            item = {'state': 'unavailable', 'robot_capture_id': None, 'identifier_verified': False,
                    'content_verified': False, 'payload_sha256': digest}
            report['artifacts'][name] = item
            previous = prior.get('artifacts', {}).get(name)
            if previous and (previous.get('payload_sha256') != digest or
                             previous.get('channel') != ident.channel or previous.get('data_name') != ident.data_name or
                             previous.get('original_data_id') != original_id):
                item.update(state='mismatch', reason='Stored receipt does not match the frozen artifact/source')
                continue
            try:
                candidates = reader.inventory(ident)
                if not candidates:
                    raise ProofError('missing', 'No exact artifact identifier is currently returned; no write was repeated')
                if len(candidates) != 1:
                    raise ProofError('ambiguous', 'Multiple capture IDs have the same full action/channel/data name')
                actual = candidates[0]
                saved_id = str(actual.id)
                if previous and previous.get('robot_capture_id') is not None and str(previous['robot_capture_id']) != saved_id:
                    raise ProofError('mismatch', 'Returned capture ID differs from the durable store receipt')
                item.update(robot_capture_id=saved_id, identifier_verified=True)
                observed_hash = _content(reader.body(actual), name, payload, document)
                # The frozen JSON file's exact whitespace is preserved for a file
                # hash; Struct metadata uses exact semantic canonical comparison.
                if name == 'metadata':
                    observed_hash = sha(raw_document)  # content equality established above
                elif name == 'key_results':
                    observed_hash = digest  # semantic equality with the outgoing record established above
                if observed_hash != digest:
                    raise ProofError('mismatch', 'Artifact bytes differ from the immutable outgoing snapshot')
                item.update(state='verified', content_verified=True)
                if reconcile and (not previous or previous.get('state') != 'confirmed'):
                    receipt = copy.deepcopy(previous or {})
                    receipt.update(state='confirmed', method=method, payload_sha256=digest,
                                   channel=ident.channel, data_name=ident.data_name,
                                   original_data_id=copy.deepcopy(original_id), robot_capture_id=saved_id,
                                   reconciled_at=utcnow(), confirmation_basis='unique_exact_daq_content_readback')
                    prior.setdefault('artifacts', {})[name] = receipt
                    repaired.append(name)
            except ProofError as error:
                item.update(state=error.state, reason=str(error))
        report['robot_identifiers_verified'] = all(item['identifier_verified'] for item in report['artifacts'].values())
        report['robot_content_verified'] = all(item['content_verified'] for item in report['artifacts'].values())
        report['requested_artifacts_complete'] = (report['robot_content_verified'] and
            report['publication_contract'] == PUBLICATION_CONTRACT and
            {'marked_image', 'metadata', 'result_json'} <= set(report['artifacts']))
        report['reconciled_artifacts'] = repaired
        if reconcile:
            prior.update(robot_serial=robot_serial, attempt=job['attempts'],
                         publication_contract=report['publication_contract'], native_orbit_verified=False,
                         robot_content_verified=report['robot_content_verified'],
                         robot_identifiers_verified=report['robot_identifiers_verified'])
            expected = [name for name, _, _, _, _ in payloads]
            confirmed = all(prior.get('artifacts', {}).get(name, {}).get('state') == 'confirmed' for name in expected)
            if confirmed:
                prior['state'] = 'stored_on_robot'
                prior['marked_image_available'] = 'marked_image' in expected
                prior['requested_artifacts_complete'] = {'marked_image', 'metadata', 'result_json'} <= set(expected)
            store.set('daq_publish:' + job['id'], prior)
            unresolved = any(item.get('state') in ('pending', 'uncertain') for item in prior.get('artifacts', {}).values())
            if repaired and not unresolved:
                # Only evidence-backed reconciliation can return an uncertain
                # transaction to pending so never-attempted artifacts can finish.
                with store.connection() as db:
                    db.execute("UPDATE publication_queue SET state=?,updated=?,error=NULL WHERE job_id=? AND state='uncertain'",
                               ('stored_on_robot' if confirmed else 'pending', time.time(), job['id']))
                store.set('publisher_local_error:' + job['id'], None)
        store.set('daq_readback:' + job['id'], report)
        defer_readback(store, job, verified=report['robot_content_verified'],
                       error=None if report['robot_content_verified'] else 'Exact content proof incomplete; no uncertain write repeated')
        return report
