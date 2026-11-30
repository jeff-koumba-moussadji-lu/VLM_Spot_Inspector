"""One-time privileged installation of fixed services and private robot credentials.

Run from a verified pilot kit with sudo. No SSH/sudo password is retained. Only
the robot password is persisted, after bounded authentication succeeds.
"""
import argparse
import contextlib
import fcntl
import getpass
import hashlib
import json
import os
from pathlib import Path
import platform
import pwd
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid

RELEASE = Path('/opt/project-gauge-ai/releases/0.7.0')
ETC = Path('/etc/project-gauge-ai')
MODEL_DATA = Path('/var/lib/project-gauge-ai')
UNIT_NAMES = ('project-gauge-model.service', 'project-gauge-pipeline.service',
              'project-gauge-model-recovery.timer')


@contextlib.contextmanager
def setup_lock():
    if os.geteuid() != 0:
        raise ValueError('One-time service installation requires sudo')
    fd = os.open('/run/project-gauge-ai-install.lock', os.O_CREAT | os.O_RDWR | os.O_NONBLOCK |
                 getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1 or info.st_mode & 0o077:
            raise ValueError('Invalid privileged setup lock')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another pilot service setup is already active') from None
        yield
    finally:
        os.close(fd)


def sha(path):
    value = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 ** 2), b''):
            value.update(block)
    return value.hexdigest()


def regular(path):
    path = Path(path).absolute()
    if path.resolve() != path or path.is_symlink() or not path.is_file():
        raise ValueError('Expected an ordinary file: ' + str(path))
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError('Expected a regular single-link input: ' + str(path))
    return path


def write(path, data, mode=0o644, uid=0, gid=0):
    path = Path(path)
    if path.is_symlink() or path.parent.resolve() != path.parent:
        raise ValueError('Installed output cannot traverse symbolic links')
    fd, temporary = tempfile.mkstemp(prefix='.install-', dir=str(path.parent))
    try:
        os.fchmod(fd, mode)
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


def directory(path, mode=0o755, uid=0, gid=0):
    path = Path(path)
    if path.is_symlink() or path.parent.resolve() != path.parent:
        raise ValueError('Service directory cannot traverse symbolic links: ' + str(path))
    path.mkdir(parents=True, exist_ok=True)
    if not path.is_dir():
        raise ValueError('Expected service directory')
    os.chown(path, uid, gid)
    os.chmod(path, mode)


def unit_documents(release=RELEASE):
    entry = str(release / 'service_entry.py')
    config = str(ETC / 'service.json')
    marker = '# Managed by Project Gauge pilot 0.7.0\n'
    model = marker + '''[Unit]
Description=Project Gauge owned Core I/O model supervisor
After=docker.service
Requires=docker.service
StartLimitIntervalSec=1800
StartLimitBurst=3

[Service]
Type=simple
User=root
Group=spot
UMask=0027
WorkingDirectory=%s
ExecStart=/usr/bin/python3 -I %s model
Restart=on-failure
RestartSec=60
TimeoutStopSec=90
KillMode=control-group
Environment=PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
StandardOutput=journal
StandardError=journal
LogRateLimitIntervalSec=30s
LogRateLimitBurst=300

[Install]
WantedBy=multi-user.target
''' % (release, entry)
    pipeline = marker + '''[Unit]
Description=Project Gauge automatic Autowalk capture reading and publication
Wants=network-online.target project-gauge-model.service
After=network-online.target project-gauge-model.service
StartLimitIntervalSec=0

[Service]
Type=simple
User=spot
Group=spot
UMask=0077
WorkingDirectory=%s
ExecStartPre=+/usr/bin/python3 -I %s stage-credentials --config %s
ExecStart=/usr/bin/python3 -I %s run --config %s
Restart=on-failure
RestartSec=30
WatchdogSec=120
NotifyAccess=main
TimeoutStopSec=90
KillMode=control-group
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
Environment=PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
StandardOutput=journal
StandardError=journal
LogRateLimitIntervalSec=30s
LogRateLimitBurst=300

[Install]
WantedBy=multi-user.target
''' % (release, entry, config, entry, config)
    timer = marker + '''[Unit]
Description=Project Gauge bounded model recovery retry

[Timer]
OnCalendar=*:0/5
Persistent=true
Unit=project-gauge-model.service
AccuracySec=10s

[Install]
WantedBy=timers.target
'''
    return dict(zip(UNIT_NAMES, (model, pipeline, timer)))


