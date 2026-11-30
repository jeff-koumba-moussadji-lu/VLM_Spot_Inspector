"""Export minimal delivery evidence and verify it from an Orbit-reachable host.

Exports read the existing queue in SQLite read-only mode. Bundles contain only
selected capture identities, publication receipts and immutable artifact bytes;
no configuration, credentials, model logs or queue database is included. Verify
uses GET only and writes a separate report, never the live queue or Orbit.
"""
import argparse
import contextlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import tempfile
import zipfile

from .orbit import API, OrbitContractError
from .orbit_probe import check_schema, make_client, settings, transport
from .orbit_verify import local_evidence, verify_delivery
from .util import clean_error, encode, sha, utcnow

SCHEMA = 'project-gauge-ai/orbit-proof-bundle/1'
REPORT_SCHEMA = 'project-gauge-ai/orbit-proof-report/1'
JOB_ID = re.compile(r'[0-9a-f]{32}')
MAX_JOBS = 100
MAX_BYTES = 512 * 1024 ** 2
MAX_ENTRY = 24 * 1024 ** 2


class EvidenceStore:
    """Minimal in-memory ledger; verifier writes never touch the source queue."""
    def __init__(self, root, jobs, receipts):
        self.root = Path(root)
        self._jobs = {row['id']: row for row in jobs}
        self._receipts = receipts
        self.verifications = {}

    def job(self, ident):
        return self._jobs.get(ident)

    def jobs(self, limit=100000):
        return list(self._jobs.values())[:limit]

    def get(self, key, default=None):
        if key.startswith('daq_publish:'):
            return self._receipts.get(key.split(':', 1)[1], default)
        return default

    def set(self, key, value):
        if not key.startswith('orbit_delivery:'):
            raise ValueError('Unexpected verifier state mutation')
        self.verifications[key] = value


def selected_snapshot(spool, job_ids=None, group=None, robot_serial=None):
    spool = Path(spool).expanduser().resolve()
    dbpath = spool / 'queue.sqlite3'
    if not dbpath.is_file():
        raise ValueError('Existing inspection queue is missing')
    if bool(job_ids) == bool(group):
        raise ValueError('Choose exact --job-id values or one --group with --robot-serial')
    if group and not robot_serial:
        raise ValueError('A group selection requires the robot serial')
    if job_ids and (len(set(job_ids)) > MAX_JOBS or any(not JOB_ID.fullmatch(x) for x in job_ids)):
        raise ValueError('Select at most 100 exact hexadecimal job IDs')
    # mode=ro avoids schema creation, WAL-mode changes and queue migrations.
    db = sqlite3.connect(dbpath.as_uri() + '?mode=ro', uri=True, timeout=15)
    db.row_factory = sqlite3.Row
    jobs, receipts = [], {}
    try:
        db.execute('BEGIN')
        if job_ids:
            placeholders = ','.join('?' for _ in set(job_ids))
            rows = db.execute('SELECT * FROM jobs WHERE id IN (' + placeholders + ')', tuple(sorted(set(job_ids)))).fetchall()
            if len(rows) != len(set(job_ids)):
                raise ValueError('One or more requested jobs are absent')
        else:
            # Metadata is encoded as JSON text by the queue. Avoid depending on
            # an optional SQLite JSON extension on the Core I/O host.
            rows = db.execute("SELECT * FROM jobs WHERE mode='live' ORDER BY created")
        for raw in rows:
            meta = json.loads(raw['metadata'])
            if group and (meta.get('data_id', {}).get('action_id', {}).get('group_name') != group or
                          not raw['source_key'].startswith('spot:' + robot_serial + ':')):
                continue
            if len(jobs) >= MAX_JOBS:
                raise ValueError('Selection exceeds 100 jobs; export smaller exact groups')
            if raw['mode'] != 'live' or raw['state'] != 'done' or meta.get('provenance') != 'live_daq_store':
                raise ValueError('Every selected job must have a completed live DAQ result: ' + raw['id'])
            if not JOB_ID.fullmatch(raw['id']) or type(raw['attempts']) is not int or raw['attempts'] < 1:
                raise ValueError('Invalid job identity or attempt')
            saved = db.execute('SELECT value FROM kv WHERE key=?', ('daq_publish:' + raw['id'],)).fetchone()
            if saved is None:
                raise ValueError('Selected job has no publication receipt: ' + raw['id'])
            receipt = json.loads(saved['value'])
            # Explicit allowlists exclude logs, free-form errors and future
            # credential/config fields even if the live schema grows.
            safe_receipt = {key: receipt[key] for key in ('job_id', 'state', 'robot_serial') if key in receipt}
            safe_receipt['artifacts'] = {
                name: {key: item[key] for key in ('state', 'capture_id', 'payload_sha256', 'channel',
                    'data_name', 'method', 'file_extension', 'original_data_id') if key in item}
                for name, item in receipt.get('artifacts', {}).items()
                if name in ('marked_image', 'metadata', 'result_json')}
            safe_meta = {key: meta[key] for key in ('provenance', 'data_id', 'timestamp', 'timestamp_clock',
                'robot_serial', 'action_name', 'group_name', 'channel') if key in meta}
            job = {key: raw[key] for key in ('id', 'source_key', 'mode', 'state', 'image_path',
                                             'image_sha256', 'attempts', 'created', 'updated')}
            job['metadata'] = safe_meta
            jobs.append(job)
            receipts[job['id']] = safe_receipt
    finally:
        db.close()
    if not jobs:
        raise ValueError('No completed live captures in the requested selection')
    return EvidenceStore(spool, jobs, receipts)


