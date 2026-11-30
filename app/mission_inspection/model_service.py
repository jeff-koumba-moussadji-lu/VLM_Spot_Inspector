"""Foreground supervisor for the existing CORE I/O model image and weights.

Only the uniquely labelled gauge-autowalk-model-v2 container is managed. An
existing inspection-vlm container must be stopped. If it is absent, the verified
local ARM64 image and existing GGUF files are used with read-only mounts. No
image/model is downloaded, and no robot/BD service is stopped. One-second memory
polling is a best-effort host guard, not a hard RAM/GPU reservation or certification
during robot motion.
"""
import argparse
import contextlib
import fcntl
import json
import os
import platform
import pwd
import re
import shutil
import signal
import socket
import stat
import struct
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

from .util import atomic_json, clean_error, lock, memory, read_json, utcnow
from .util import encode

NAME = 'gauge-autowalk-model-v2'
ORIGINAL = 'inspection-vlm'
IMAGE_FALLBACK = 'inspection-qwen:xavier-r35.4.1-coreio2'
RUNTIME_SCHEMA = 'project-gauge-ai/model-runtime/1'
RUNTIME_CONFIG_PATH = Path(__file__).resolve().parents[1] / 'config' / 'model_runtime.json'
RUNTIME_LABELS = {
    'org.project-gauge.autowalk-runtime.version': '0.3.4',
    'org.project-gauge.autowalk-runtime.commit': '1f5accb8d0056e6099cd5b772b1cb787dd590a13',
    'org.project-gauge.autowalk-runtime.flash-attention': 'true',
}
WEIGHTS_FALLBACK = '/data/inspection/models'
WEIGHT_FILES = ('Qwen3VL-8B-Instruct-Q4_K_M.gguf', 'mmproj-Qwen3VL-8B-Instruct-Q8_0.gguf')
OWNER_KEY = 'org.project-gauge.autowalk-model-v2'
SERVER = '/opt/llama.cpp/build/bin/llama-server'
MIN_AVAILABLE = 1536 * 1024 ** 2
MIN_MODEL_DISK_FREE = 1024 ** 3
EXPECTED_SLOTS = 1
EXPECTED_CONTEXT = 2048
MODEL_ARGS = [
    '--model', '/models/Qwen3VL-8B-Instruct-Q4_K_M.gguf',
    '--mmproj', '/models/mmproj-Qwen3VL-8B-Instruct-Q8_0.gguf',
    '--alias', 'qwen3-vl:8b', '--host', '127.0.0.1', '--port', '8080',
    # Build 1f5accb rewrites parallel=1 + kv_unified=false to four slots in
    # server.cpp after argument parsing. Explicit unified KV avoids that rule.
    '--parallel', '1', '--kv-unified', '--no-cont-batching', '--ctx-size', '2048',
    '--n-gpu-layers', '99', '--batch-size', '128', '--ubatch-size', '64',
    '--image-max-tokens', '1024', '--threads', '2', '--flash-attn', 'auto',
    '--slots', '--jinja',
]
FOREGROUND_KIND = 'unattended_foreground'
FOREGROUND_FRESHNESS = 15
MEMORY_LOG_LIMIT = 2 * 1024 ** 2
RESTART_REQUEST = Path('/run/project-gauge-ai/requests/model-restart.json')
SERVICE_ENTRY = Path('/opt/project-gauge-ai/releases/0.7.0/service_entry.py')


class Docker:
    """All Docker calls use the already-authorized sudo ticket, never a shell."""
    def call(self, *args, timeout=30, check=True):
        result = subprocess.run(['sudo', '-n', 'docker'] + list(args),
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                universal_newlines=True, errors='replace', timeout=timeout)
        if check and result.returncode:
            raise RuntimeError('Docker %s failed: %s' % (' '.join(args[:2]), clean_error(result.stdout)))
        return result

    def inspect(self, target, missing_ok=False):
        result = self.call('inspect', '--type', 'container', target, timeout=10, check=False)
        if result.returncode:
            if missing_ok and re.search(r'No such (object|container)', result.stdout, re.I):
                return None
            raise RuntimeError('Cannot inspect container %s: %s' % (target, clean_error(result.stdout)))
        rows = json.loads(result.stdout)
        if not isinstance(rows, list) or len(rows) != 1:
            raise RuntimeError('Unexpected Docker inspection response')
        return rows[0]

    def renew(self):
        result = subprocess.run(['sudo', '-n', '-v'], stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, timeout=8)
        if result.returncode:
            raise RuntimeError('Docker authorization refresh failed')


class DirectDocker(Docker):
    """Root systemd model unit only; never retain or request a sudo password."""
    def __init__(self):
        self._root()

    @staticmethod
    def _root():
        if os.geteuid() != 0:
            raise RuntimeError('Direct model management requires the installed root service')

    def call(self, *args, timeout=30, check=True):
        self._root()
        # The executable, local socket and environment are fixed; DOCKER_HOST,
        # alternate contexts and caller PATH cannot redirect privileged calls.
        result = subprocess.run(['/usr/bin/docker', '--host', 'unix:///var/run/docker.sock'] + list(args),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, universal_newlines=True,
                                errors='replace', timeout=timeout,
                                env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'HOME': '/root'})
        if check and result.returncode:
            raise RuntimeError('Docker %s failed: %s' % (' '.join(args[:2]), clean_error(result.stdout)))
        return result

    def renew(self):
        self._root()  # systemd owns the privilege; there is no expiring sudo ticket.


