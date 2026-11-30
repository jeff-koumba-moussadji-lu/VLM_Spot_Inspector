"""Protected local robot credentials; never accepted in argv or environment."""
import json
import os
from pathlib import Path
import stat
import tempfile

SCHEMA = 'project-gauge-ai/robot-credentials/1'
MAX_BYTES = 4096


def read_private_json(path, owner_uid, max_bytes=MAX_BYTES):
    path = Path(path)
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError('Credential path must be absolute and cannot traverse symbolic links')
    fd = os.open(str(path), os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0))
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner_uid or
                stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1 or info.st_size > max_bytes):
            raise ValueError('Credential file must be an ordinary private 0600 file owned by its service account')
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError('Credential file exceeds size limit')
        result = json.loads(data)
        if not isinstance(result, dict):
            raise ValueError('Credential file must contain an object')
        return result
    finally:
        os.close(fd)


def robot_credentials(path, owner_uid=None, expected_robot=None):
    value = read_private_json(path, os.geteuid() if owner_uid is None else owner_uid)
    if set(value) != {'schema', 'robot', 'username', 'password', 'robot_serial'} or value.get('schema') != SCHEMA:
        raise ValueError('Unsupported robot credential document')
    for key in ('robot', 'username', 'password', 'robot_serial'):
        if not isinstance(value.get(key), str) or not value[key] or len(value[key]) > 2048 or any(c in value[key] for c in '\r\n\0'):
            raise ValueError('Robot credential document has an invalid field')
    if expected_robot and value['robot'] != expected_robot:
        raise ValueError('Stored robot credential belongs to another robot address')
    return value


def write_private_json(path, value, uid, gid):
    path = Path(path)
    if path.is_symlink() or path.parent.resolve() != path.parent:
        raise ValueError('Private output cannot traverse a symbolic link')
    data = (json.dumps(value, sort_keys=True, allow_nan=False) + '\n').encode('utf-8')
    if len(data) > MAX_BYTES:
        raise ValueError('Credential input exceeds size limit')
    fd, temporary = tempfile.mkstemp(prefix='.credential-', dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        os.fchown(fd, uid, gid)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, str(path))
        directory = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def validate_robot(robot, username, password):
    """Authenticate and query identity/DAQ using the same bounded client path."""
    from .collector import connect
    read_fd, write_fd = os.pipe()
    client_robot = None
    try:
        payload = json.dumps({'username': username, 'password': password}).encode() + b'\n'
        if len(payload) > MAX_BYTES:
            raise ValueError('Robot credential input exceeds supported size')
        os.write(write_fd, payload)
        os.close(write_fd)
        write_fd = None
        try:
            client_robot, client, _, serial = connect(robot, username, read_fd)
        finally:
            read_fd = None  # connect owns and closes its anonymous credential pipe
        try:
            client.query_max_capture_id(timeout=15)
        except Exception as error:
            raise RuntimeError('Authenticated DAQ read did not complete [%s]' % type(error).__name__) from None
        return serial
    finally:
        for fd in (read_fd, write_fd):
            if fd is not None:
                os.close(fd)
        sync = getattr(client_robot, '_time_sync_thread', None)
        if sync is not None:
            sync.stop()
