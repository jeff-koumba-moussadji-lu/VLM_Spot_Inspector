"""Read-only, filtered evidence for the current Core I/O model startup.

This module uses the standard library only. It does not start, stop, recreate,
load or infer with a model. Docker commands require an existing sudo ticket.
Only an explicit --output creates a new private report file.
"""
import argparse
import datetime
import hashlib
import itertools
import json
import math
import os
import re
import selectors
import subprocess
import time
from collections import deque
from pathlib import Path

NAME = 'gauge-autowalk-model-v2'
OWNER_KEY = 'org.project-gauge.autowalk-model-v2'
FLOOR = 1536 * 1024 ** 2
LIMIT = 8 * 1024 ** 2
MEMORY_KEYS = ('MemTotal', 'MemAvailable', 'SwapTotal', 'SwapFree')
ENV_KEYS = {
    'LLAMA_ARG_N_PARALLEL', 'LLAMA_ARG_CTX_SIZE', 'LLAMA_ARG_BATCH', 'LLAMA_ARG_UBATCH',
    'LLAMA_ARG_IMAGE_MIN_TOKENS', 'LLAMA_ARG_IMAGE_MAX_TOKENS', 'LLAMA_ARG_THREADS',
    'LLAMA_ARG_THREADS_BATCH', 'LLAMA_ARG_N_GPU_LAYERS', 'LLAMA_ARG_CONT_BATCHING',
    'LLAMA_ARG_KV_UNIFIED', 'LLAMA_ARG_CACHE_TYPE_K', 'LLAMA_ARG_CACHE_TYPE_V',
    'LLAMA_ARG_FLASH_ATTN', 'LLAMA_FLASH_ATTN', 'LLAMA_ARG_ENDPOINT_SLOTS',
}
VALUE_FLAGS = {
    '--parallel', '-np', '--ctx-size', '-c', '--batch-size', '-b', '--ubatch-size', '-ub',
    '--image-min-tokens', '--image-max-tokens', '--threads', '-t', '--threads-batch', '-tb',
    '--n-gpu-layers', '--gpu-layers', '-ngl', '--flash-attn', '-fa', '--host', '--port',
    '--cache-type-k', '-ctk', '--cache-type-v', '-ctv', '--cache-ram', '-cram',
}
BOOL_FLAGS = {'--no-cont-batching', '--cont-batching', '-cb', '-nocb', '--slots', '--jinja',
              '--no-jinja', '--kv-unified', '--no-kv-unified', '--no-warmup', '--mlock', '--no-mmap'}
SAFE_VALUE = re.compile(r'(?:[+-]?\d+(?:\.\d+)?|true|false|on|off|auto|enabled|disabled|f16|f32|bf16|q[458]_[01]|127\.0\.0\.1|localhost|::1|0\.0\.0\.0)\Z')
SECRET_LINE = re.compile(r'(?i)(?:password|secret|authorization|bearer\s|api[-_]?key|access[-_]?token|hf_token|\btoken\s*[:=])')
LOG_MATCH = re.compile(r'(?i)(?:\bbuild\s*[:=]|\bversion\s*[:=]|n_ctx|n_seq|n_parallel|kv_unified|'
                       r'KV\s+(?:self\s+|cache\s+)?(?:buffer|size)|buffer\s+size|compute\s+buffer|'
                       r'offloaded\s+\d+|\bCUDA\d*\b|image.{0,40}tokens|n_batch|n_ubatch|flash_attn|'
                       r'warmup:\s+flash attention is (?:enabled|disabled)|CLIP using [A-Za-z0-9_:-]+ backend|'
                       r'graph.{0,120}(?:unsupported|not supported)|(?:unsupported|not supported).{0,80}(?:operators?|ops\b)|'
                       r'server\s+is\s+listening|initializing\s+slots|slots\s*=)')


def hex_id(value, length=32):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{%d}' % length, value) is not None


def safe_stamp(value):
    return value if isinstance(value, str) and re.fullmatch(r'[0-9TZ:+.\-]{10,40}', value) else None


