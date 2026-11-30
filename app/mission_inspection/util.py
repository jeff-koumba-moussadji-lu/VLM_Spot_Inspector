"""Small, dependency-free filesystem and runtime utilities (Python 3.8+ / Linux)."""
import contextlib
import datetime
import fcntl
import hashlib
import json
import math
import os
import re
import tempfile
from pathlib import Path


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, sort_keys=True)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def atomic_bytes(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.writing-', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, str(path))
        directory = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def atomic_json(path, obj):
    atomic_bytes(path, (encode(obj) + '\n').encode())


def confined(root, name):
    root = Path(root).resolve()
    p = (root / name).resolve()
    if p == root or root not in p.parents:
        raise ValueError('Path must name a file inside its root')
    return p


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


@contextlib.contextmanager
def lock(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+') as out:
        try:
            fcntl.flock(out.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another process holds this lock: ' + str(path)) from None
        try:
            yield
        finally:
            fcntl.flock(out.fileno(), fcntl.LOCK_UN)


def memory():
    out = {}
    try:
        for line in Path('/proc/meminfo').read_text().splitlines():
            key, value = line.split(':', 1)
            if key in ('MemTotal', 'MemAvailable', 'SwapTotal', 'SwapFree'):
                out[key] = int(value.split()[0]) * 1024
    except (OSError, ValueError):
        pass
    return out


def image_extension(data):
    if data.startswith(b'\xff\xd8\xff'):
        return '.jpg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return '.png'
    return '.bin'


def clean_error(error):
    # Exceptions can contain URLs or credentials; remove familiar token/password forms.
    text = str(error)
    text = re.sub(r'(?i)(bearer\s+)[\w.\-]+', r'\1[REDACTED]', text)
    text = re.sub(r'(?i)((?:password|secret|api[_-]?key|token)[\s:=]+)[^\s,;]+',
                  r'\1[REDACTED]', text)
    return text[:8192]


def safe_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