def _read_limited(path, limit):
    if path.is_symlink() or path.resolve() != path or not path.is_file():
        raise ValueError('Artifact must be an ordinary file: ' + path.name)
    with path.open('rb') as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('Artifact exceeds the proof-bundle byte limit')
    return raw


def _write_new(path, data):
    path = Path(path).expanduser().absolute()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open('xb') as stream:
        os.chmod(path, 0o600)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def export_bundle(spool, output, job_ids=None, group=None, robot_serial=None):
    store = selected_snapshot(spool, job_ids, group, robot_serial)
    output = Path(output).expanduser().absolute()
    if output.exists() or output.is_symlink():
        raise ValueError('Proof bundle already exists; choose a new filename')
    payloads, jobs = {}, []
    for job in store.jobs():
        receipt, document = local_evidence(store, job)
        original = _read_limited(store.root / job['image_path'], MAX_ENTRY)
        if sha(original) != job['image_sha256']:
            raise ValueError('Original image changed during export')
        image_path = 'images/' + job['id'] + '.image'
        payloads[image_path] = original
        jobs.append(dict(job, image_path=image_path))
        base = 'publications/' + job['id'] + '/a' + str(job['attempts']) + '/'
        payloads[base + 'document.json'] = _read_limited(store.root / (base + 'document.json'), 1024 ** 2)
        if sha(payloads[base + 'document.json']) != receipt['artifacts']['metadata']['payload_sha256']:
            raise ValueError('Publication document changed during export')
        if document.get('derived_image_sha256'):
            payloads[base + 'marked.jpg'] = _read_limited(store.root / (base + 'marked.jpg'), MAX_ENTRY)
            if sha(payloads[base + 'marked.jpg']) != document['derived_image_sha256']:
                raise ValueError('Marked image changed during export')
        if sum(len(x) for x in payloads.values()) > MAX_BYTES:
            raise ValueError('Proof bundle exceeds 512 MiB; select fewer jobs')
    ledger = {'schema': SCHEMA, 'created_at': utcnow(), 'jobs': jobs, 'receipts': store._receipts,
              'source': 'selected immutable capture and publication evidence',
              'includes_credentials': False, 'includes_queue_database': False,
              'orbit_delivery_verified': False, 'native_ui_rendering': 'unverified'}
    payloads['ledger.json'] = encode(ledger).encode()
    if len(payloads['ledger.json']) > 12 * 1024 ** 2:
        raise ValueError('Proof ledger exceeds its size limit')
    manifest = {'schema': SCHEMA, 'files': {name: {'bytes': len(data), 'sha256': sha(data)}
                                          for name, data in sorted(payloads.items())}}
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    created = False
    try:
        with output.open('xb') as stream:
            created = True
            os.chmod(output, 0o600)
            with zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as archive:
                for name, data in sorted(payloads.items()):
                    archive.writestr(name, data)
                archive.writestr('manifest.json', encode(manifest).encode())
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        if created and output.is_file():
            output.unlink()
        raise
    return {'bundle': str(output), 'jobs': [job['id'] for job in jobs], 'bytes': output.stat().st_size,
            'sha256': sha(output.read_bytes()), 'orbit_delivery_verified': False,
            'note': 'Copy this bundle to an authorized Orbit-reachable host; no upload occurred.'}