def number(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


def safe_file(root, path):
    root, path = Path(root).resolve(), Path(path).resolve()
    if root not in path.parents or not path.is_file():
        raise ValueError('Requested evidence file is unavailable inside its root')
    return path


def small_json(root, path, limit=256 * 1024):
    path = safe_file(root, path)
    with path.open('rb') as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('JSON evidence file exceeds the read limit')
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError('JSON evidence must be an object')
    return value


def filtered_args(args):
    """Keep known technical values; discard positional and unknown-option text."""
    if not isinstance(args, list):
        return {'items': [], 'unavailable': True}
    result, i, omitted = [], 0, 0
    while i < len(args):
        item = args[i]
        if not isinstance(item, str):
            omitted += 1
            i += 1
            continue
        flag, sep, value = item.partition('=')
        if flag in BOOL_FLAGS and not sep:
            result.append(flag)
        elif flag in VALUE_FLAGS:
            if not sep:
                i += 1
                value = args[i] if i < len(args) else None
            result.append(flag)
            result.append(value if isinstance(value, str) and SAFE_VALUE.fullmatch(value) else '<redacted-or-missing>')
        elif item in ('/opt/llama.cpp/build/bin/llama-server', '/sbin/docker-init', '--'):
            result.append(item)
        else:
            omitted += 1
        i += 1
    return {'items': result, 'omitted_arguments': omitted}


def filtered_env(items):
    out = {}
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, str) or '=' not in item:
                continue
            key, value = item.split('=', 1)
            if key in ENV_KEYS:
                out[key] = value if SAFE_VALUE.fullmatch(value) else '<redacted-nonstandard-value>'
    return out


def filtered_logs(raw):
    if not isinstance(raw, str):
        return {'lines': [], 'status': 'unavailable'}
    lines, count = [], 0
    for line in raw.splitlines():
        if LOG_MATCH.search(line) and not SECRET_LINE.search(line):
            count += 1
            if len(lines) < 100:
                lines.append(line[:600])
    return {'lines': lines, 'matching_lines': count, 'truncated': count > len(lines),
            'status': 'available' if lines else 'no_matching_startup_evidence'}


def memory_sample(row):
    if not isinstance(row, dict):
        return None
    memory = row.get('memory') if isinstance(row.get('memory'), dict) else {}
    out = {'at': safe_stamp(row.get('at')), 'memory': {k: number(memory.get(k)) for k in MEMORY_KEYS}}
    for key in ('available_bytes', 'minimum_available_bytes', 'cpu_busy_percent', 'elapsed'):
        if number(row.get(key)) is not None:
            out[key] = number(row[key])
    for key in ('measurement_available', 'passed'):
        if type(row.get(key)) is bool:
            out[key] = row[key]
    phase = row.get('phase')
    if phase in ('startup', 'preflight', 'guard', 'check', 'main_check', 'background_guard', 'supervisor_check', 'startup_preflight', 'before_model_start', 'unspecified'):
        out['phase'] = phase
    out['measurement_error_present'] = bool(row.get('measurement_error'))
    out['run_id'] = row['run_id'] if hex_id(row.get('run_id')) else None
    if out['memory']['MemAvailable'] is None and not any(k in out for k in ('measurement_available', 'passed')):
        return None
    return out


def filtered_attention(value):
    """Preserve separately observed vision/LLM decisions, never arbitrary state."""
    if not isinstance(value, dict):
        return None
    out = {}
    for key in ('requested_mode', 'vision_flash_attention', 'llm_flash_attention'):
        if value.get(key) in ('auto', 'enabled', 'disabled', 'unknown'):
            out[key] = value[key]
    backend = value.get('vision_backend')
    if backend is None or (isinstance(backend, str) and re.fullmatch(r'CPU|CUDA[0-9]*', backend)):
        out['vision_backend'] = backend
    else:
        out['vision_backend'] = '<unapproved-backend-redacted>'
    for key in ('vision_cuda_verified', 'vision_flash_attention_verified', 'verified',
                'memory_reduction_measured'):
        if type(value.get(key)) is bool:
            out[key] = value[key]
    if value.get('basis') == 'current_container_startup_log':
        out['basis'] = value['basis']
    return out