def verify_source(source):
    source = Path(source).absolute()
    if source.resolve() != source or not source.is_dir():
        raise ValueError('Pilot source must be an ordinary directory')
    inventory = json.loads(regular(source / 'PACKAGE_FILES.json').read_text())
    if inventory.get('schema') != 'project-gauge-ai/package/1' or not inventory.get('files'):
        raise ValueError('Pilot package inventory is missing')
    for name, expected in inventory['files'].items():
        part = Path(name)
        if part.is_absolute() or '..' in part.parts or part.as_posix() != name:
            raise ValueError('Invalid package inventory path')
        if sha(regular(source / name)) != expected:
            raise ValueError('Pilot package checksum mismatch: ' + name)
    return inventory


def install_release(source, inventory, release=RELEASE):
    """Copy checked bytes before importing any code with persistent privilege."""
    source, release = Path(source), Path(release)
    selected = {name: digest for name, digest in inventory['files'].items()
                if name.startswith(('mission_inspection/', 'sdk_wheels/')) or
                name in ('service_entry.py', 'INSTALL_BUNDLED_SDK.py')}
    if not {'service_entry.py', 'mission_inspection/unattended.py', 'INSTALL_BUNDLED_SDK.py'} <= set(selected):
        raise ValueError('Incomplete immutable service payload')
    if release == RELEASE:
        directory(Path('/opt/project-gauge-ai'))
    directory(release.parent)
    if release.exists():
        for name, expected in selected.items():
            path = regular(release / name)
            if sha(path) != expected or path.stat().st_uid != 0 or path.stat().st_mode & 0o022:
                raise ValueError('Existing immutable release differs; it was preserved: ' + name)
        if not (release / '.sdk').is_dir():
            raise ValueError('Existing immutable release lacks its bundled SDK')
        for path in release.rglob('*'):
            if path.is_symlink() or path.stat().st_uid != 0 or path.stat().st_mode & 0o022:
                raise ValueError('Immutable release ownership or permissions changed')
        return
    stage = Path(tempfile.mkdtemp(prefix='.pilot-0.7.0-', dir=str(release.parent)))
    try:
        for name, expected in selected.items():
            raw = regular(source / name).read_bytes()
            if hashlib.sha256(raw).hexdigest() != expected:
                raise ValueError('Pilot source changed during installation')
            path = stage / name
            path.parent.mkdir(parents=True, exist_ok=True)
            write(path, raw)
        # This installer verifies every vendor wheel before extraction, and does
        # not use pip, the network, the existing user .sdk, or user site-packages.
        subprocess.run(['/usr/bin/python3', '-I', str(stage / 'INSTALL_BUNDLED_SDK.py')], check=True,
                       cwd=str(stage), env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'PYTHONNOUSERSITE': '1'})
        for path in stage.rglob('*'):
            if path.is_symlink():
                raise ValueError('Bundled dependency extraction produced a symbolic link')
            os.chown(path, 0, 0)
            os.chmod(path, 0o755 if path.is_dir() else 0o644)
        os.chmod(stage, 0o755)
        os.rename(stage, release)
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def configure_robot(config, user, rotate=False, validator=None, password_getter=getpass.getpass):
    from mission_inspection.credentials import SCHEMA, robot_credentials, validate_robot, write_private_json
    validator = validator or validate_robot
    def checked(robot, username, password):
        try:
            serial = validator(robot, username, password)
            if not isinstance(serial, str) or not serial or len(serial) > 512:
                raise ValueError('Robot identity was not established')
            return serial
        except Exception as error:
            raise RuntimeError('Robot credential validation failed [%s]; saved credential was not changed' %
                               type(error).__name__) from None
    path = ETC / 'robot.json'
    if path.exists() and not rotate:
        value = robot_credentials(path, owner_uid=0, expected_robot=config['robot'])
        if value['username'] != config['username']:
            raise ValueError('Robot username changed; explicitly rotate the saved credential')
        serial = checked(value['robot'], value['username'], value['password'])
        if serial != value['robot_serial']:
            raise ValueError('Authenticated robot identity differs from the saved credential')
        print('Saved robot credential authenticated; no password prompt required.', flush=True)
        return serial
    secret = password_getter('Spot robot password for %s (saved locally, not logged): ' % config['username'])
    if not isinstance(secret, str) or not secret or any(c in secret for c in '\r\n\0'):
        raise ValueError('A nonempty single-line robot password is required')
    try:
        serial = checked(config['robot'], config['username'], secret)
        write_private_json(path, {'schema': SCHEMA, 'robot': config['robot'], 'username': config['username'],
                                 'password': secret, 'robot_serial': serial}, 0, 0)
    finally:
        secret = None
    print('Robot authentication and DAQ read succeeded; private credential saved.', flush=True)
    return serial


def command(args, check=True):
    return subprocess.run(args, check=check, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, timeout=120)


