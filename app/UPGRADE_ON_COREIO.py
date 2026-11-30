"""Verified upgrade of the existing configured Autowalk sidecar."""
import argparse
import fcntl
import hashlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULT = '/data/home/spot/Spot_Autowalk_AI_v0.2.0'


def digest(data):
    return hashlib.sha256(data).hexdigest()


def replace(path, data, mode):
    path.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.NamedTemporaryFile(dir=str(path.parent), delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.chmod(str(temp), mode)
            os.replace(str(temp), str(path))
        finally:
            if temp.exists():
                temp.unlink()


def install(target, quiesce=None):
    if not (target / 'mission_inspection/cli.py').is_file() or not (target / 'config/local.json').is_file():
        raise ValueError('Expected configured v0.2.1 application at ' + str(target))
    manifest = json.loads((ROOT / 'UPGRADE_MANIFEST.json').read_text())
    pending = []
    seen = set()
    for row in manifest['files']:
        relative = Path(row['path'])
        dest = target / relative
        if (relative in seen or relative.is_absolute() or '..' in relative.parts or
                relative.parts[0] in ('config', '.sdk') or dest.resolve() != dest):
            raise ValueError('Unsafe upgrade path: ' + str(relative))
        seen.add(relative)
        new = (ROOT / relative).read_bytes()
        if digest(new) != row['after']:
            raise ValueError('Upgrade checksum mismatch: ' + str(relative))
        old = dest.read_bytes() if dest.exists() else None
        current = digest(old) if old is not None else None
        if current == row['after']:
            continue
        if current != row['before']:
            raise ValueError('Locally changed file preserved: ' + str(dest) + '. Reconcile before upgrading.')
        pending.append((dest, relative, old, new, row['mode'], dest.stat().st_mode & 0o777 if old is not None else None))
    if not pending:
        print('v0.3.0 is already installed.')
        return
    # Validate every file before touching a running application.
    if quiesce is None:
        sys.path.insert(0, str(target))
        from mission_inspection.services import stop, owned_running
        from mission_inspection.store import Store
        spool = Store(os.environ.get('MISSION_SPOOL', str(Path.home() / 'autowalk-ai-data')))
        for name in ('worker', 'publisher'):
            record = spool.root / ('service-' + name + '.json')
            if record.exists() and owned_running(json.loads(record.read_text())):
                raise RuntimeError('The %s is active. After pending work finishes, run STOP.sh and reapply.' % name)
        for name in ('worker', 'publisher', 'collector'):
            stop(spool, name)
    else:
        quiesce()
    backup = Path(tempfile.mkdtemp(prefix='pre-pipeline-0.3.0-', dir=str(target)))
    for dest, relative, old, _, _, _ in pending:
        if old is not None:
            saved = backup / relative
            saved.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(dest), str(saved))
    applied = []
    try:
        for dest, relative, old, new, mode, old_mode in pending:
            replace(dest, new, mode)
            applied.append((dest, old, old_mode))
    except BaseException:
        for dest, old, old_mode in reversed(applied):
            if old is None:
                dest.unlink()
            else:
                replace(dest, old, old_mode)
        raise
    print('Installed v0.3.0 in', target)
    print('Previous release files saved in', backup)
    print('On Core I/O run START_MODEL_BACKGROUND.sh, then START_PIPELINE.sh.')
    print('Use RESULTS.sh and VERIFY_ORBIT.sh to check actual delivery.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', default=DEFAULT)
    target = Path(parser.parse_args().target).resolve()
    try:
        with (target / '.pipeline-upgrade.lock').open('a+') as install_lock:
            fcntl.flock(install_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            install(target)
    except Exception as error:
        sys.exit('Upgrade stopped: ' + str(error))