def telemetry(root, path):
    try:
        path = safe_file(root, path)
        size = path.stat().st_size
        with path.open('rb') as stream:
            raw = stream.read(LIMIT)
            truncated = size > LIMIT
            if truncated:
                # Preserve recent samples as well as the bounded startup region.
                raw = raw.rsplit(b'\n', 1)[0] + b'\n'
                stream.seek(max(0, size - 128 * 1024))
                tail = stream.read(128 * 1024).split(b'\n', 1)
                raw += tail[1] if len(tail) == 2 else b''
    except (OSError, ValueError):
        return {'status': 'unavailable', 'relative_path': str(Path(path).name)}
    samples, minimum, invalid, below = deque(maxlen=5), None, 0, 0
    seen, count = set(), 0
    for line in raw.splitlines():
        if len(line) > 16384:
            invalid += 1
            continue
        digest = hashlib.sha256(line).digest()
        if truncated and digest in seen:
            continue
        if truncated:
            seen.add(digest)
        try:
            sample = memory_sample(json.loads(line))
        except (ValueError, TypeError):
            sample = None
        if sample is None:
            invalid += 1
            continue
        count += 1
        samples.append(sample)
        available = sample['memory']['MemAvailable']
        if available is not None:
            if minimum is None or available < minimum['memory']['MemAvailable']:
                minimum = sample
            below += int(available < FLOOR)
    return {'status': 'available', 'relative_path': str(path.relative_to(Path(root).resolve())),
            'scanned_samples': count, 'invalid_lines': invalid, 'complete_file_scanned': not truncated,
            'minimum_observed': minimum, 'last_five': list(samples), 'samples_below_1_5_GiB': below,
            'threshold_bytes': FLOOR}


def docker_error(raw, exit_code):
    """Classify known diagnostics without returning command output or credentials."""
    lines = raw.decode('utf-8', 'replace').lower().splitlines()
    sudo_lines = [line.strip() for line in lines if line.strip().startswith('sudo:')]
    status = 'docker_read_failed'
    hint = 'Docker evidence could not be read. Unrecognized command output was omitted.'
    if any(any(marker in line for marker in (
            'a password is required', 'a terminal is required', 'no tty present',
            'authentication failure', 'authentication is required')) for line in sudo_lines):
        status = 'sudo_authentication_required'
        hint = 'Run sudo -v in this same terminal, then rerun the diagnostic wrapper.'
    elif any(any(marker in line for marker in (
            'not in the sudoers', 'not allowed to execute', 'may not run sudo')) for line in sudo_lines) or \
            any(re.match(r'^\S+ is not in the sudoers file\.', line.strip()) or
                (line.strip().startswith('sorry, user ') and ' is not allowed to execute ' in line)
                for line in lines):
        status = 'sudo_authorization_denied'
        hint = 'The local sudo policy did not allow this read-only Docker command.'
    elif any(line.strip().startswith(('error: no such object:', 'error: no such container:',
                                     'error response from daemon: no such container:',
                                     'error response from daemon: no such object:')) for line in lines):
        status = 'container_missing'
        hint = 'Docker reports that the recorded container no longer exists.'
    elif any('permission denied while trying to connect to the docker daemon socket' in line
             for line in lines):
        status = 'docker_access_denied'
        hint = 'Docker denied access to its daemon socket.'
    elif any(line.strip().startswith('cannot connect to the docker daemon') for line in lines):
        status = 'docker_daemon_unavailable'
        hint = 'The Docker CLI could not connect to the daemon.'
    elif any('docker: command not found' in line for line in sudo_lines):
        status = 'docker_command_unavailable'
        hint = 'sudo could not locate the Docker executable.'
    return {'ok': False, 'status': status, 'exit_code': exit_code, 'hint': hint}


def docker_read(args, timeout=20):
    """Bound read-only commands while retaining the caller's sudo terminal ticket."""
    command = ['sudo', '-n', 'docker'] + list(args)
    proc, data = None, bytearray()
    try:
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, start_new_session=False)
        deadline = time.monotonic() + timeout
        with selectors.DefaultSelector() as selected:
            selected.register(proc.stdout, selectors.EVENT_READ)
            while selected.get_map():
                if time.monotonic() >= deadline:
                    return {'ok': False, 'status': 'command_timeout'}
                for key, _ in selected.select(.2):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selected.unregister(key.fileobj)
                        continue
                    data.extend(chunk)
                    if len(data) > 2 * 1024 ** 2:
                        return {'ok': False, 'status': 'command_output_limit'}
        code = proc.wait(timeout=max(.1, deadline - time.monotonic()))
        if code:
            return docker_error(data, code)
        return {'ok': True, 'stdout': data.decode('utf-8', 'replace')}
    except subprocess.TimeoutExpired:
        return {'ok': False, 'status': 'command_timeout'}
    except (OSError, subprocess.SubprocessError):
        return {'ok': False, 'status': 'docker_command_unavailable'}
    finally:
        if proc is not None:
            if proc.poll() is None:
                try:
                    # This child shares the caller's session/process group so sudo
                    # can reuse its terminal ticket. Never signal that whole group.
                    proc.terminate()
                    proc.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        proc.kill()
                        proc.wait(timeout=2)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
            if proc.stdout:
                proc.stdout.close()