def as_user(args, account, **kwargs):
    def demote():
        os.initgroups(account.pw_name, account.pw_gid)
        os.setgid(account.pw_gid)
        os.setuid(account.pw_uid)
    return subprocess.run(args, preexec_fn=demote,
                          env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'HOME': account.pw_dir,
                               'PYTHONNOUSERSITE': '1', 'PYTHONDONTWRITEBYTECODE': '1'}, **kwargs)


def reuse_running(local, application, spool, account, active, rotate=False):
    """A healthy identical installation can be rechecked without prompts/stops."""
    if not active:
        return None
    if rotate:
        raise ValueError('Stop the managed pipeline/model/recovery timer before rotating credentials')
    config_path = regular(ETC / 'service.json')
    if config_path.stat().st_uid != 0 or config_path.stat().st_mode & 0o022:
        raise ValueError('Installed service configuration is not protected')
    config = json.loads(config_path.read_text())
    if config.get('release') != str(RELEASE) or config.get('spool') != str(spool):
        raise ValueError('A different service installation is active; stop it before reconfiguration')
    saved = json.loads(regular(ETC / 'application.json').read_text())
    for key in ('source', 'robot', 'username', 'epoch', 'legacy_root', 'strategy', 'interval', 'timeout'):
        if saved.get(key) != local.get(key):
            raise ValueError('Active pilot configuration changed; stop it before reconfiguration: ' + key)
    if regular(application / 'config/model_runtime.json').read_bytes() != regular(ETC / 'model_runtime.json').read_bytes():
        raise ValueError('Selected model runtime changed; stop services before reconfiguration')
    if local.get('bindings'):
        bindings = Path(local['bindings']).expanduser()
        if not bindings.is_absolute():
            bindings = application / 'config' / bindings
        if regular(bindings).read_bytes() != regular(ETC / 'bindings.json').read_bytes():
            raise ValueError('Reader bindings changed; stop services before reconfiguration')
    for name, contents in unit_documents().items():
        if regular(Path('/etc/systemd/system') / name).read_text() != contents:
            raise ValueError('Managed unit configuration changed; stop services before reconfiguration')
    result = as_user(['/usr/bin/python3', '-I', str(RELEASE / 'service_entry.py'), 'status'], account,
                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=25)
    if result.stdout:
        print(result.stdout, end='')
    if result.returncode == 0 and set(active) == set(UNIT_NAMES):
        print('ALREADY ARMED: identical protected installation reused; no credential prompt or restart.', flush=True)
        return 0
    print('Managed services already exist but are not fully armed. Inspect PILOT_STATUS.sh; no running service was replaced.', flush=True)
    return 2