def _proc_identity(pid):
    """Return a process start identity, never a PID-only liveness assertion."""
    if type(pid) is not int or pid <= 1:
        return None
    try:
        folder = Path('/proc') / str(pid)
        fields = (folder / 'stat').read_text().rsplit(')', 1)[1].split()
        if fields[0] == 'Z':
            return None
        status = (folder / 'status').read_text()
        uid = next(line.split()[1:] for line in status.splitlines() if line.startswith('Uid:'))
        return {'pid': pid, 'start_ticks': int(fields[19]),
                'uid': int(uid[0]), 'effective_uid': int(uid[1]),
                'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                'arguments': (folder / 'cmdline').read_bytes().split(b'\0')}
    except (OSError, ValueError, IndexError, StopIteration):
        return None


def controller_record(service_id):
    if not isinstance(service_id, str) or not re.fullmatch(r'[0-9a-f]{32}', service_id):
        raise ValueError('Foreground model service ID must be a 32-character hexadecimal ID')
    observed = _proc_identity(os.getpid())
    if observed is None or observed['uid'] != 0 or observed['effective_uid'] != 0:
        raise RuntimeError('Root foreground process identity could not be established')
    result = {key: observed[key] for key in ('pid', 'start_ticks', 'boot_id')}
    result['service_id'] = service_id
    return result


def foreground_owned(record):
    if not isinstance(record, dict):
        return False
    owner = record.get('controller')
    if record.get('controller_kind') != FOREGROUND_KIND or not isinstance(owner, dict):
        return False
    service_id = owner.get('service_id')
    if not isinstance(service_id, str) or not re.fullmatch(r'[0-9a-f]{32}', service_id):
        return False
    observed = _proc_identity(owner.get('pid'))
    if observed is None:
        return False
    return (observed['uid'] == 0 and observed['effective_uid'] == 0 and
            all(observed[key] == owner.get(key) for key in ('pid', 'start_ticks', 'boot_id')) and
            model_process_arguments(observed['arguments']))


def model_process_arguments(arguments):
    args = [value for value in arguments if value]
    if b'mission_inspection.model_service' in args and b'--unattended' in args:
        return True
    # The isolated root entrypoint invokes main in-process, so its argv does not
    # contain model_service or --unattended. Accept only the installed fixed
    # root-owned entrypoint's model command, never an arbitrary script suffix.
    if (len(args) != 4 or args[0] not in (b'/usr/bin/python3', b'/usr/bin/python3.8') or
            args[1] != b'-I' or args[2] != os.fsencode(SERVICE_ENTRY) or args[3] != b'model'):
        return False
    try:
        if SERVICE_ENTRY.resolve() != SERVICE_ENTRY:
            return False
        info = SERVICE_ENTRY.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            return False
        for parent in SERVICE_ENTRY.parents:
            info = parent.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                return False
        return True
    except OSError:
        return False


def write_model_state(path, record, group_readable=False):
    """Publish root state with final group/mode already set before rename."""
    path = Path(path)
    if not group_readable:
        atomic_json(path, record)
        return
    data = (encode(record) + '\n').encode('utf-8')
    fd, name = tempfile.mkstemp(prefix='.model-state-', dir=str(path.parent))
    temporary = Path(name)
    try:
        with os.fdopen(fd, 'wb') as stream:
            os.fchown(stream.fileno(), -1, path.parent.stat().st_gid)
            os.fchmod(stream.fileno(), 0o640)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(str(temporary), str(path))
        directory = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if temporary.exists():
            temporary.unlink()


def controller_gone(owner):
    """Distinguish dead/reused identity from inaccessible or merely unowned PID."""
    if (not isinstance(owner, dict) or type(owner.get('pid')) is not int or owner['pid'] <= 1 or
            type(owner.get('start_ticks')) is not int or owner['start_ticks'] < 0 or
            not isinstance(owner.get('boot_id'), str) or
            not re.fullmatch(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', owner['boot_id'])):
        return False
    try:
        current_boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        if not current_boot:
            return False
        if current_boot != owner['boot_id']:
            return True
        observed = _proc_identity(owner['pid'])
        if observed is not None:
            return observed['start_ticks'] != owner['start_ticks']
        return not (Path('/proc') / str(owner['pid'])).exists()
    except OSError:
        return False


def _trusted_record(path):
    """Only use private root-owned state for privileged orphan recovery."""
    path = Path(path)
    for parent in (path.parent, path.parent.parent):
        info = parent.lstat()
        if (parent.is_symlink() or not stat.S_ISDIR(info.st_mode) or
                info.st_uid != 0 or info.st_mode & 0o022):
            raise RuntimeError('Unattended model state directory must be root-owned and not writable by others')
    info = path.lstat()
    if (path.is_symlink() or not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or
            info.st_mode & 0o022 or info.st_size > 128 * 1024):
        raise RuntimeError('Unattended model state must be a private root-owned ordinary file')
    return read_json(path)


def protected_directory(path):
    path = Path(path).absolute()
    info = path.lstat()
    if (path.resolve() != path or not stat.S_ISDIR(info.st_mode) or
            info.st_uid != 0 or info.st_mode & 0o022):
        raise RuntimeError('Unattended model directory must be root-owned and not writable by others')
    return path


def import_stopped_receipt(old_data, new_data, docker=None):
    """One-time setup migration: verify a stopped helper, copy minimal ownership.

    No container is stopped or deleted here. A subsequent foreground supervisor
    may retire this exact stopped ID. Existing root-owned receipts are preserved.
    """
    DirectDocker._root()
    docker = docker or DirectDocker()
    root = protected_directory(new_data)
    model = protected_directory(root / 'model')
    destination = model / 'state.json'
    with lock(model / 'supervisor.lock'), action_lock(model):
        current = docker.inspect(NAME, missing_ok=True)
        if current is not None and (current.get('State', {}).get('Running') is not False or
                                    current.get('State', {}).get('Restarting')):
            raise RuntimeError('Stop the prior managed model before installing unattended ownership; no container was stopped')
        if destination.exists() or destination.is_symlink():
            existing = _trusted_record(destination)
            if current is not None and not owned(current, existing):
                raise RuntimeError('Existing root ownership does not match the stopped model; receipt preserved')
            return {'imported': False, 'existing_receipt_preserved': True,
                    'container_present': current is not None}
        if current is None:
            return {'imported': False, 'container_present': False}
        source = Path(old_data).absolute() / 'model/state.json'
        try:
            info = source.lstat()
            if (source.resolve() != source or not stat.S_ISREG(info.st_mode) or
                    source.is_symlink() or info.st_size > 128 * 1024):
                raise ValueError('unsafe prior receipt')
            old = read_json(source)
        except (OSError, ValueError):
            raise RuntimeError('Stopped named model has no usable prior ownership receipt; no container was changed') from None
        if not isinstance(old, dict) or not owned(current, old):
            raise RuntimeError('Prior receipt does not prove ownership of the exact stopped model')
        migrated = {'name': NAME, 'run_id': old['run_id'], 'container_id': current['Id'],
                    'state': 'stopped', 'stop_confirmed': True,
                    'ownership_migrated_at': utcnow(), 'ownership_basis': 'live_exact_stopped_container_readback',
                    'prior_receipt_path': str(source)}
        write_model_state(destination, migrated, group_readable=True)
        return {'imported': True, 'container_present': True, 'container_id': current['Id'],
                'run_id': migrated['run_id']}


def foreground_readiness(data, service_id=None, now=None, getter=None, require_idle=False):
    """Read-only service proof for the app; root receipt + live process + HTTP."""
    getter = getter or http_json
    try:
        path = Path(data) / 'model/state.json'
        record = _trusted_record(path)
        if not foreground_owned(record) or record.get('state') != 'ready':
            return False
        if service_id is not None and record['controller'].get('service_id') != service_id:
            return False
        stamp = record.get('last_check_at_epoch')
        current = time.time() if now is None else now
        if type(stamp) not in (int, float) or not 0 <= current - stamp <= FOREGROUND_FRESHNESS:
            return False
        if (record.get('runtime_profile_verified') is not True or
                record.get('gpu_layer_offload_verified') is not True or
                (record.get('attention_evidence') or {}).get('verified') is not True):
            return False
        health, slots = getter('/health'), getter('/slots')
        if (not isinstance(health, dict) or health.get('status') != 'ok' or
                not slot_profile(slots)['verified'] or
                type(slots[0].get('is_processing')) is not bool or
                (require_idle and not idle_slots(slots))):
            return False
        after = _trusted_record(path)
        return (after.get('run_id') == record.get('run_id') and
                after.get('controller') == record.get('controller') and
                after.get('state') == 'ready' and foreground_owned(after))
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return False


def restart_request(path, run_id, service_uid=None):
    """Read one narrowly scoped app request; no command/path is accepted in it."""
    path = Path(path)
    try:
        expected_uid = pwd.getpwnam('spot').pw_uid if service_uid is None else service_uid
        parent, grandparent = path.parent.lstat(), path.parent.parent.lstat()
        if (path.parent.is_symlink() or path.parent.parent.is_symlink() or
                not stat.S_ISDIR(parent.st_mode) or parent.st_uid != expected_uid or
                parent.st_mode & 0o077 or not stat.S_ISDIR(grandparent.st_mode) or
                grandparent.st_uid != 0 or grandparent.st_mode & 0o022):
            raise RuntimeError('Invalid unattended restart-request directory')
        fd = os.open(str(path), os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0))
    except FileNotFoundError:
        return None
    try:
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != expected_uid or
                    info.st_mode & 0o077 or info.st_size > 4096):
                raise RuntimeError('Restart request must be a private service-user file')
            data = stream.read(4097)
        if len(data) > 4096:
            raise ValueError('Restart request exceeds its size limit')
        record = json.loads(data)
        if (not isinstance(record, dict) or set(record) != {
                'schema', 'model_run_id', 'request_id', 'reason_class'} or
                record.get('schema') != 'project-gauge-ai/model-restart/1' or
                not re.fullmatch(r'[0-9a-f]{32}', str(record.get('request_id', ''))) or
                record.get('reason_class') not in ('worker_halt', 'stale_worker')):
            raise ValueError('Unsupported model restart request')
        if record.get('model_run_id') != run_id:
            return None
        return record
    except (UnicodeError, ValueError):
        raise RuntimeError('Invalid model restart request; no request command was executed') from None


def port_free():
    # Binding catches listeners on both localhost and all-addresses. Closing the
    # socket leaves a small race, addressed by requiring our container to stay up.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(('127.0.0.1', 8080))
        except OSError as error:
            raise RuntimeError('Port 8080 is occupied; no existing listener was stopped') from error


def http_json(path):
    http = build_opener(ProxyHandler({}))
    with http.open('http://127.0.0.1:8080' + path, timeout=3) as response:
        return json.load(response)


def idle_slots(slots):
    return (isinstance(slots, list) and bool(slots) and
            all(isinstance(slot, dict) and slot.get('is_processing') is False for slot in slots))


def slot_profile(slots):
    """Verify the observed server profile, independently of its requested flags."""
    count = len(slots) if isinstance(slots, list) else None
    contexts = [s.get('n_ctx') if isinstance(s, dict) else None for s in slots] if isinstance(slots, list) else []
    verified = (count == EXPECTED_SLOTS and len(contexts) == 1 and
                type(contexts[0]) is int and contexts[0] == EXPECTED_CONTEXT)
    return {'verified': verified, 'expected_slot_count': EXPECTED_SLOTS,
            'expected_context_per_slot': EXPECTED_CONTEXT,
            'actual_slot_count': count, 'actual_contexts': contexts}


def gpu_proof(log):
    matches = re.findall(r'offloaded\s+(\d+)\s*/\s*(\d+)\s+layers\s+to\s+GPU', log, re.I)
    return bool(matches and int(matches[-1][0]) > 0)


def attention_evidence(log):
    """Read the current server startup's separate LLM and vision decisions.

    In build 1f5accb, CLIP's auto mode probes backend support during warmup and
    disables flash attention when unsupported. Requesting auto is not evidence
    that the device actually enabled it.
    """
    backends = re.findall(r'CLIP using ([A-Za-z0-9_:-]+) backend', log)
    vision_modes = re.findall(r'\bwarmup:\s+flash attention is (enabled|disabled)\b', log)
    llm_modes = re.findall(r'llama_context:\s+flash_attn\s*=\s*(enabled|disabled|auto)\b', log)
    backend = backends[-1] if backends else None
    vision = vision_modes[-1] if vision_modes else 'unknown'
    cuda = bool(backend and re.fullmatch(r'CUDA[0-9]*', backend))
    return {'requested_mode': 'auto', 'vision_backend': backend,
            'vision_flash_attention': vision,
            'llm_flash_attention': llm_modes[-1] if llm_modes else 'unknown',
            'vision_cuda_verified': cuda,
            'vision_flash_attention_verified': vision == 'enabled',
            'verified': cuda and vision == 'enabled',
            'basis': 'current_container_startup_log',
            'memory_reduction_measured': False}


def inspect_local_image(docker, image_reference):
    result = docker.call('image', 'inspect', image_reference, timeout=15)
    try:
        images = json.loads(result.stdout)
    except (TypeError, ValueError):
        raise RuntimeError('Local Docker image inspection returned invalid JSON') from None
    if not isinstance(images, list) or len(images) != 1 or not isinstance(images[0], dict):
        raise RuntimeError('Expected one installed local Qwen image')
    image = images[0]
    image_id = image.get('Id', '')
    if not isinstance(image_id, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', image_id):
        raise RuntimeError('Local Qwen image lacks a valid immutable image ID')
    if image.get('Os') != 'linux' or image.get('Architecture') != 'arm64':
        raise RuntimeError('Local Qwen image must report linux/arm64 in Docker image inspection')
    return image


def validate_runtime_image(docker, image_id):
    """Validate an explicit local selection; labels do not replace live readiness."""
    if not isinstance(image_id, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', image_id):
        raise RuntimeError('Selected model runtime requires a complete immutable sha256 image ID')
    image = inspect_local_image(docker, image_id)
    if image['Id'] != image_id:
        raise RuntimeError('Selected model runtime image ID does not match Docker inspection')
    config = image.get('Config')
    labels = config.get('Labels') if isinstance(config, dict) else None
    if not isinstance(labels, dict) or any(labels.get(key) != value for key, value in RUNTIME_LABELS.items()):
        raise RuntimeError('Selected model runtime lacks the required version, commit, or flash-attention labels')
    # Callers selecting the runtime need only this validated identity. Do not
    # propagate arbitrary image environment variables or unrelated labels.
    return {'Id': image['Id'], 'Os': 'linux', 'Architecture': 'arm64',
            'Config': {'Labels': dict(RUNTIME_LABELS)}}


def read_runtime_selection(config_path=None, docker=None):
    """Read one small app-local selection; a broken selection never falls back."""
    path = Path(config_path) if config_path is not None else RUNTIME_CONFIG_PATH
    if path.is_symlink() or path.parent.is_symlink():
        raise RuntimeError('Model runtime selection must be an ordinary file in its config directory')
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        raise RuntimeError('Model runtime selection is unreadable') from None
    if not stat.S_ISREG(info.st_mode) or info.st_size > 8192:
        raise RuntimeError('Model runtime selection must be a regular JSON file no larger than 8 KiB')
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError('not a regular file')
            raw = stream.read(8193)
        if len(raw) > 8192:
            raise ValueError('selection too large')
        selection = json.loads(raw)
    except (OSError, ValueError, UnicodeError):
        raise RuntimeError('Model runtime selection is unreadable or invalid JSON') from None
    if not isinstance(selection, dict) or set(selection) != {'schema', 'image_id'} or \
            selection.get('schema') != RUNTIME_SCHEMA:
        raise RuntimeError('Model runtime selection requires the supported schema and image_id only')
    image_id = selection.get('image_id')
    if not isinstance(image_id, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', image_id):
        raise RuntimeError('Model runtime selection requires a complete immutable sha256 image ID')
    if docker is not None:
        validate_runtime_image(docker, image_id)
    return selection


def local_model_source(docker, image_reference=None):
    """Resolve installed artifacts without pulling an image or loading weights.

    Header and access checks are structural checks, not a full model checksum or
    a guarantee that CUDA will load it. Actual startup still requires live GPU
    offload and healthy, idle server slots before readiness is reported.
    """
    weights = Path(WEIGHTS_FALLBACK).resolve(strict=True)
    if not weights.is_dir() or ',' in str(weights):
        raise RuntimeError('Existing model directory is invalid: ' + str(weights))
    files = []
    for filename in WEIGHT_FILES:
        path = weights / filename
        try:
            info = path.stat()
            if path.resolve(strict=True).parent != weights or not stat.S_ISREG(info.st_mode):
                raise ValueError('not a regular file inside the model directory')
            if info.st_size <= 24 or not os.access(str(path), os.R_OK):
                raise ValueError('empty, truncated, or unreadable by the current user')
            with path.open('rb') as stream:
                header = stream.read(8)
            if len(header) != 8 or header[:4] != b'GGUF':
                raise ValueError('GGUF magic header is missing')
            version = struct.unpack('<I', header[4:])[0]
            if version not in (2, 3):
                raise ValueError('unsupported GGUF version')
        except (OSError, ValueError) as error:
            raise RuntimeError('Cannot use existing weight %s: %s' % (filename, clean_error(error))) from None
        files.append({'filename': filename, 'size_bytes': info.st_size,
                      'gguf_version': version, 'validation': 'readable_regular_file_and_header'})
    selected = image_reference is not None
    image = validate_runtime_image(docker, image_reference) if selected else inspect_local_image(docker, IMAGE_FALLBACK)
    source = {'model_source': 'selected_local_image_and_weights' if selected else 'local_image_and_weights',
            'original_container_id': None, 'image_id': image['Id'],
            'weights_directory': str(weights), 'weights_validation': files,
            'container_uid': os.getuid(), 'container_gid': os.getgid(),
            'supplementary_groups': sorted(set(os.getgroups()))}
    if selected:
        source['runtime_selection'] = {'schema': RUNTIME_SCHEMA, 'image_id': image['Id']}
        source['runtime_image_labels'] = dict(RUNTIME_LABELS)
    else:
        source['local_image_tag'] = IMAGE_FALLBACK
    return source


def fallback_create_args(source, run_id):
    args = ['create', '--name', NAME, '--label', OWNER_KEY + '=' + run_id,
            '--pull', 'never', '--network', 'host', '--runtime', 'nvidia', '--init',
            '--restart', 'no', '--no-healthcheck', '--log-driver', 'json-file',
            '--log-opt', 'max-size=10m', '--log-opt', 'max-file=3',
            '--user', '%s:%s' % (source['container_uid'], source['container_gid']),
            '--mount', 'type=bind,src=' + source['weights_directory'] + ',dst=/models,readonly',
            '--env', 'NVIDIA_VISIBLE_DEVICES=all',
            '--env', 'NVIDIA_DRIVER_CAPABILITIES=compute,utility', '--entrypoint', SERVER]
    for group in source['supplementary_groups']:
        args += ['--group-add', str(group)]
    return args + [source['image_id']] + MODEL_ARGS


def create_args(original, run_id, docker=None, source_receipt=None, selected_image_id=None):
    """Reuse only the immutable image ID, read-only volumes and GPU settings."""
    if original is None:
        if docker is None:
            raise RuntimeError('Missing original container; a Docker client is required to verify installed artifacts')
        source = local_model_source(docker, image_reference=selected_image_id)
        if source_receipt is not None:
            source_receipt.update(source)
        return fallback_create_args(source, run_id)
    if original.get('State', {}).get('Running') is not False or original.get('State', {}).get('Restarting'):
        raise RuntimeError('inspection-vlm must already be stopped. No existing model was stopped.')
    if not re.fullmatch(r'[0-9a-f]{64}', original.get('Id', '')):
        raise RuntimeError('Original immutable Docker container ID is unavailable')
    if original.get('HostConfig', {}).get('Runtime') != 'nvidia':
        raise RuntimeError('Original model does not use the expected NVIDIA runtime')
    image_id = original.get('Image', '')
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', image_id):
        raise RuntimeError('Original immutable Docker image ID is unavailable')
    if not any(mount.get('Destination') == '/models' for mount in original.get('Mounts', [])):
        raise RuntimeError('Original container has no /models mount for the existing weights')
    if selected_image_id is not None:
        if docker is None:
            raise RuntimeError('A Docker client is required to verify the selected model runtime')
        image_id = validate_runtime_image(docker, selected_image_id)['Id']
    cfg = original.get('Config') or {}
    user = cfg.get('User') or '%s:%s' % (os.getuid(), os.getgid())
    env = dict(item.split('=', 1) for item in cfg.get('Env', []) if '=' in item)
    args = ['create', '--name', NAME, '--label', OWNER_KEY + '=' + run_id,
            '--pull', 'never', '--network', 'host', '--runtime', 'nvidia', '--init',
            '--restart', 'no', '--no-healthcheck', '--log-driver', 'json-file',
            '--log-opt', 'max-size=10m', '--log-opt', 'max-file=3', '--user', user,
            '--volumes-from', original['Id'] + ':ro', '--entrypoint', SERVER]
    for key in ('NVIDIA_VISIBLE_DEVICES', 'NVIDIA_DRIVER_CAPABILITIES', 'CUDA_VISIBLE_DEVICES',
                'GGML_CUDA_FORCE_MMQ', 'GGML_CUDA_FORCE_CUBLAS'):
        if key in env:
            args += ['--env', key + '=' + env[key]]
    for group in (original.get('HostConfig') or {}).get('GroupAdd') or []:
        args += ['--group-add', str(group)]
    if source_receipt is not None:
        source_receipt.update(model_source='selected_image_existing_container' if selected_image_id is not None else 'existing_container',
                              original_container_id=original['Id'], image_id=image_id)
        if selected_image_id is not None:
            source_receipt.update(runtime_selection={'schema': RUNTIME_SCHEMA, 'image_id': image_id},
                                  runtime_image_labels=dict(RUNTIME_LABELS))
    return args + [image_id] + MODEL_ARGS


def owned(info, record):
    return (bool(re.fullmatch(r'[0-9a-f]{32}', str(record.get('run_id', '')))) and
            bool(re.fullmatch(r'[0-9a-f]{64}', str(record.get('container_id', '')))) and
            info is not None and info.get('Id') == record.get('container_id') and
            info.get('Name') == '/' + NAME and
            (info.get('Config', {}).get('Labels') or {}).get(OWNER_KEY) == record.get('run_id'))


def stop_owned(docker, record):
    """Stop only a matching container ID, fixed name, and unguessable run label."""
    cid = record.get('container_id')
    if not cid:
        return False
    if not re.fullmatch(r'[0-9a-f]{64}', str(cid)) or not re.fullmatch(r'[0-9a-f]{32}', str(record.get('run_id', ''))):
        raise RuntimeError('Invalid model ownership receipt; no container was signalled')
    info = docker.inspect(cid, missing_ok=True)
    if info is None:
        return True
    if not owned(info, record):
        raise RuntimeError('Model ownership does not match; no container was signalled')
    if info.get('State', {}).get('Running') or info.get('State', {}).get('Restarting'):
        docker.call('stop', '-t', '5', cid, timeout=30)
    after = docker.inspect(cid, missing_ok=True)
    if after is not None and (not owned(after, record) or after.get('State', {}).get('Running') or
                              after.get('State', {}).get('Restarting')):
        raise RuntimeError('Owned model stop was not confirmed')
    return True


@contextlib.contextmanager
def action_lock(root, timeout=45):
    """Serialize Docker start/stop across supervisor and STOP_MODEL processes."""
    with (Path(root) / 'container-action.lock').open('a+') as handle:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RuntimeError('Model start/stop action lock timed out; stop request remains recorded')
                time.sleep(0.1)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class Supervisor:
    def __init__(self, root, docker=None, sampler=memory, getter=http_json,
                 check_port=port_free, clock=time.monotonic, waiter=time.sleep,
                 runtime_config_path=None, foreground_controller=None,
                 restart_request_path=RESTART_REQUEST, disk_sampler=None):
        self.root = Path(root).resolve() / 'model'
        self.root.mkdir(parents=True, exist_ok=True, mode=0o750 if foreground_controller else 0o700)
        self.path = self.root / 'state.json'
        self.docker = docker or Docker()
        self.sampler, self.getter, self.check_port = sampler, getter, check_port
        self.clock, self.waiter = clock, waiter
        self.runtime_config_path = runtime_config_path
        self.foreground_controller = foreground_controller
        self.restart_request_path = Path(restart_request_path)
        self.disk_sampler = disk_sampler or shutil.disk_usage
        self.last_heartbeat_write = 0.0
        self.stop_threads = threading.Event()
        self.guard_stop = threading.Event()
        self.cleanup_lock = threading.Lock()
        self.reason_lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.memory_evidence_lock = threading.Lock()
        self.reasons = []
        self.record = None
        self.out = None
        self.created_attempted = False
        self.cleaning = False

    def save(self):
        # A guard can save failure evidence while startup updates state. Copy
        # the top-level mapping under this serialization lock before encoding.
        with self.state_lock:
            write_model_state(self.path, dict(self.record), group_readable=bool(self.foreground_controller))

    def require_memory(self, phase='unspecified'):
        """Persist the exact sampled value before applying the unchanged floor."""
        error = None
        try:
            sample = self.sampler()
        except Exception as failure:
            sample = {}
            error = clean_error(failure)
        if not isinstance(sample, dict):
            sample = {}
            error = 'Memory sampler did not return a mapping'
        available = sample.get('MemAvailable')
        measured = type(available) is int and available >= 0
        passed = measured and available >= MIN_AVAILABLE
        # Retain malformed diagnostics as text rather than letting NaN or an
        # unexpected sampler object prevent a failure record from being saved.
        recorded_sample = {str(key): value if type(value) in (int, str, bool, type(None)) else repr(value)
                           for key, value in sample.items()}
        evidence = {'at': utcnow(), 'phase': phase,
                    'run_id': self.record.get('run_id') if self.record else None,
                    'memory': recorded_sample, 'available_bytes': available if measured else None,
                    'measurement_available': measured, 'minimum_available_bytes': MIN_AVAILABLE,
                    'passed': passed}
        if error:
            evidence['measurement_error'] = error
        target = (self.out / 'memory_guard.jsonl') if self.out is not None else self.root / 'memory_preflight.jsonl'
        with self.memory_evidence_lock:
            from .storage_health import append_bounded_log
            append_bounded_log(target, json.dumps(evidence, allow_nan=False) + '\n',
                               max_bytes=MEMORY_LOG_LIMIT, backups=3, durable=not passed)
            if not passed:
                # Preserve failures from startup, the background guard, and the
                # main check loop. A later healthy sample cannot erase one.
                atomic_json(target.parent / 'memory_failure.json', evidence)
                if self.record is not None:
                    self.record['memory_failure'] = evidence
                    self.save()
        if not passed:
            if not measured:
                raise RuntimeError('Host RAM measurement unavailable; failed sample was saved before stopping')
            raise RuntimeError('Available host RAM %s bytes is below the 1.5 GiB floor (%s bytes); failed sample saved' %
                               (available, MIN_AVAILABLE))
        return sample

    def require_disk(self, phase):
        """Protect the separate root model filesystem without deleting evidence."""
        error = None
        try:
            free = self.disk_sampler(str(self.root)).free
        except Exception as failure:
            free = None
            error = clean_error(failure)
        measured = type(free) is int and free >= 0
        passed = measured and free >= MIN_MODEL_DISK_FREE
        evidence = {'at': utcnow(), 'phase': phase,
                    'run_id': self.record.get('run_id') if self.record else None,
                    'filesystem_path': str(self.root), 'free_bytes': free if measured else None,
                    'minimum_free_bytes': MIN_MODEL_DISK_FREE, 'measurement_available': measured,
                    'passed': passed, 'evidence_deleted': False}
        if error:
            evidence['measurement_error'] = error
        if not passed:
            # A 1 GiB reserve normally leaves space for this small failure record
            # and cleanup. A failed evidence write still propagates to cleanup.
            atomic_json((self.out or self.root) / 'disk_failure.json', evidence)
            if self.record is not None:
                self.record['disk_failure'] = evidence
                self.save()
            if not measured:
                raise RuntimeError('Model filesystem free space could not be measured; no new work is allowed')
            raise RuntimeError('Model filesystem free space %s bytes is below the 1 GiB reserve (%s bytes); '
                               'no inspection evidence was deleted' % (free, MIN_MODEL_DISK_FREE))
        return evidence

    def stop(self):
        with action_lock(self.root), self.cleanup_lock:
            return stop_owned(self.docker, self.record)

    def stop_requested(self):
        return (self.root / (self.record['run_id'] + '.stop-requested.json')).exists()

    def trigger(self, reason):
        with self.reason_lock:
            if self.reasons:
                return
            self.reasons.append(clean_error(reason))
        self.guard_stop.set()
        print('MODEL GUARD:', self.reasons[0], flush=True)
        try:
            self.stop()
        except Exception as error:
            with self.reason_lock:
                self.reasons.append('Automatic stop failed: ' + clean_error(error))

    def guard_once(self):
        try:
            self.require_memory('background_guard')
        except Exception as error:
            self.trigger(error)

    def _watch_memory(self):
        while not self.stop_threads.is_set():
            self.guard_once()
            if self.guard_stop.is_set():
                return
            self.stop_threads.wait(1)

    def _renew_authorization(self):
        while not self.stop_threads.wait(20):
            try:
                self.docker.renew()
            except Exception as error:
                self.trigger(error)
                return

    def check(self):
        if self.foreground_controller:
            self.require_disk('supervisor_check')
            request = restart_request(self.restart_request_path, self.record['run_id'])
            if request and request.get('request_id') != self.record.get('consumed_restart_request_id'):
                self.record.update(consumed_restart_request_id=request['request_id'], restart_request=request)
                self.save()
                raise RuntimeError('A bounded worker recovery requested an owned model restart')
        if self.stop_requested():
            raise RuntimeError('Stop requested for this model run')
        if self.guard_stop.is_set():
            raise RuntimeError('; '.join(self.reasons))
        self.require_memory('supervisor_check')
        original = self.docker.inspect(ORIGINAL, missing_ok=True)
        if original is not None and (original.get('State', {}).get('Running') or original.get('State', {}).get('Restarting')):
            raise RuntimeError('Original model became active; stopping only this supervisor\'s model')
        info = self.docker.inspect(self.record['container_id'])
        if not owned(info, self.record) or not info.get('State', {}).get('Running'):
            raise RuntimeError('Owned model exited or its identity changed')
        if self.foreground_controller and self.clock() - self.last_heartbeat_write >= 5:
            self.record['last_check_at_epoch'] = time.time()
            self.last_heartbeat_write = self.clock()
            self.save()

    def _recover_foreground_orphan(self):
        """A service restart may stop only its dead controller's exact container."""
        if not self.foreground_controller or not self.path.exists():
            return
        previous = _trusted_record(self.path)
        prior = self.docker.inspect(NAME, missing_ok=True)
        if prior is None or not (prior.get('State', {}).get('Running') or prior.get('State', {}).get('Restarting')):
            return
        if previous.get('controller_kind') != FOREGROUND_KIND:
            raise RuntimeError('A prior interactive model is still active; stop its owner before enabling unattended service')
        owner = previous.get('controller')
        if not controller_gone(owner):
            raise RuntimeError('Previous foreground controller is alive or its death is unverified; no container was stopped')
        with action_lock(self.root):
            if not stop_owned(self.docker, previous):
                raise RuntimeError('Prior foreground container stop could not be confirmed')
            previous.update(state='stopped', stop_confirmed=True,
                            orphan_recovered_at=utcnow(), orphan_controller_confirmed_dead=True)
            write_model_state(self.path, previous, group_readable=True)

    def _retire_previous(self):
        prior = self.docker.inspect(NAME, missing_ok=True)
        if prior is None:
            return
        if not self.path.exists() or not owned(prior, read_json(self.path)):
            raise RuntimeError('Model container name is already occupied without a matching receipt')
        if prior.get('State', {}).get('Running') or prior.get('State', {}).get('Restarting'):
            raise RuntimeError('Owned model is already running. Use its existing supervisor or STOP_MODEL.sh.')
        old = read_json(self.path)
        archive = self.root / ('retired-' + old['run_id'] + '.json')
        atomic_json(archive, old)
        logs = self.docker.call('logs', '--tail', '2000', prior['Id'], timeout=15).stdout
        (self.root / ('retired-' + old['run_id'] + '.log')).write_text(logs, encoding='utf-8')
        # Removing this verified, stopped helper allows the fixed name to be reused.
        self.docker.call('rm', prior['Id'], timeout=15)

    def start(self, startup_timeout=240, ready_callback=None):
        """Hold the foreground for the model's lifetime; callback is for tests."""
        guards = []
        failure = None
        with lock(self.root / 'supervisor.lock'):
            selection = read_runtime_selection(self.runtime_config_path)
            if self.foreground_controller:
                if selection is None:
                    raise RuntimeError('Unattended model requires an explicitly selected immutable runtime')
                self._recover_foreground_orphan()
                # Check before allocating a new per-run directory or retiring
                # previous logs. The spool can be on a different filesystem.
                self.require_disk('startup_preflight')
            original = self.docker.inspect(ORIGINAL, missing_ok=True)
            run_id = uuid.uuid4().hex
            source_receipt = {}
            command = create_args(original, run_id, docker=self.docker, source_receipt=source_receipt,
                                  selected_image_id=selection['image_id'] if selection is not None else None)
            self.check_port()
            self.require_memory('startup_preflight')
            self.docker.renew()
            self._retire_previous()
            self.out = self.root / run_id
            self.out.mkdir(exist_ok=False)
            self.record = {
                'run_id': run_id, 'name': NAME, 'state': 'creating', 'started_at': utcnow(),
                **source_receipt,
                'container_id': None, 'profile': 'ctx2048-image1024-b128-ub64-threads2-slot1-kvu-fa-auto',
                'model_command': [SERVER] + MODEL_ARGS, 'guard_min_available_bytes': MIN_AVAILABLE,
                'expected_slot_count': EXPECTED_SLOTS, 'expected_context_per_slot': EXPECTED_CONTEXT,
                'runtime_profile_verified': False,
                'note': 'Best-effort polling guard; no hard GPU/RAM isolation. Prior HTTP 500 is not proven fixed.',
            }
            if self.foreground_controller:
                self.record.update(controller_kind=FOREGROUND_KIND,
                                   controller=self.foreground_controller,
                                   disk_guard_minimum_free_bytes=MIN_MODEL_DISK_FREE,
                                   last_check_at_epoch=time.time())
            self.save()
            try:
                self.created_attempted = True
                cid = self.docker.call(*command, timeout=40).stdout.strip()
                if not re.fullmatch(r'[0-9a-f]{64}', cid):
                    raise RuntimeError('Docker create did not return an expected container ID')
                self.record['container_id'] = cid
                self.record['state'] = 'loading'
                self.save()
                # Both lifetime guards begin before starting model allocation.
                for target in (self._watch_memory, self._renew_authorization):
                    thread = threading.Thread(target=target, daemon=True)
                    thread.start()
                    guards.append(thread)
                with action_lock(self.root), self.cleanup_lock:
                    if self.stop_requested():
                        raise RuntimeError('Stop requested before model startup')
                    if self.guard_stop.is_set():
                        raise RuntimeError('; '.join(self.reasons))
                    self.require_memory('before_model_start')
                    self.docker.call('start', cid, timeout=40)
                print('Loading existing weights. The supervisor must remain active; stopping it stops only ' + NAME, flush=True)
                deadline = self.clock() + startup_timeout
                ready = False
                while self.clock() < deadline:
                    self.check()
                    try:
                        health = self.getter('/health')
                        slots = self.getter('/slots')
                    except Exception:
                        ready = False
                    else:
                        if isinstance(health, dict) and health.get('status') == 'ok':
                            profile = slot_profile(slots)
                            self.record.update(startup_health=health, startup_slots=slots,
                                               actual_slot_count=profile['actual_slot_count'],
                                               runtime_profile=profile,
                                               runtime_profile_verified=profile['verified'])
                            self.save()
                            if not profile['verified']:
                                raise RuntimeError('Model runtime profile mismatch: expected one slot with n_ctx=2048, '
                                                   'observed %s slots and contexts %s. No inference readiness was granted.' %
                                                   (profile['actual_slot_count'], profile['actual_contexts']))
                            ready = idle_slots(slots)
                        else:
                            ready = False
                    if ready:
                        break
                    self.waiter(1)
                if not ready:
                    raise RuntimeError('Model startup deadline exceeded')
                self.check()
                logs = self.docker.call('logs', '--tail', '2000', cid, timeout=15).stdout
                (self.out / 'startup_model.log').write_text(logs, encoding='utf-8')
                offload_verified = gpu_proof(logs)
                acceleration = attention_evidence(logs)
                self.record.update(gpu_layer_offload_verified=offload_verified,
                                   attention_evidence=acceleration)
                self.save()
                if not offload_verified:
                    raise RuntimeError('Current-container logs do not prove positive GPU layer offload')
                if not acceleration['verified']:
                    raise RuntimeError('Vision acceleration profile unavailable: current startup must report '
                                       'CLIP on CUDA and vision flash attention enabled; observed backend=%s, '
                                       'vision=%s. Model stopped before inference readiness.' %
                                       (acceleration['vision_backend'], acceleration['vision_flash_attention']))
                self.record.update(state='ready', ready_at=utcnow(), gpu_layer_offload_verified=True,
                                   startup_health=health, startup_slots=slots, actual_slot_count=len(slots))
                if self.foreground_controller:
                    self.record['last_check_at_epoch'] = time.time()
                self.save()
                print('MODEL READY: GPU layer offload and vision flash attention verified; %s idle slot(s). RAM guard remains active.' % len(slots), flush=True)
                print('Start the Autowalk application after readiness. HTTP 500 and accuracy still require validation.', flush=True)
                if ready_callback:
                    ready_callback(self)
                while not self.stop_threads.wait(1):
                    self.check()
            except BaseException as error:
                failure = error
                self.record['error'] = clean_error(error)
            finally:
                self.cleaning = True
                # Keep guards alive until stop has been attempted. A timeout during
                # Docker create may have created the container; recover by unique label.
                try:
                    if not self.record['container_id'] and self.created_attempted:
                        candidate = self.docker.inspect(NAME, missing_ok=True)
                        if candidate and candidate.get('Name') == '/' + NAME and \
                                (candidate.get('Config', {}).get('Labels') or {}).get(OWNER_KEY) == run_id:
                            self.record['container_id'] = candidate['Id']
                            self.save()
                    if self.record['container_id']:
                        self.record['stop_confirmed'] = self.stop()
                        logs = self.docker.call('logs', '--tail', '2000', self.record['container_id'],
                                                timeout=15, check=False).stdout
                        (self.out / 'model.log').write_text(logs, encoding='utf-8')
                    else:
                        self.record['stop_confirmed'] = False
                        self.record['cleanup_note'] = 'Creation result uncertain; no owned container found during cleanup.'
                except BaseException as error:
                    self.record['stop_confirmed'] = False
                    self.record['cleanup_error'] = clean_error(error)
                    print('MODEL CLEANUP UNCONFIRMED:', clean_error(error), flush=True)
                    print('Use STOP_MODEL.sh to retry the ownership-checked stop.', flush=True)
                self.stop_threads.set()
                for thread in guards:
                    thread.join(timeout=35)
                self.record.update(state='stopped' if self.record.get('stop_confirmed') else 'cleanup_unconfirmed',
                                   finished_at=utcnow(), guard_reasons=self.reasons)
                self.save()
                atomic_json(self.out / 'final_state.json', self.record)
                print('Model state:', self.record['state'], '| log directory:', self.out, flush=True)
            if failure and not isinstance(failure, KeyboardInterrupt):
                raise failure
            if not self.record.get('stop_confirmed'):
                raise RuntimeError('Owned model stop could not be confirmed; see model/state.json')
            return self.record


def stop_model(root, docker=None):
    path = Path(root).resolve() / 'model' / 'state.json'
    if not path.exists():
        raise RuntimeError('No model ownership receipt exists; no container was stopped')
    record = read_json(path)
    docker = docker or Docker()
    if not re.fullmatch(r'[0-9a-f]{32}', str(record.get('run_id', ''))):
        raise RuntimeError('Invalid model run ownership receipt; no container was stopped')
    # Record intent before waiting for an in-progress start to finish. A supervisor
    # which has only created the container must not start it after this command exits.
    atomic_json(path.parent / (record['run_id'] + '.stop-requested.json'), {'at': utcnow()})
    with action_lock(path.parent):
        if not record.get('container_id'):
            candidate = docker.inspect(NAME, missing_ok=True)
            if candidate and candidate.get('Name') == '/' + NAME and \
                    (candidate.get('Config', {}).get('Labels') or {}).get(OWNER_KEY) == record.get('run_id'):
                record['container_id'] = candidate['Id']
                write_model_state(path, record, group_readable=record.get('controller_kind') == FOREGROUND_KIND)
        if not stop_owned(docker, record):
            raise RuntimeError('Stop request recorded, but no owned container ID exists yet. Startup will refuse this run.')
        record.update(state='stopped', stop_confirmed=True, stopped_by_command_at=utcnow())
        write_model_state(path, record, group_readable=record.get('controller_kind') == FOREGROUND_KIND)
    print('Owned model is stopped. Original inspection-vlm and robot services were not changed.')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('start', 'stop'))
    parser.add_argument('--data', default=os.environ.get('MISSION_SPOOL', str(Path.home() / 'autowalk-ai-data')))
    parser.add_argument('--startup-timeout', type=int, default=240)
    parser.add_argument('--unattended', action='store_true',
                        help='Installed root systemd service; no saved sudo password')
    parser.add_argument('--service-id', help=argparse.SUPPRESS)
    parser.add_argument('--runtime-config')
    args = parser.parse_args(argv)
    if platform.system() != 'Linux' or platform.machine().lower() not in ('aarch64', 'arm64'):
        parser.error('Run this on the ARM64 CORE I/O')
    if os.geteuid() == 0 and not args.unattended:
        parser.error('Run as the normal spot user; scripts request sudo only for Docker')
    if args.unattended and os.geteuid() != 0:
        parser.error('Unattended model mode is reserved for the installed root service')
    if not 30 <= args.startup_timeout <= 600:
        parser.error('Startup timeout must be between 30 and 600 seconds')
    supervisor = None
    def interrupted(signum, frame):
        if supervisor is not None and supervisor.cleaning:
            return  # A second Ctrl+C must not interrupt the owned-container cleanup.
        raise KeyboardInterrupt('Supervisor interrupted')
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, interrupted)
    try:
        docker = DirectDocker() if args.unattended else Docker()
        controller = None
        if args.unattended:
            if not args.runtime_config:
                raise ValueError('Unattended model requires --runtime-config from the root-owned installation')
            config = Path(args.runtime_config).absolute()
            info, parent = config.lstat(), config.parent.lstat()
            if (config.resolve() != config or config.is_symlink() or not stat.S_ISREG(info.st_mode) or
                    info.st_uid != 0 or info.st_mode & 0o022 or config.parent.is_symlink() or
                    parent.st_uid != 0 or parent.st_mode & 0o022):
                raise ValueError('Unattended runtime selection must be root-owned and not writable by others')
            data = Path(args.data).absolute()
            data_info = data.lstat()
            if (data.resolve() != data or not stat.S_ISDIR(data_info.st_mode) or
                    data_info.st_uid != 0 or data_info.st_mode & 0o022):
                raise ValueError('Unattended model state root must be an existing root-owned private directory')
            controller = controller_record(args.service_id or uuid.uuid4().hex)
        if args.command == 'start':
            supervisor = Supervisor(args.data, docker=docker, runtime_config_path=args.runtime_config,
                                    foreground_controller=controller)
            supervisor.start(args.startup_timeout)
        else:
            stop_model(args.data, docker=docker)
        return 0
    except (Exception, KeyboardInterrupt) as error:
        print('MODEL STOP:', clean_error(error), flush=True)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
