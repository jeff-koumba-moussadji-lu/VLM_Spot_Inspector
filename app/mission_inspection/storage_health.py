"""Bound managed diagnostics and expose disk backpressure without deleting evidence.

Image, result, publication, queue and receipt files are never removed here.
Only callers that own a log writer may use append_bounded_log; rotating a file
behind a child's open stdout descriptor is deliberately unsupported.
"""
import contextlib
import fcntl
import os
from pathlib import Path
import shutil
import stat
import time

from .util import utcnow

MIB = 1024 ** 2
GIB = 1024 ** 3


def _ordinary(path, missing=True):
    path = Path(path).absolute()
    if path.parent.resolve() != path.parent or path.is_symlink():
        raise ValueError('Managed log path must not traverse symbolic links')
    if path.exists():
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('Managed log must be an ordinary unlinked file')
    elif not missing:
        raise ValueError('Managed log is missing')
    return path


@contextlib.contextmanager
def _writer_lock(path):
    lock_path = _ordinary(path.with_name(path.name + '.rotate.lock'))
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0) |
                 getattr(os, 'O_CLOEXEC', 0) | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('Managed log lock must be an ordinary file')
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def append_bounded_log(path, data, max_bytes=10 * MIB, backups=3, durable=False):
    """Append bounded bytes, rotating only through this single writer contract.

    A chunk larger than one segment retains its tail with an explicit truncation
    marker. At most ``backups + 1`` segments exist. The return value reports any
    dropped bytes; this is diagnostic retention, never a measurement receipt.
    """
    if type(max_bytes) is not int or max_bytes < 256 or type(backups) is not int or not 0 <= backups <= 10:
        raise ValueError('Invalid managed log bounds')
    if isinstance(data, str):
        data = data.encode('utf-8', 'replace')
    if not isinstance(data, bytes):
        raise TypeError('Managed log append requires bytes or text')
    path = Path(path).absolute()
    if path.parent.resolve() != path.parent:
        raise ValueError('Managed log parent must not traverse symbolic links')
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    dropped = 0
    if len(data) > max_bytes:
        marker = b'[managed diagnostic chunk truncated; newest bytes retained]\n'
        dropped = len(data) - (max_bytes - len(marker))
        data = marker + data[-(max_bytes - len(marker)):]
    with _writer_lock(path):
        _ordinary(path)
        parts = [path.with_name(path.name + '.' + str(i)) for i in range(1, backups + 1)]
        for candidate in parts:
            _ordinary(candidate)
        rotate = path.exists() and path.stat().st_size + len(data) > max_bytes
        if rotate:
            if backups:
                if parts[-1].exists():
                    parts[-1].unlink()
                for index in range(backups - 1, 0, -1):
                    if parts[index - 1].exists():
                        os.replace(str(parts[index - 1]), str(parts[index]))
                os.replace(str(path), str(parts[0]))
            else:
                path.unlink()
        fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT |
                     getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0) | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError('Managed log was replaced by a nonregular file')
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                if not written:
                    raise OSError('Managed log write made no progress')
                view = view[written:]
            if durable:
                os.fsync(fd)
        finally:
            os.close(fd)
    return {'bytes_written': len(data), 'chunk_bytes_dropped': dropped, 'rotated': rotate,
            'max_bytes': max_bytes, 'backups': backups}


def maintenance_tick(store, config=None, disk_usage=shutil.disk_usage, now=time.time):
    """Return/persist truthful storage pressure; never delete captured evidence.

    The runner may pause collection/inference on ``pause_new_work``. Publishing
    already-created snapshots and read-only verification may continue if their
    own durable receipt writes remain possible. Clearing pressure requires free
    space above the configured resume margin, avoiding rapid restarts.
    """
    cfg = (config or {}).get('storage', {})
    if not isinstance(cfg, dict):
        raise ValueError('storage configuration must be an object')
    reserve = cfg.get('minimum_free_bytes', max(int(getattr(store, 'disk_reserve', GIB)), GIB))
    margin = cfg.get('resume_margin_bytes', 256 * MIB)
    if type(reserve) is not int or reserve < GIB or type(margin) is not int or not 0 <= margin <= 10 * GIB:
        raise ValueError('Storage reserve must be at least 1 GiB and margin at most 10 GiB')
    previous = store.get('storage_health') or {}
    measured = disk_usage(store.root)
    free = measured.free
    if type(free) is not int or free < 0:
        raise RuntimeError('Available disk space is not a valid measurement')
    recovery_floor = reserve + margin if previous.get('pause_new_work') else reserve
    paused = free < recovery_floor
    queues = store.summary()
    publications = store.publication_summary()
    report = {'schema': 'project-gauge-ai/storage-health/1', 'at': utcnow(), 'checked_at': now(),
              'free_bytes': free, 'minimum_free_bytes': reserve, 'resume_margin_bytes': margin,
              'pause_new_work': paused, 'phase': 'disk_pressure' if paused else 'healthy',
              'image_result_receipt_deletion': False,
              'pending_images': sum(queues['states'].get(state, 0) for state in ('queued', 'processing', 'blocked', 'error')),
              'publication_states': publications['states'],
              'retention': 'Originals, results and publication receipts remain until explicit operator archival. '
                           'Capacity is finite; low space pauses new work rather than deleting undelivered data.'}
    store.set('storage_health', report)
    return report