def install(args):
    if os.geteuid() != 0 or platform.system() != 'Linux' or platform.machine() not in ('arm64', 'aarch64'):
        raise ValueError('Run this one-time installer with sudo on ARM64 Core I/O')
    if args.user != 'spot':
        raise ValueError('This pilot uses the existing spot service account')
    account = pwd.getpwnam(args.user)
    source = Path(args.source).absolute()
    application = Path(args.application).absolute()
    spool = Path(args.spool).absolute()
    inventory = verify_source(source)
    local = json.loads(regular(application / 'config/local.json').read_text())
    if local.get('source') != 'daq' or not local.get('robot') or not local.get('epoch'):
        raise ValueError('Existing configured robot DAQ application is required')
    # Copy only explicitly nonsecret runtime settings. Historical local config
    # additions must not accidentally become readable service configuration.
    local = {key: local[key] for key in ('source', 'robot', 'username', 'epoch', 'legacy_root',
             'bindings', 'strategy', 'interval', 'timeout') if key in local}
    local = dict(local, reader='auto', publish_daq=True, discover_daq_files=True,
                 model_state_root=str(MODEL_DATA), orbit_required=False)
    local['username'] = local.get('username') or input('Spot robot username [spotadmin]: ').strip() or 'spotadmin'
    if spool.resolve() != spool or not spool.is_dir() or spool.stat().st_uid != account.pw_uid:
        raise ValueError('Existing inspection spool must be an ordinary directory owned by spot')
    active = [unit for unit in UNIT_NAMES if
              command(['systemctl', 'is-active', '--quiet', unit], check=False).returncode == 0]
    install_release(source, inventory)
    reused = reuse_running(local, application, spool, account, active, args.rotate_credentials)
    if reused is not None:
        return reused
    for name, contents in unit_documents().items():
        target = Path('/etc/systemd/system') / name
        if target.exists() and not regular(target).read_text().startswith('# Managed by Project Gauge pilot '):
            raise ValueError('An unrelated service file already uses this name; it was preserved: ' + name)
    # Never import user-writable application/SDK/legacy directories as root.
    sys.path[:0] = [str(RELEASE), str(RELEASE / '.sdk')]
    sys.dont_write_bytecode = True
    from mission_inspection.model_service import DirectDocker, import_stopped_receipt, validate_runtime_image
    runtime_bytes = regular(application / 'config/model_runtime.json').read_bytes()
    runtime = json.loads(runtime_bytes)
    if set(runtime) != {'schema', 'image_id'} or runtime.get('schema') != 'project-gauge-ai/model-runtime/1':
        raise ValueError('Unsupported model runtime selection')
    validate_runtime_image(DirectDocker(), runtime['image_id'])
    directory(ETC, 0o755)
    directory(MODEL_DATA, 0o750, 0, account.pw_gid)
    directory(MODEL_DATA / 'model', 0o750, 0, account.pw_gid)
    serial = configure_robot(local, account, rotate=args.rotate_credentials)
    if local.get('bindings'):
        bindings = Path(local['bindings']).expanduser()
        if not bindings.is_absolute():
            bindings = application / 'config' / bindings
        binding_bytes = regular(bindings).read_bytes()
        document = json.loads(binding_bytes)
        if not isinstance(document, dict) or not isinstance(document.get('bindings'), list):
            raise ValueError('Bindings must contain a list')
        write(ETC / 'bindings.json', binding_bytes)
        local['bindings'] = str(ETC / 'bindings.json')
    write(ETC / 'application.json', (json.dumps(local, indent=2) + '\n').encode())
    write(ETC / 'model_runtime.json', runtime_bytes)
    config = {'schema': 'project-gauge-ai/unattended/1', 'release': str(RELEASE), 'service_user': 'spot',
              'service_uid': account.pw_uid,
              'credential_revision': uuid.uuid4().hex,
              'spool': str(spool), 'application_config': str(ETC / 'application.json'),
              'runtime_config': str(ETC / 'model_runtime.json'), 'model_state_root': str(MODEL_DATA),
              'robot': local['robot'], 'robot_username': local['username'], 'robot_serial': serial,
              'stored_robot_credentials': str(ETC / 'robot.json'),
              'robot_credential_file': '/run/project-gauge-ai/robot.json'}
    write(ETC / 'service.json', (json.dumps(config, indent=2) + '\n').encode())
    import_stopped_receipt(spool, MODEL_DATA, docker=DirectDocker())
    for name, contents in unit_documents().items():
        target = Path('/etc/systemd/system') / name
        write(target, contents.encode())
    command(['systemctl', 'daemon-reload'])
    command(['systemctl', 'enable'] + list(UNIT_NAMES))
    print('Installed automatic boot services. No SSH or sudo password was stored.', flush=True)
    print('Robot credential: root-only /etc/project-gauge-ai/robot.json; runtime copy: spot-only /run/project-gauge-ai/robot.json.', flush=True)
    if args.enable_now:
        command(['systemctl', 'start', 'project-gauge-model.service', 'project-gauge-pipeline.service',
                 'project-gauge-model-recovery.timer'])
        deadline = time.monotonic() + args.readiness_timeout
        while time.monotonic() < deadline:
            result = as_user(['/usr/bin/python3', '-I', str(RELEASE / 'service_entry.py'), 'status'], account,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=25)
            if result.returncode == 0:
                print(result.stdout, end='')
                print('ARMED: existing Autowalk captures will be processed automatically. Real mission qualification remains required.', flush=True)
                return 0
            print('Waiting for live capture, model and publication readiness; services remain enabled.', flush=True)
            time.sleep(5)
        print('Services are enabled, but live readiness is not yet established. Run PILOT_STATUS.sh; no successful pilot is implied.', flush=True)
        return 2
    print('Start with PILOT_START.sh, or the services will start at the next boot.', flush=True)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', default=str(Path(__file__).resolve().parent))
    parser.add_argument('--application', default='/data/home/spot/Spot_Autowalk_AI_v0.2.0')
    parser.add_argument('--spool', default='/data/home/spot/autowalk-ai-data')
    parser.add_argument('--user', default='spot')
    parser.add_argument('--rotate-credentials', action='store_true')
    parser.add_argument('--enable-now', action='store_true')
    parser.add_argument('--readiness-timeout', type=int, default=360)
    args = parser.parse_args(argv)
    if not 30 <= args.readiness_timeout <= 600:
        parser.error('Readiness timeout must be 30..600 seconds')
    with setup_lock():
        return install(args)


if __name__ == '__main__':
    os.umask(0o077)
    try:
        raise SystemExit(main())
    except (Exception, KeyboardInterrupt) as error:
        print('UNATTENDED SETUP STOPPED: ' + str(error), file=sys.stderr)
        raise SystemExit(1)
