"""Install optional selection of a separately built, verified ARM64 runtime."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TARGET = Path('/data/home/spot/Spot_Autowalk_AI_v0.2.0')
FILES = ('mission_inspection/model_service.py',)
LOCKS = ('model/background-launch.lock', 'model/background-supervisor.lock',
         'model/supervisor.lock', 'model/container-action.lock')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write_atomic(path, data, mode):
    with tempfile.NamedTemporaryFile(dir=str(path.parent), delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.chmod(str(temporary), mode)
            os.replace(str(temporary), str(path))
            directory = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if temporary.exists():
                temporary.unlink()


def install(target, spool):
    manifest = json.loads((ROOT / 'manifest.json').read_text())
    if set(manifest['files']) != set(FILES):
        raise ValueError('Unexpected patch file list')
    prepared = {}
    for relative in FILES:
        path = target / relative
        if path.is_symlink() or path.resolve() != path or not path.parent.is_dir():
            raise ValueError('Patch destination must be an ordinary path: ' + relative)
        data = (ROOT / 'payload' / relative).read_bytes()
        if digest(data) != manifest['files'][relative]['after']:
            raise ValueError('Patch checksum mismatch: ' + relative)
        if relative.endswith('.py'):
            compile(data, str(path), 'exec')
        prepared[relative] = data

    with contextlib.ExitStack() as stack:
        for relative in LOCKS:
            path = spool / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = stack.enter_context(path.open('a+'))
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('Model lifecycle is active. Use STOP_MODEL.sh before applying this update.') from None
        previous = {}
        changed = []
        for relative in FILES:
            path = target / relative
            old = path.read_bytes() if path.exists() else None
            old_hash = digest(old) if old is not None else None
            spec = manifest['files'][relative]
            if old_hash not in spec['before'] + [spec['after']]:
                raise ValueError('Unrecognized local file preserved: ' + relative)
            mode = (path.stat().st_mode & 0o777) if old is not None else 0o600
            previous[relative] = (old, mode)
            if old_hash != spec['after']:
                changed.append(relative)
        if not changed:
            print('Runtime selection support v0.3.4 is already installed.')
            return
        backup = Path(tempfile.mkdtemp(prefix='pre-runtime-selection-0.3.4-', dir=str(target)))
        # Persist all pre-update files before replacing any source.
        for relative in changed:
            data, mode = previous[relative]
            if data is not None:
                saved = backup / relative
                saved.parent.mkdir(parents=True, exist_ok=True)
                write_atomic(saved, data, mode)
        (backup / 'manifest.json').write_text(json.dumps({
            'changed': changed,
            'previously_absent': [r for r in changed if previous[r][0] is None],
            'before': {r: digest(previous[r][0]) if previous[r][0] is not None else None for r in changed}
        }, indent=2) + '\n')
        applied = []
        try:
            for relative in changed:
                # Track before calling: failure after rename still needs rollback.
                applied.append(relative)
                write_atomic(target / relative, prepared[relative], previous[relative][1])
        except BaseException:
            failures = []
            for relative in reversed(applied):
                try:
                    data, mode = previous[relative]
                    if data is None:
                        if (target / relative).exists():
                            (target / relative).unlink()
                    else:
                        write_atomic(target / relative, data, mode)
                except Exception:
                    failures.append(relative)
            if failures:
                raise RuntimeError('Rollback incomplete for %s. Original files: %s' % (failures, backup)) from None
            raise
    print('RUNTIME SELECTION SUPPORT INSTALLED:', target)
    print('Backup:', backup)
    print('No services were restarted. The worker halt and queued photos are preserved.')
    print('Next: SELECT_RUNTIME.py, then the existing TRY_ONE_IMAGE.sh.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', default=str(TARGET))
    parser.add_argument('--spool', default=os.environ.get('MISSION_SPOOL', str(Path.home() / 'autowalk-ai-data')))
    args = parser.parse_args()
    os.umask(0o077)
    try:
        install(Path(args.target).resolve(), Path(args.spool).resolve())
    except Exception as error:
        raise SystemExit('Runtime selection update stopped: ' + str(error))
