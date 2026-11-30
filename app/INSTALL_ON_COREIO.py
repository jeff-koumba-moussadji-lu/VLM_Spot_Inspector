"""Upgrade only verified application files; preserve configuration and inspection data."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import signal
import sys
import tempfile
import time
import types
import uuid

ROOT = Path(__file__).resolve().parent
TARGET = Path('/data/home/spot/Spot_Autowalk_AI_v0.2.0')
DEFAULT_SPOOL = Path('/data/home/spot/autowalk-ai-data')
PROTECTED = {'config', '.sdk', 'sdk_wheels', 'runtime', 'validation', 'tests',
             'work', 'build-results', 'bundles', 'models', 'data'}
PROTECTED_FILES = {'UPGRADE_FROM_NUC.sh', 'UPGRADE_ON_COREIO.py', 'UPGRADE_MANIFEST.json',
                   'FILES.sha256', 'PILOT_MANIFEST.json'}
LOCKS = ('model/background-launch.lock', 'model/background-supervisor.lock',
         'model/supervisor.lock', 'model/container-action.lock',
         'service-worker.lock', 'worker.lock', 'service-publisher.lock', 'publisher.lock',
         'service-orbit-monitor.lock', 'orbit-monitor.lock', 'service-collector.lock')
HASH = re.compile(r'[0-9a-f]{64}')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def ordinary_root(path):
    path = Path(path).absolute()
    if path.is_symlink() or path.resolve() != path or not path.is_dir():
        raise ValueError('Expected an existing ordinary directory: ' + str(path))
    return path


def relative_path(value):
    if not isinstance(value, str) or not value or '\\' in value:
        raise ValueError('Invalid installation path')
    relative = Path(value)
    if relative.is_absolute() or '..' in relative.parts or '.' in relative.parts:
        raise ValueError('Installation paths must stay within the application')
    if relative.as_posix() != value or relative.parts[0] in PROTECTED or value in PROTECTED_FILES:
        raise ValueError('Protected or noncanonical installation path: ' + value)
    if any(part.startswith('.') for part in relative.parts):
        raise ValueError('Hidden installation paths are not permitted')
    return relative


def ordinary_path(root, relative, allow_missing=True):
    path = root
    for part in Path(relative).parts:
        path = path / part
        if path.is_symlink():
            raise ValueError('Symbolic link preserved; installation refused: ' + str(path))
        if path.exists() and path != root / relative and not path.is_dir():
            raise ValueError('Nondirectory installation parent: ' + str(path))
    if path.exists() and not path.is_file():
        raise ValueError('Expected an ordinary file: ' + str(path))
    if not allow_missing and not path.is_file():
        raise ValueError('Required file is missing: ' + str(path))
    return path


def file_mode(value):
    if isinstance(value, str) and re.fullmatch(r'(?:0o)?[0-7]{3,4}', value):
        value = int(value[2:] if value.startswith('0o') else value, 8)
    if not isinstance(value, int) or isinstance(value, bool) or value not in (0o600, 0o644, 0o700, 0o755):
        raise ValueError('Manifest file mode must be 0600, 0644, 0700 or 0755')
    return value


def prepare(package_root, target):
    """Read and validate every source and preimage before any mutation."""
    package_root, target = ordinary_root(package_root), ordinary_root(target)
    config_path = ordinary_path(target, Path('config/local.json'), allow_missing=False)
    config = json.loads(config_path.read_text())
    if not isinstance(config, dict) or not config:
        raise ValueError('Existing config/local.json does not describe a configured application')
    manifest_path = ordinary_path(package_root, Path('PILOT_MANIFEST.json'), allow_missing=False)
    manifest_bytes = manifest_path.read_bytes()
    manifest = json.loads(manifest_bytes)
    files = manifest.get('files') if isinstance(manifest, dict) else None
    if not isinstance(files, dict) or not files:
        raise ValueError('PILOT_MANIFEST.json must contain a nonempty files mapping')
    prepared, previous, changed = {}, {}, []
    for name, spec in sorted(files.items()):
        relative = relative_path(name)
        if not isinstance(spec, dict) or not isinstance(spec.get('before'), list):
            raise ValueError('Invalid manifest preimage list: ' + name)
        if not isinstance(spec.get('after'), str) or not HASH.fullmatch(spec['after']):
            raise ValueError('Invalid manifest output hash: ' + name)
        if any(value is not None and (not isinstance(value, str) or not HASH.fullmatch(value))
               for value in spec['before']):
            raise ValueError('Invalid manifest preimage hash: ' + name)
        mode = file_mode(spec.get('mode'))
        data = ordinary_path(package_root, relative, allow_missing=False).read_bytes()
        if digest(data) != spec['after']:
            raise ValueError('Package checksum mismatch: ' + name)
        if name.endswith('.py'):
            compile(data, str(package_root / relative), 'exec')
        destination = ordinary_path(target, relative)
        old = destination.read_bytes() if destination.exists() else None
        old_hash = digest(old) if old is not None else None
        if old_hash not in spec['before'] + [spec['after']]:
            raise ValueError('Unknown local changes preserved; installation refused: ' + name)
        old_mode = destination.stat().st_mode & 0o777 if old is not None else None
        prepared[name] = (data, mode)
        previous[name] = (old, old_mode)
        if old_hash != spec['after'] or old_mode != mode:
            changed.append(name)
    return {'manifest': manifest, 'manifest_bytes': manifest_bytes, 'prepared': prepared,
            'previous': previous, 'changed': changed, 'config': config,
            'package_root': package_root, 'target': target}


def stop_instructions(target, monitor=False):
    first = 'bash PILOT_STOP.sh' if monitor and (target / 'PILOT_STOP.sh').is_file() else 'bash STOP.sh'
    return ('Run on Core I/O: cd %s && %s && bash STOP_MODEL.sh; '
            'then rerun INSTALL_ON_COREIO.py with the same arguments.') % (shlex.quote(str(target)), first)


@contextlib.contextmanager
def upgrade_locks(spool, target, config):
    spool = Path(spool).absolute()
    if spool.is_symlink() or spool.resolve() != spool:
        raise ValueError('Spool path must not traverse symbolic links')
    legacy = Path(config.get('legacy_root', '/data/home/spot/coreio-standalone-v2')).absolute()
    if legacy.is_symlink() or legacy.resolve() != legacy:
        raise ValueError('Configured reader path must not traverse symbolic links')
    paths = [spool / relative for relative in LOCKS] + [legacy / 'state/inference.lock']
    with contextlib.ExitStack() as stack:
        for path in paths:
            if path.is_symlink() or path.parent.resolve() != path.parent:
                raise ValueError('Lifecycle lock path must not traverse symbolic links')
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = stack.enter_context(path.open('a+'))
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('Application lifecycle is active; no source files changed. ' +
                                   stop_instructions(target, monitor='orbit-monitor' in path.name)) from None
        yield


@contextlib.contextmanager
def existing_services(prepared):
    """Execute only verified old stdlib modules, without importing stale pyc or package init."""
    names = ('mission_inspection/util.py', 'mission_inspection/services.py')
    for name in names:
        if name not in prepared['previous'] or prepared['previous'][name][0] is None:
            raise ValueError('Manifest must verify existing service ownership code: ' + name)
    package_name = '_pilot_old_services_' + uuid.uuid4().hex
    package = types.ModuleType(package_name)
    package.__path__ = [str(prepared['target'] / 'mission_inspection')]
    loaded = [package_name]
    sys.modules[package_name] = package
    try:
        for relative, short in zip(names, ('util', 'services')):
            name = package_name + '.' + short
            module = types.ModuleType(name)
            module.__package__ = package_name
            module.__file__ = str(prepared['target'] / relative)
            sys.modules[name] = module
            loaded.append(name)
            exec(compile(prepared['previous'][relative][0], module.__file__, 'exec'), module.__dict__)
        yield sys.modules[package_name + '.services']
    finally:
        for name in reversed(loaded):
            sys.modules.pop(name, None)


def read_service_record(spool, name):
    path = ordinary_path(spool, Path('service-' + name + '.json'))
    if not path.exists():
        return None
    if path.stat().st_size > 128 * 1024:
        raise ValueError('Managed service record is unexpectedly large: ' + name)
    record = json.loads(path.read_text())
    if not isinstance(record, dict):
        raise ValueError('Invalid managed service record: ' + name)
    return record


def stop_collector_locked(services, record, timeout=10):
    """Stop the verified collector while the caller retains its lifecycle lock."""
    pid = record.get('pid')
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        raise ValueError('Invalid collector PID; no process was signalled')
    if not services.owned_running(record):
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + timeout
    while services.owned_running(record):
        if time.monotonic() >= deadline:
            raise RuntimeError('Owned collector did not exit after SIGTERM; no source files changed')
        time.sleep(0.1)
    print('Managed collector stopped; its lifecycle lock remains held during installation.')
    return True


def quiesce_services(prepared, spool):
    with existing_services(prepared) as services:
        for name in ('worker', 'publisher', 'orbit-monitor'):
            record = read_service_record(spool, name)
            if record and services.owned_running(record):
                raise RuntimeError('Managed %s is active; no source files changed. %s' %
                                   (name, stop_instructions(prepared['target'], monitor=name == 'orbit-monitor')))
        collector = read_service_record(spool, 'collector')
        stopped = bool(collector and services.owned_running(collector))
        if stopped:
            # services.stop may acquire service-collector.lock itself. Retain our
            # lock and perform the same identity-checked single-PID stop here.
            stop_collector_locked(services, collector)
            if services.owned_running(collector):
                raise RuntimeError('Collector stop was not confirmed; no source files changed')
        return stopped


def fsync_directory(path):
    fd = os.open(str(path), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_atomic(path, data, mode):
    with tempfile.NamedTemporaryFile(dir=str(path.parent), delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.chmod(str(temporary), mode)
            os.replace(str(temporary), str(path))
            fsync_directory(path.parent)
        finally:
            if temporary.exists():
                temporary.unlink()


def ensure_parents(root, relative, created):
    current = root
    for part in Path(relative).parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise ValueError('Destination parent became a symbolic link')
        if not current.exists():
            current.mkdir(mode=0o700)
            created.append(current)
            fsync_directory(current.parent)
        elif not current.is_dir():
            raise ValueError('Destination parent is not a directory')


def install(target, spool, package_root=ROOT, check_only=False):
    prepared = prepare(package_root, target)
    target, spool = prepared['target'], Path(spool).absolute()
    if not prepared['changed']:
        print('PILOT APPLICATION ALREADY CURRENT:', target)
        return {'installed': True, 'changed': False, 'target': str(target)}
    if check_only:
        print('PILOT APPLICATION UPGRADE PENDING:', len(prepared['changed']), 'verified files')
        return {'installed': False, 'changed': True, 'target': str(target)}
    with upgrade_locks(spool, target, prepared['config']):
        # Recheck all preimages under the lifecycle locks before stopping a service.
        current = prepare(package_root, target)
        if current['previous'] != prepared['previous'] or current['manifest_bytes'] != prepared['manifest_bytes']:
            raise RuntimeError('Application or package changed during validation; no files changed')
        stopped_collector = quiesce_services(prepared, spool)
        backup = Path(tempfile.mkdtemp(prefix='pre-pilot-0.7.0-', dir=str(target)))
        changed, previous = prepared['changed'], prepared['previous']
        for name in changed:
            old, old_mode = previous[name]
            if old is not None:
                saved = backup / name
                saved.parent.mkdir(parents=True, exist_ok=True)
                write_atomic(saved, old, old_mode)
        write_atomic(backup / 'PILOT_MANIFEST.json', prepared['manifest_bytes'], 0o600)
        transaction = {'schema': 'project-gauge-ai/pilot-upgrade/1', 'state': 'prepared',
                       'changed': changed, 'collector_stopped': stopped_collector,
                       'previously_absent': [name for name in changed if previous[name][0] is None],
                       'before': {name: digest(previous[name][0]) if previous[name][0] is not None else None
                                  for name in changed},
                       'before_modes': {name: previous[name][1] for name in changed}, 'applied': []}

        def journal():
            write_atomic(backup / 'transaction.json', (json.dumps(transaction, indent=2) + '\n').encode(), 0o600)

        journal()
        applied, created = [], []
        try:
            transaction['state'] = 'applying'
            for name in changed:
                ordinary_path(target, Path(name))
                ensure_parents(target, name, created)
                # Register before mutation so failures after rename also roll back.
                applied.append(name)
                transaction['applied'] = list(applied)
                journal()
                data, mode = prepared['prepared'][name]
                write_atomic(target / name, data, mode)
            transaction['state'] = 'complete'
            journal()
        except BaseException:
            failures = []
            for name in reversed(applied):
                try:
                    path = ordinary_path(target, Path(name))
                    old, old_mode = previous[name]
                    if old is None:
                        if path.exists():
                            path.unlink()
                            fsync_directory(path.parent)
                    else:
                        write_atomic(path, old, old_mode)
                except Exception:
                    failures.append(name)
            for directory in reversed(created):
                try:
                    directory.rmdir()
                    fsync_directory(directory.parent)
                except OSError:
                    pass
            transaction['state'] = 'rollback_incomplete' if failures else 'rolled_back'
            transaction['rollback_failures'] = failures
            try:
                journal()
            except Exception:
                pass
            if failures:
                raise RuntimeError('Rollback incomplete for %s. Original files are in %s' %
                                   (', '.join(failures), backup)) from None
            raise
    print('PILOT APPLICATION INSTALLED:', target)
    print('Backup:', backup)
    if stopped_collector:
        print('The managed collector was stopped for the upgrade; the pilot start step will reconnect it.')
    print('Configuration, SDK, queued captures, model weights and runtime selection were preserved.')
    return {'installed': True, 'changed': True, 'target': str(target), 'backup': str(backup),
            'collector_stopped': stopped_collector}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', default=str(TARGET))
    parser.add_argument('--spool', default=os.environ.get('MISSION_SPOOL', str(DEFAULT_SPOOL)))
    parser.add_argument('--check-installed', action='store_true')
    args = parser.parse_args(argv)
    result = install(Path(args.target), Path(args.spool), check_only=args.check_installed)
    return 3 if args.check_installed and not result['installed'] else 0


if __name__ == '__main__':
    os.umask(0o077)
    try:
        sys.exit(main())
    except Exception as error:
        raise SystemExit('Pilot installation stopped: ' + str(error))