def container_evidence(record, runner=docker_read):
    cid, run_id = record.get('container_id'), record.get('run_id')
    if not hex_id(cid, 64) or not hex_id(run_id):
        return {'status': 'missing_owned_container_identity'}
    result = runner(['inspect', '--type', 'container', cid])
    if not result.get('ok'):
        return {k: v for k, v in result.items() if k != 'stdout'}
    try:
        rows = json.loads(result['stdout'])
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise ValueError()
        info = rows[0]
        config = info.get('Config') or {}
        if info.get('Id') != cid or info.get('Name') != '/' + NAME or \
                (config.get('Labels') or {}).get(OWNER_KEY) != run_id:
            return {'status': 'ownership_mismatch', 'logs_read': False}
        state = info.get('State') or {}
        out = {'status': 'owned_container_inspected', 'container_id': cid,
               'image_id': info.get('Image') if isinstance(info.get('Image'), str) and re.fullmatch(r'sha256:[0-9a-f]{64}', info['Image']) else None,
               'path': info.get('Path') if info.get('Path') in ('/opt/llama.cpp/build/bin/llama-server', '/sbin/docker-init') else '<unapproved-executable-redacted>',
               'args': filtered_args(info.get('Args')), 'config_cmd': filtered_args(config.get('Cmd')),
               'config_entrypoint': filtered_args(config.get('Entrypoint')), 'environment': filtered_env(config.get('Env')),
               'state': {key: state.get(key) for key in ('Running', 'Restarting', 'OOMKilled', 'Dead') if type(state.get(key)) is bool}}
        if type(state.get('ExitCode')) is int:
            out['state']['ExitCode'] = state['ExitCode']
        for key in ('StartedAt', 'FinishedAt'):
            out['state'][key] = safe_stamp(state.get(key))
        logs = runner(['logs', '--tail', '1200', cid])
        out['startup_log_evidence'] = filtered_logs(logs.get('stdout')) if logs.get('ok') else {'status': logs.get('status', 'unavailable')}
        return out
    except (ValueError, KeyError, TypeError, AttributeError):
        return {'status': 'invalid_docker_inspection'}


