"""Select a built runtime by immutable image ID while all model/worker locks are idle."""
import argparse
import contextlib
import fcntl
import hashlib
import importlib
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TARGET = Path('/data/home/spot/Spot_Autowalk_AI_v0.2.0')
LOCKS = ('model/background-launch.lock', 'model/background-supervisor.lock',
         'model/supervisor.lock', 'model/container-action.lock', 'worker.lock')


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


def read_record(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
        raise ValueError('Invalid runtime record: ' + str(path))
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError('Runtime record must be an object')
    return value


def load_model(target):
    relative = 'mission_inspection/model_service.py'
    expected = json.loads((ROOT.parent / 'PILOT_MANIFEST.json').read_text())['files'][relative]['after']
    if hashlib.sha256((target / relative).read_bytes()).hexdigest() != expected:
        raise ValueError('Install this package\'s runtime selection support first.')
    sys.path.insert(0, str(target))
    model = importlib.import_module('mission_inspection.model_service')
    if Path(model.__file__).resolve() != target / relative:
        raise ValueError('Imported application path does not match the selected target')
    return model


def restore_bytes(path, data):
    if data is None:
        if path.exists():
            path.unlink()
        directory = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    else:
        write_atomic(path, data, 0o600)


def select(target, spool, receipt_path, restore=False, model=None, docker=None):
    model = model or load_model(target)
    docker = docker or model.Docker()
    config = target / 'config' / 'model_runtime.json'
    backup = receipt_path.parent / 'selection_backup.json'
    with contextlib.ExitStack() as stack:
        for relative in LOCKS:
            lock_path = spool / relative
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            handle = stack.enter_context(lock_path.open('a+'))
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('Model or worker is active. Stop the managed services before changing runtime.') from None
        for name in (model.NAME, model.ORIGINAL):
            info = docker.inspect(name, missing_ok=True)
            if info is not None and (info.get('State', {}).get('Running') is not False or
                                     info.get('State', {}).get('Restarting')):
                raise RuntimeError('Model container is active; no runtime selection was changed: ' + name)
        if config.parent.is_symlink() or config.is_symlink():
            raise ValueError('Runtime config must not be a symlink')
        current = model.read_runtime_selection(config)
        if restore:
            saved = read_record(backup)
            if current != saved['selected']:
                raise ValueError('Runtime selection changed since this package selected it; preserved.')
            previous = saved['previous']
            if previous is None:
                config.unlink()
                directory = os.open(str(config.parent), os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            else:
                model.validate_runtime_image(docker, previous['image_id'])
                model.atomic_json(config, previous)
            print('Previous runtime selection restored. No model was started; the original image is preserved.')
            return
        receipt = read_record(receipt_path)
        if receipt.get('schema') != 'project-gauge-ai/runtime-build/1':
            raise ValueError('Unexpected runtime build receipt schema')
        image_id = receipt.get('image_id')
        model.validate_runtime_image(docker, image_id)
        selected = {'schema': model.RUNTIME_SCHEMA, 'image_id': image_id}
        if current == selected:
            print('This candidate runtime is already selected:', image_id)
            return
        previous = current
        if backup.exists():
            saved = read_record(backup)
            if current == saved.get('selected'):
                previous = saved['previous']
            elif current is not None:
                raise ValueError('Another runtime selection is present; it was preserved.')
        elif current is not None:
            raise ValueError('Another runtime selection is present; it was preserved.')
        config.parent.mkdir(parents=True, exist_ok=True)
        original_backup = backup.read_bytes() if backup.exists() else None
        original_config = config.read_bytes() if config.exists() else None
        try:
            model.atomic_json(backup, {'previous': previous, 'selected': selected})
            model.atomic_json(config, selected)
        except BaseException:
            failures = []
            for path, data in ((config, original_config), (backup, original_backup)):
                try:
                    restore_bytes(path, data)
                except Exception:
                    failures.append(str(path))
            if failures:
                raise RuntimeError('Selection write failed and restoration is incomplete: ' + ', '.join(failures)) from None
            raise
        print('Candidate runtime selected by immutable image ID:', image_id)
        print('GPU readiness and a real image still require TRY_ONE_IMAGE.sh.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', default=str(TARGET))
    parser.add_argument('--spool', default=os.environ.get('MISSION_SPOOL', str(Path.home() / 'autowalk-ai-data')))
    parser.add_argument('--receipt', default=str(ROOT / 'build-results/runtime_receipt.json'))
    parser.add_argument('--restore', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    try:
        select(Path(args.target).resolve(), Path(args.spool).resolve(), Path(args.receipt).resolve(), args.restore)
    except Exception as error:
        raise SystemExit('Runtime selection stopped: ' + str(error))