@contextlib.contextmanager
def open_bundle(path):
    """Validate a bounded archive before extracting data into a private directory."""
    path = Path(path).expanduser().resolve()
    if not path.is_file() or path.stat().st_size > MAX_BYTES + 16 * 1024 ** 2:
        raise ValueError('Proof bundle is missing or exceeds its size limit')
    with zipfile.ZipFile(path) as archive:
        infos = archive.infolist()
        names = [item.filename for item in infos]
        if len(names) != len(set(names)) or len(names) > 3 * MAX_JOBS + 2:
            raise ValueError('Duplicate or excessive proof-bundle entries')
        if 'manifest.json' not in names or 'ledger.json' not in names:
            raise ValueError('Proof bundle manifest/ledger is missing')
        if sum(item.file_size for item in infos) > MAX_BYTES + 16 * 1024 ** 2:
            raise ValueError('Expanded proof bundle exceeds its size limit')
        for item in infos:
            name = PurePosixPath(item.filename)
            mode = item.external_attr >> 16
            if (name.is_absolute() or '..' in name.parts or str(name) != item.filename or
                    '\\' in item.filename or item.is_dir() or (mode & 0o170000) == 0o120000 or
                    item.file_size > MAX_ENTRY):
                raise ValueError('Unsafe or oversized proof-bundle entry')
        manifest = json.loads(archive.read('manifest.json'))
        if (manifest.get('schema') != SCHEMA or not isinstance(manifest.get('files'), dict) or
                set(manifest['files']) != set(names) - {'manifest.json'}):
            raise ValueError('Proof-bundle inventory mismatch')
        with tempfile.TemporaryDirectory(prefix='gauge-orbit-proof-') as folder:
            root = Path(folder)
            for name, expected in manifest['files'].items():
                raw = archive.read(name)
                if expected != {'bytes': len(raw), 'sha256': sha(raw)}:
                    raise ValueError('Proof-bundle checksum mismatch: ' + name)
                destination = root / name
                destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                destination.write_bytes(raw)
                os.chmod(destination, 0o600)
            ledger = json.loads((root / 'ledger.json').read_text())
            jobs, receipts = ledger.get('jobs'), ledger.get('receipts')
            if (ledger.get('schema') != SCHEMA or not isinstance(jobs, list) or
                    not 1 <= len(jobs) <= MAX_JOBS or not isinstance(receipts, dict)):
                raise ValueError('Invalid proof-bundle ledger')
            job_ids = [job.get('id') for job in jobs if isinstance(job, dict)]
            if (len(job_ids) != len(jobs) or len(set(job_ids)) != len(job_ids) or
                    any(not isinstance(x, str) or not JOB_ID.fullmatch(x) for x in job_ids) or
                    set(receipts) != set(job_ids)):
                raise ValueError('Invalid or duplicate proof-bundle job identities')
            store = EvidenceStore(root, jobs, receipts)
            allowed = {'ledger.json'}
            for job in jobs:
                if (job.get('mode') != 'live' or job.get('state') != 'done' or
                        job.get('metadata', {}).get('provenance') != 'live_daq_store' or
                        type(job.get('attempts')) is not int or job['attempts'] < 1 or
                        job.get('image_path') != 'images/' + job['id'] + '.image'):
                    raise ValueError('Proof-bundle job is not an exact completed live capture')
                _, document = local_evidence(store, job)
                base = 'publications/' + job['id'] + '/a' + str(job['attempts']) + '/'
                allowed.update((job['image_path'], base + 'document.json'))
                if document.get('derived_image_sha256'):
                    allowed.add(base + 'marked.jpg')
            if set(manifest['files']) != allowed:
                raise ValueError('Proof bundle contains unrelated files')
            yield store, sha(path.read_bytes())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    export = sub.add_parser('export', help='Export exact completed local captures without changing the queue')
    export.add_argument('--spool', default=os.environ.get('MISSION_SPOOL', str(Path.home() / 'autowalk-ai-data')))
    export.add_argument('--output', required=True)
    selection = export.add_mutually_exclusive_group(required=True)
    selection.add_argument('--job-id', action='append')
    selection.add_argument('--group')
    export.add_argument('--robot-serial')
    verify = sub.add_parser('verify', help='Read exact artifacts from Orbit on this reachable host')
    verify.add_argument('--bundle', required=True)
    verify.add_argument('--run-uuid', required=True)
    verify.add_argument('--url')
    verify.add_argument('--orbit-config')
    verify.add_argument('--ca-file')
    verify.add_argument('--token-file')
    verify.add_argument('--spec-file')
    verify.add_argument('--report', required=True, help='New output JSON; never replaces a prior proof')
    opts = parser.parse_args(argv)
    os.umask(0o077)
    report = {'schema': REPORT_SCHEMA, 'producer': 'mission_inspection.orbit_proof',
              'at': utcnow(), 'robot_writes': 0, 'orbit_writes': 0,
              'live_queue_mutations': 0, 'orbit_api_delivery_verified': False,
              'native_ui_rendering': 'unverified', 'stage': 'configuration'}
    try:
        if opts.command == 'export':
            print(json.dumps(export_bundle(opts.spool, opts.output, opts.job_id, opts.group, opts.robot_serial), indent=2))
            return 0
        if Path(opts.report).expanduser().exists():
            raise ValueError('Report already exists; choose a new filename')
        with open_bundle(opts.bundle) as (store, bundle_digest):
            report['bundle_sha256'] = bundle_digest
            cfg = settings(opts)
            transport(cfg, report)
            client = make_client(cfg)
            report['stage'] = 'authenticate'
            raw = client.get_bytes(API + 'api_token/authenticate')
            if raw.lstrip().startswith(b'<'):
                raise OrbitContractError('Authentication returned markup')
            report['token_authenticated'] = True
            check_schema(client, report, opts.spec_file or client.config.get('spec_file'))
            verify_delivery(client, store, opts.run_uuid, [job['id'] for job in store.jobs()], report)
        _write_new(opts.report, (json.dumps(report, indent=2, allow_nan=False) + '\n').encode())
        print(json.dumps(report, indent=2, allow_nan=False))
        return 0 if report['orbit_api_delivery_verified'] else 2
    except (Exception, KeyboardInterrupt) as error:
        report['error'] = clean_error(error)
        if opts.command == 'verify' and not Path(opts.report).expanduser().exists():
            _write_new(opts.report, (json.dumps(report, indent=2, allow_nan=False) + '\n').encode())
        print(json.dumps(report, indent=2, allow_nan=False))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