def report(root, spool, runner=docker_read):
    root, spool = Path(root).resolve(), Path(spool).resolve()
    model = spool / 'model'
    out = {'schema': 'project-gauge-ai/model-diagnostics/1',
           'at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
           'read_only': True, 'model_record': {}, 'missing_evidence': [],
           'interpretation': ['Exit 137 alone does not establish OOM killing.',
                              'Slot count alone does not establish total KV memory allocation.',
                              'Reported CLI arguments and effective server settings require comparison.']}
    try:
        record = small_json(spool, model / 'state.json')
    except (OSError, ValueError, TypeError):
        record = {}
        out['missing_evidence'].append('current_model_state')
    for key in ('run_id', 'container_id'):
        if hex_id(record.get(key), 32 if key == 'run_id' else 64):
            out['model_record'][key] = record[key]
    for key in ('actual_slot_count', 'guard_min_available_bytes'):
        if type(record.get(key)) is int:
            out['model_record'][key] = record[key]
    for key in ('gpu_layer_offload_verified', 'runtime_profile_verified', 'stop_confirmed'):
        if type(record.get(key)) is bool:
            out['model_record'][key] = record[key]
    attention = filtered_attention(record.get('attention_evidence'))
    if attention is not None:
        out['model_record']['attention_evidence'] = attention
    if record.get('state') in ('creating', 'loading', 'ready', 'stopped', 'cleanup_unconfirmed'):
        out['model_record']['state'] = record['state']
    out['model_record']['requested_command'] = filtered_args(record.get('model_command'))
    out['model_record']['startup_slots'] = [
        {key: slot[key] for key in ('id', 'n_ctx', 'is_processing')
         if type(slot.get(key)) in (int, bool)}
        for slot in record.get('startup_slots', [])[:32] if isinstance(slot, dict)
    ] if isinstance(record.get('startup_slots'), list) else []
    out['docker'] = container_evidence(record, runner)
    run = model / record['run_id'] if hex_id(record.get('run_id')) else None
    if run is None:
        out['missing_evidence'].append('current_model_run_directory')
    else:
        out['model_telemetry'] = telemetry(spool, run / 'memory_guard.jsonl')
        try:
            exact = small_json(spool, run / 'memory_failure.json', 16384)
        except (OSError, ValueError, TypeError):
            exact = record.get('memory_failure')
        out['exact_guard_failure'] = memory_sample(exact)
        if out['exact_guard_failure'] is None:
            out['missing_evidence'].append('exact_guard_failure_sample')
        try:
            path = safe_file(spool, run / 'startup_model.log')
            with path.open('rb') as stream:
                raw = stream.read(2 * 1024 ** 2 + 1)
            out['saved_startup_log'] = filtered_logs(raw[:2 * 1024 ** 2].decode('utf-8', 'replace'))
            out['saved_startup_log']['file_read_truncated'] = len(raw) > 2 * 1024 ** 2
        except (OSError, ValueError):
            out['missing_evidence'].append('saved_startup_model_log')
    out['preflight_telemetry'] = telemetry(spool, model / 'memory_preflight.jsonl')
    try:
        preflight_failure = memory_sample(small_json(spool, model / 'memory_failure.json', 16384))
    except (OSError, ValueError, TypeError):
        preflight_failure = None
    out['preflight_guard_failure'] = preflight_failure
    if run is None:
        out['exact_guard_failure'] = preflight_failure
        if preflight_failure is None:
            out['missing_evidence'].append('exact_guard_failure_sample')
    attempts = []
    attempts_root = spool / 'attempts'
    if attempts_root.is_dir() and not attempts_root.is_symlink():
        # The application limits pending work to 10,000. Stop inventory at that
        # size and report a partial scan instead of traversing arbitrary trees.
        dirs = list(itertools.islice(attempts_root.iterdir(), 10001))
        out['attempt_inventory_truncated'] = len(dirs) > 10000
        for job in dirs[:10000]:
            if not hex_id(job.name) or not job.is_dir() or job.is_symlink():
                continue
            for attempt in itertools.islice(job.iterdir(), 100):
                if attempt.name.isdigit() and attempt.is_dir() and not attempt.is_symlink():
                    path = attempt / 'telemetry.jsonl'
                    if path.is_file() and not path.is_symlink():
                        attempts.append((path.stat().st_mtime, job.name, attempt.name, path))
    out['worker_attempts'] = []
    for _, job_id, attempt_id, path in sorted(attempts, reverse=True)[:3]:
        evidence = {'job_id': job_id, 'attempt': int(attempt_id),
                    'failure_file_present': (path.parent / 'failure.json').is_file(),
                    'telemetry': telemetry(spool, path)}
        out['worker_attempts'].append(evidence)
    if not out['worker_attempts']:
        out['missing_evidence'].append('worker_attempt_telemetry')
    try:
        source = safe_file(root, root / 'mission_inspection/model_service.py').read_bytes()
        out['model_supervisor_source_sha256'] = hashlib.sha256(source).hexdigest()
    except (OSError, ValueError):
        out['missing_evidence'].append('installed_model_supervisor_source')
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument('--spool', default=os.environ.get('MISSION_SPOOL', str(Path.home() / 'autowalk-ai-data')))
    parser.add_argument('--output', help='Create a new mode-600 JSON report, refusing to overwrite an existing file')
    args = parser.parse_args(argv)
    evidence = report(args.root, args.spool)
    encoded = json.dumps(evidence, indent=2, allow_nan=False) + '\n'
    if args.output:
        fd = os.open(str(Path(args.output).expanduser()), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
    print(encoded, end='')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
