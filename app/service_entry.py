"""Fixed systemd entry point. Run with Python -I from the root-owned release."""
import argparse
import json
import os
from pathlib import Path
import pwd
import stat
import sys

ROOT = Path(__file__).resolve().parent
CONFIG = Path('/etc/project-gauge-ai/service.json')


def trusted_file(path, executable=False):
    path = Path(path)
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError('Trusted service path cannot traverse symbolic links')
    for ancestor in (path,) + tuple(path.parents):
        info = ancestor.stat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError('Privileged service inputs must be root-owned and not group/world-writable')
    if not path.is_file():
        raise ValueError('Trusted service file is missing')
    return path


def load_config(path=CONFIG):
    path = trusted_file(path)
    value = json.loads(path.read_text())
    if value.get('schema') != 'project-gauge-ai/unattended/1' or value.get('release') != str(ROOT):
        raise ValueError('Service configuration does not match this immutable release')
    if value.get('service_user') != 'spot':
        raise ValueError('This release supports the configured spot service account')
    trusted_file(ROOT / 'service_entry.py')
    trusted_file(ROOT / 'mission_inspection/unattended.py')
    trusted_file(value['application_config'])
    trusted_file(value['runtime_config'])
    return value


def private_directory(path, uid, gid, mode):
    path = Path(path)
    if path.is_symlink() or path.parent.resolve() != path.parent:
        raise ValueError('Private runtime directory cannot traverse symbolic links')
    if path.exists() and not path.is_dir():
        raise ValueError('Private runtime directory is not a directory')
    path.mkdir(parents=True, exist_ok=True)
    os.chown(path, uid, gid)
    os.chmod(path, mode)


def stage_credentials(config):
    if os.geteuid() != 0:
        raise ValueError('Only the fixed root setup helper may stage credentials')
    from mission_inspection.credentials import robot_credentials, write_private_json
    user = pwd.getpwnam(config['service_user'])
    value = robot_credentials(config['stored_robot_credentials'], owner_uid=0, expected_robot=config['robot'])
    private_directory('/run/project-gauge-ai', 0, user.pw_gid, 0o750)
    private_directory('/run/project-gauge-ai/requests', user.pw_uid, user.pw_gid, 0o700)
    target = Path(config['robot_credential_file'])
    if target != Path('/run/project-gauge-ai/robot.json'):
        raise ValueError('Unexpected runtime credential destination')
    write_private_json(target, value, user.pw_uid, user.pw_gid)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('stage-credentials', 'run', 'model', 'status'))
    parser.add_argument('--config', default=str(CONFIG))
    args = parser.parse_args(argv)
    config = load_config(Path(args.config))
    # Python -I excludes cwd/PYTHONPATH. Only the immutable release and its
    # checksum-verified bundled SDK are introduced to import resolution.
    sys.path[:0] = [str(ROOT), str(ROOT / '.sdk')]
    sys.dont_write_bytecode = True
    os.environ['PYTHONNOUSERSITE'] = '1'
    os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
    os.environ['PYTHONPATH'] = str(ROOT / '.sdk')
    if args.command == 'stage-credentials':
        stage_credentials(config)
        return 0
    if args.command == 'model':
        if os.geteuid() != 0:
            raise ValueError('The model unit requires its dedicated privileged supervisor')
        from mission_inspection.model_service import main as model_main
        return model_main(['start', '--unattended', '--data', config['model_state_root'],
                           '--runtime-config', config['runtime_config']])
    user = pwd.getpwnam(config['service_user'])
    if os.geteuid() != user.pw_uid:
        raise ValueError('Pipeline and status must run as the spot service account')
    from mission_inspection.store import Store
    from mission_inspection import unattended
    store = Store(config['spool'])
    if args.command == 'status':
        report = unattended.status(store, config)
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0 if report['armed_for_capture'] else 2
    return unattended.run(store, config)


if __name__ == '__main__':
    os.umask(0o077)
    try:
        raise SystemExit(main())
    except Exception as error:
        # No arbitrary exception bodies from a credential/auth API escape.
        print('UNATTENDED ENTRY STOPPED: ' + str(error), file=sys.stderr)
        raise SystemExit(1)
