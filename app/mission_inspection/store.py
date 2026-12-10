"""Disk-backed queue. Originals precede DB commits; workers do not own capture collection."""
import contextlib
import json
import shutil
import sqlite3
import time
from pathlib import Path
from .util import atomic_bytes, encode, image_extension, sha, utcnow


class CapacityError(RuntimeError):
    pass


class Store:
    def __init__(self, root, disk_reserve=1024**3, max_pending=10000):
        self.root = Path(root).resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        (self.root / 'images').mkdir(exist_ok=True)
        self.db = self.root / 'queue.sqlite3'
        self.disk_reserve = int(disk_reserve)
        self.max_pending = int(max_pending)
        with self.connection() as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS jobs (
              id TEXT PRIMARY KEY, source_key TEXT UNIQUE NOT NULL,
              image_path TEXT NOT NULL, image_sha256 TEXT NOT NULL,
              metadata TEXT NOT NULL, mode TEXT NOT NULL,
              state TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
              attempts INTEGER NOT NULL DEFAULT 0, result TEXT, error TEXT);
            CREATE INDEX IF NOT EXISTS pending_jobs ON jobs(state, created);
            CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS records (
              source_key TEXT PRIMARY KEY, kind TEXT NOT NULL,
              metadata TEXT NOT NULL, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS events (
              id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL,
              kind TEXT NOT NULL, detail TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS publication_queue (
              job_id TEXT PRIMARY KEY, state TEXT NOT NULL, pending_at REAL NOT NULL,
              updated REAL NOT NULL, error TEXT);
            CREATE INDEX IF NOT EXISTS pending_publications ON publication_queue(state,pending_at);
            ''')
            # Upgrade old spools without dropping an older result outside a
            # newest-N window. Existing receipts are reconciled by the publisher
            # before any write, and completed queue entries are never reset.
            old_results = db.execute("SELECT j.id,j.metadata,j.updated FROM jobs j "
                                     "LEFT JOIN publication_queue p ON p.job_id=j.id "
                                     "WHERE j.state='done' AND j.mode='live' AND p.job_id IS NULL")
            for row in old_results:
                state = 'pending' if json.loads(row['metadata']).get('provenance') == 'live_daq_store' else 'ineligible'
                db.execute('INSERT OR IGNORE INTO publication_queue VALUES (?,?,?,?,NULL)',
                           (row['id'], state, row['updated'], row['updated']))

    @contextlib.contextmanager
    def connection(self):
        db = sqlite3.connect(str(self.db), timeout=15)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA synchronous=FULL')
        db.execute('PRAGMA busy_timeout=15000')
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def get(self, key, default=None):
        with self.connection() as db:
            row = db.execute('SELECT value FROM kv WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key, value):
        with self.connection() as db:
            db.execute('INSERT OR REPLACE INTO kv VALUES (?,?)', (key, encode(value)))

    def event(self, kind, detail):
        with self.connection() as db:
            db.execute('INSERT INTO events(at,kind,detail) VALUES (?,?,?)',
                       (utcnow(), kind, encode(detail)))

    def enqueue(self, source_key, data, metadata, mode='replay'):
        if mode not in ('replay', 'live', 'fixture', 'ncb'):
            raise ValueError('Unknown provenance mode')
        if not source_key or not isinstance(metadata, dict) or not data:
            raise ValueError('Nonempty key, image bytes and metadata object are required')
        if len(data) > 24 * 1024**2:
            raise CapacityError('Image exceeds 24 MiB; cursor is NOT advanced')
        ident = sha(source_key.encode())[:32]
        digest = sha(data)
        extension = image_extension(data)
        target = self.root / 'images' / (ident + extension)
        now = time.time()
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT * FROM jobs WHERE source_key=?', (source_key,)).fetchone()
            if old:
                if old['image_sha256'] != digest:
                    raise RuntimeError('Capture identity reused for different bytes; check source epoch')
                previous_id = json.loads(old['metadata']).get('data_id')
                if previous_id is not None and metadata.get('data_id') != previous_id:
                    raise RuntimeError('Capture identity reused for a different full DataIdentifier; check source epoch')
                if not (self.root / old['image_path']).is_file():
                    atomic_bytes(self.root / old['image_path'], data)
                return old['id'], False
            pending = db.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('queued','processing','blocked','error')").fetchone()[0]
            pending += db.execute("SELECT COUNT(*) FROM publication_queue p JOIN jobs j ON j.id=p.job_id "
                                  "WHERE j.state='done' AND p.state IN ('pending','blocked','uncertain')").fetchone()[0]
            if pending >= self.max_pending:
                raise CapacityError('Pending-job limit reached; no capture is acknowledged')
            if shutil.disk_usage(self.root).free - len(data) < self.disk_reserve:
                raise CapacityError('Disk reserve would be crossed; no capture is acknowledged')
            atomic_bytes(target, data)
            state = 'queued' if extension != '.bin' else 'unsupported'
            db.execute('INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                       (ident, source_key, str(target.relative_to(self.root)), digest,
                        encode(metadata), mode, state, now, now, 0, None,
                        None if state == 'queued' else 'Non-JPEG/PNG image preserved, not decoded'))
        return ident, True

    def record(self, key, kind, metadata):
        with self.connection() as db:
            db.execute('INSERT OR IGNORE INTO records VALUES (?,?,?,?)',
                       (key, kind, encode(metadata), time.time()))

    def action_channels(self, group_name, action_name, scan=4000):
        """Channels of every other capture the robot stored for one action (any record kind: metadata, skipped
        images of other cameras, non-image files), e.g. a thermal or acoustic capture beside the PTZ photo."""
        if not group_name or not action_name:
            return []
        with self.connection() as db:
            rows = db.execute('SELECT metadata FROM records ORDER BY created DESC LIMIT ?', (int(scan),)).fetchall()
        found = []
        for (text,) in rows:
            try:
                meta = json.loads(text)
            except ValueError:
                continue
            if not isinstance(meta, dict):
                continue
            ident = meta.get('data_id') if isinstance(meta.get('data_id'), dict) else {}
            action = ident.get('action_id') if isinstance(ident.get('action_id'), dict) else {}
            group = meta.get('group_name') or action.get('group_name')
            name = meta.get('action_name') or action.get('action_name')
            channel = meta.get('channel') or ident.get('channel')
            if group == group_name and name == action_name and isinstance(channel, str) and channel not in found:
                found.append(channel)
        return found

    def action_metadata(self, group_name, action_name, limit=50, scan=4000):
        """Metadata records the mission stored for one action (newest first), as dictionaries."""
        if not group_name or not action_name:
            return []
        with self.connection() as db:
            rows = db.execute("SELECT metadata FROM records WHERE kind='metadata' ORDER BY created DESC LIMIT ?",
                              (int(scan),)).fetchall()
        found = []
        for (text,) in rows:
            try:
                meta = json.loads(text)
            except ValueError:
                continue
            if isinstance(meta, dict) and meta.get('group_name') == group_name and meta.get('action_name') == action_name:
                found.append(meta)
                if len(found) >= limit:
                    break
        return found

    def claim(self, allowed_modes, settle=0):
        if not allowed_modes:
            return None
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            marks = ','.join('?' for _ in allowed_modes)
            # A live-service request ('ncb') has the robot's call waiting on it: it goes first and
            # needs no settling time (its bytes arrive complete in the request).
            row = db.execute("SELECT * FROM jobs WHERE state='queued' AND mode IN (" + marks +
                             ") AND (mode='ncb' OR created<=?) ORDER BY CASE WHEN mode='ncb' THEN 0 ELSE 1 END,created,id LIMIT 1",
                             tuple(allowed_modes) + (time.time() - settle,)).fetchone()
            if row is None:
                return None
            db.execute("UPDATE jobs SET state='processing',attempts=attempts+1,updated=? WHERE id=?",
                       (time.time(), row['id']))
        return self.job(row['id'])

    def finish(self, ident, state, result=None, error=None):
        if state not in ('done', 'error', 'blocked'):
            raise ValueError('Invalid completion state')
        with self.connection() as db:
            changed = db.execute('UPDATE jobs SET state=?,result=?,error=?,updated=? '
                                 "WHERE id=? AND state='processing'",
                                 (state, encode(result) if result is not None else None,
                                  error, time.time(), ident)).rowcount
            if changed != 1:
                raise RuntimeError('Job is no longer owned by a processing worker')
            if state == 'done':
                # Commit the result and its publication work in one transaction.
                row = db.execute("SELECT metadata,updated FROM jobs WHERE id=? AND mode='live'", (ident,)).fetchone()
                if row is not None:
                    disposition = 'pending' if json.loads(row['metadata']).get('provenance') == 'live_daq_store' else 'ineligible'
                    db.execute('INSERT OR IGNORE INTO publication_queue VALUES (?,?,?,?,NULL)',
                               (ident, disposition, row['updated'], row['updated']))

    def publication_jobs(self, limit=4):
        """Oldest pending results, with one bounded query and no newest-N cutoff."""
        with self.connection() as db:
            rows = db.execute("SELECT j.* FROM publication_queue p JOIN jobs j ON j.id=p.job_id "
                              "WHERE p.state='pending' AND j.state='done' "
                              "ORDER BY p.pending_at,p.job_id LIMIT ?", (int(limit),)).fetchall()
        result = []
        for row in rows:
            job = dict(row)
            job['metadata'] = json.loads(job['metadata'])
            job['result'] = json.loads(job['result']) if job['result'] else None
            result.append(job)
        return result

    def publication_disposition(self, ident, state, error=None):
        if state not in ('stored_on_robot', 'uncertain', 'blocked', 'ineligible'):
            raise ValueError('Invalid publication disposition')
        with self.connection() as db:
            db.execute('UPDATE publication_queue SET state=?,updated=?,error=? WHERE job_id=?',
                       (state, time.time(), error, ident))

    def publication_summary(self):
        with self.connection() as db:
            counts = dict(db.execute('SELECT state,COUNT(*) FROM publication_queue GROUP BY state').fetchall())
            oldest = db.execute("SELECT MIN(pending_at) FROM publication_queue WHERE state='pending'").fetchone()[0]
            blocked = [dict(row) for row in db.execute("SELECT job_id,state,error FROM publication_queue "
                       "WHERE state IN ('blocked','uncertain') ORDER BY updated DESC LIMIT 10")]
        return {'states': counts, 'oldest_pending_age_seconds': max(0, time.time() - oldest) if oldest else 0,
                'blocked_examples': blocked}

    def recover_interrupted(self):
        # Caller holds the worker lock. Do not auto-resubmit a possibly active server request.
        with self.connection() as db:
            count = db.execute("UPDATE jobs SET state='blocked',error=?,updated=? WHERE state='processing'",
                               ('Previous worker exited without confirming completion. Manual retry required.',
                                time.time())).rowcount
        return count

    def retry(self, ident):
        with self.connection() as db:
            row = db.execute('SELECT * FROM jobs WHERE id=?', (ident,)).fetchone()
            if row is None or row['state'] not in ('blocked', 'error'):
                raise ValueError('Only an error/blocked job can be retried')
            db.execute('INSERT INTO events(at,kind,detail) VALUES (?,?,?)',
                       (utcnow(), 'manual_retry', encode(dict(row))))
            db.execute("UPDATE jobs SET state='queued',updated=?,error=NULL WHERE id=?", (time.time(), ident))

    def live_result_for(self, image_sha256, within=900):
        """The most recent finished live-service read of exactly these image bytes, or None."""
        with self.connection() as db:
            row = db.execute("SELECT id FROM jobs WHERE mode='ncb' AND state='done' AND image_sha256=? "
                             'AND updated>=? ORDER BY updated DESC LIMIT 1',
                             (image_sha256, time.time() - within)).fetchone()
        return self.job(row['id']) if row is not None else None

    def recent_live_jobs(self, around, window=180):
        """Live-service jobs created within `window` seconds of `around` (for reuse diagnostics)."""
        with self.connection() as db:
            rows = db.execute("SELECT id FROM jobs WHERE mode='ncb' AND created BETWEEN ? AND ? ORDER BY created",
                              (around - window, around + window)).fetchall()
        return [self.job(r['id']) for r in rows]

    def job(self, ident):
        with self.connection() as db:
            row = db.execute('SELECT * FROM jobs WHERE id=?', (ident,)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out['metadata'] = json.loads(out['metadata'])
        out['result'] = json.loads(out['result']) if out['result'] else None
        return out

    def jobs_in_state(self, state, limit=5000):
        """Every job in one state (oldest first), not only the newest N of all jobs."""
        with self.connection() as db:
            ids = [r[0] for r in db.execute('SELECT id FROM jobs WHERE state=? ORDER BY created LIMIT ?',
                                            (state, int(limit)))]
        return [self.job(i) for i in ids]

    def jobs(self, limit=200):
        with self.connection() as db:
            ids = [r[0] for r in db.execute('SELECT id FROM jobs ORDER BY created DESC LIMIT ?', (int(limit),))]
        return [self.job(i) for i in ids]

    def summary(self):
        with self.connection() as db:
            counts = dict(db.execute('SELECT state,COUNT(*) FROM jobs GROUP BY state').fetchall())
            modes = dict(db.execute('SELECT mode,COUNT(*) FROM jobs GROUP BY mode').fetchall())
            records = db.execute('SELECT COUNT(*) FROM records').fetchone()[0]
            age = db.execute("SELECT MIN(created) FROM jobs WHERE state='queued'").fetchone()[0]
        return {'states': counts, 'modes': modes, 'metadata_records': records,
                'oldest_queued_age_seconds': time.time() - age if age else 0,
                'accuracy': None, 'note': 'Queue completion and reader agreement are NOT accuracy'}

    def snapshot(self, destination):
        with self.connection() as source:
            target = sqlite3.connect(str(destination))
            try:
                source.backup(target)
            finally:
                target.close()
