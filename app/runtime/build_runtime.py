"""Offline, bounded native build of a new runtime; never selects or starts it."""
import argparse
import contextlib
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import time
import uuid
import zipfile

BASE_IMAGE = 'sha256:9c81a3d56be977c07def124ed0f42372b6e25e3c0e69d79ed4cdce91af1732d3'
COMMIT = '1f5accb8d0056e6099cd5b772b1cb787dd590a13'
TAG = 'gauge-autowalk-runtime:0.3.4-fa'
GIB = 1024 ** 3
MIN_START_RAM = 6 * GIB
MIN_RUNNING_RAM = 2 * GIB
MIN_DISK = 8 * GIB
LABELS = {
    'org.project-gauge.autowalk-runtime.version': '0.3.4',
    'org.project-gauge.autowalk-runtime.commit': COMMIT,
    'org.project-gauge.autowalk-runtime.flash-attention': 'true',
}
BUNDLES = {
    'llama.cpp-source.tar.gz': 'f44edaac93a4a9c1841aafc25f3e19f23116a0e7a1405b63d236dd39db549419',
    'cmake-3.28.3-py2.py3-none-manylinux2014_aarch64.manylinux_2_17_aarch64.whl':
        '795c4c7f0ad16cc6553085502a76aa7fcf36fd2f4c8420542d1c7f3be6f9de1e',
}
LEGACY_KIT = Path('/data/home/spot/Spot_Autowalk_Runtime_Fix_v0.3.4')
PREVIOUS_PILOT_KIT = Path('/data/home/spot/Spot_Autowalk_Pilot_v0.4.0/runtime')
RESUME_SETTINGS = {
    'CMAKE_BUILD_TYPE': 'Release', 'CMAKE_C_COMPILER': '/usr/bin/gcc-9',
    'CMAKE_CXX_COMPILER': '/usr/bin/g++-9', 'CMAKE_CUDA_HOST_COMPILER': '/usr/bin/g++-9',
    'CMAKE_CUDA_COMPILER': '/usr/local/cuda/bin/nvcc', 'CMAKE_CUDA_ARCHITECTURES': '72',
    'CMAKE_HOME_DIRECTORY': '/work/source', 'CMAKE_CACHEFILE_DIR': '/work/build',
    'CMAKE_COMMAND': '/work/cmake/cmake/data/bin/cmake', 'CMAKE_GENERATOR': 'Unix Makefiles',
    'CMAKE_C_FLAGS': '', 'CMAKE_CXX_FLAGS': '', 'CMAKE_CUDA_FLAGS': '',
    'CMAKE_EXE_LINKER_FLAGS': '', 'CMAKE_SHARED_LINKER_FLAGS': '',
    'GGML_CUDA': 'ON', 'GGML_CUDA_FA': 'ON', 'GGML_CUDA_FA_ALL_QUANTS': 'OFF',
    'GGML_CUDA_GRAPHS': 'OFF', 'GGML_CUDA_NO_VMM': 'ON', 'GGML_NATIVE': 'OFF',
    'GGML_CPU_ALL_VARIANTS': 'OFF', 'GGML_CPU_ARM_ARCH': 'armv8.2-a+fp16',
    'LLAMA_CURL': 'OFF', 'LLAMA_OPENSSL': 'OFF', 'LLAMA_LLGUIDANCE': 'OFF',
    'LLAMA_BUILD_TESTS': 'OFF', 'LLAMA_BUILD_EXAMPLES': 'OFF',
    'LLAMA_BUILD_TOOLS': 'ON', 'LLAMA_BUILD_SERVER': 'ON',
    'LLAMA_BUILD_NUMBER': '6942', 'LLAMA_BUILD_COMMIT': COMMIT,
}


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def command(args, timeout=30, check=True, env=None):
    result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, timeout=timeout, env=env, text=True)
    if check and result.returncode:
        raise RuntimeError('Command failed: %s (exit %s): %s' %
                           (' '.join(args[:4]), result.returncode, result.stderr[-1500:]))
    return result


def docker(*args, **kwargs):
    return command(['sudo', '-n', 'docker'] + list(args), **kwargs)


def inspect_image(reference, missing_ok=False):
    result = docker('image', 'inspect', reference, check=False)
    if result.returncode:
        if missing_ok and ('No such image' in result.stderr or 'No such object' in result.stderr):
            return None
        raise RuntimeError('Cannot inspect required local Docker image: ' + reference)
    rows = json.loads(result.stdout)
    if not isinstance(rows, list) or len(rows) != 1:
        raise RuntimeError('Invalid Docker image inspection response')
    return rows[0]


def memory_available(path='/proc/meminfo'):
    for line in Path(path).read_text().splitlines():
        if line.startswith('MemAvailable:'):
            return int(line.split()[1]) * 1024
    raise RuntimeError('Host available RAM could not be measured')


def assert_no_model():
    for name in ('gauge-autowalk-model-v2', 'inspection-vlm'):
        result = docker('container', 'inspect', name, check=False)
        if result.returncode:
            if 'No such object' in result.stderr or 'No such container' in result.stderr:
                continue
            raise RuntimeError('Cannot inspect model container ' + name)
        state = json.loads(result.stdout)[0].get('State', {})
        if state.get('Running') or state.get('Restarting'):
            raise RuntimeError('Model container is running: %s. Stop its owner before building.' % name)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(1)
        if probe.connect_ex(('127.0.0.1', 8080)) == 0:
            raise RuntimeError('Port 8080 is occupied; model absence is not confirmed')


@contextlib.contextmanager
def lifecycle_locks(data, source):
    paths = [data / 'worker.lock', data / 'service-worker.lock',
             source / 'state/inference.lock']
    paths += [data / 'model' / name for name in
              ('background-launch.lock', 'background-supervisor.lock',
               'supervisor.lock', 'container-action.lock')]
    handles = []
    try:
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = path.open('a+')
            handles.append(handle)
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('An inference/model lifecycle is active: ' + str(path)) from None
        yield
    finally:
        for handle in reversed(handles):
            handle.close()


def verify_bundles(kit):
    for name, expected in BUNDLES.items():
        if sha256(kit / 'bundles' / name) != expected:
            raise RuntimeError('Bundled file checksum mismatch: ' + name)


def extract_sources(kit, work):
    verify_bundles(kit)
    source = work / 'source'
    source.mkdir()
    prefix = 'llama.cpp-' + COMMIT + '/'
    with tarfile.open(kit / 'bundles/llama.cpp-source.tar.gz', 'r:gz') as archive:
        for member in archive:
            if member.name.rstrip('/') == prefix.rstrip('/'):
                continue
            if not member.name.startswith(prefix):
                raise RuntimeError('Unexpected source archive root')
            relative = Path(member.name[len(prefix):])
            if relative.is_absolute() or '..' in relative.parts:
                raise RuntimeError('Unsafe source archive path')
            target = source / relative
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(member) as reader, target.open('xb') as writer:
                    shutil.copyfileobj(reader, writer)
                target.chmod(member.mode & 0o755)
            else:
                raise RuntimeError('Unsupported source archive member')
    cmake = work / 'cmake'
    cmake.mkdir()
    wheel = next(name for name in BUNDLES if name.endswith('.whl'))
    with zipfile.ZipFile(kit / 'bundles' / wheel) as archive:
        for member in archive.infolist():
            relative = Path(member.filename)
            if relative.is_absolute() or '..' in relative.parts:
                raise RuntimeError('Unsafe CMake archive path')
            mode = member.external_attr >> 16
            if mode & 0o170000 == 0o120000:
                raise RuntimeError('CMake archive link not permitted')
            target = cmake / relative
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as reader, target.open('xb') as writer:
                    shutil.copyfileobj(reader, writer)
                target.chmod(0o755 if '/bin/' in member.filename else 0o644)


def check_member(root, relative, expected_stream, expected_files):
    relative = Path(relative)
    if relative.is_absolute() or '..' in relative.parts:
        raise RuntimeError('Unsafe bundled archive path')
    target = root / relative
    if target.is_symlink() or not target.is_file() or root.resolve() not in target.resolve().parents:
        raise RuntimeError('Resume input is missing or links elsewhere: ' + str(target))
    digest = hashlib.sha256()
    for block in iter(lambda: expected_stream.read(1024 * 1024), b''):
        digest.update(block)
    if sha256(target) != digest.hexdigest():
        raise RuntimeError('Resume input differs from its verified bundle: ' + str(target))
    expected_files.add(relative.as_posix())


def check_inventory(root, expected_files):
    actual = set()
    for path in root.rglob('*'):
        if path.is_symlink():
            raise RuntimeError('Resume input tree contains a link: ' + str(path))
        if path.is_file():
            actual.add(path.relative_to(root).as_posix())
    if actual != expected_files:
        raise RuntimeError('Resume input tree has missing or extra files: ' + str(root))


def validate_resume_inputs(kit, work):
    """Verify legacy work by content, not folder names or remembered build status."""
    verify_bundles(kit)
    if not work.is_dir() or work.is_symlink():
        raise RuntimeError('Resume work directory is absent or a symbolic link')
    for name in ('source', 'cmake', 'build'):
        if not (work / name).is_dir() or (work / name).is_symlink():
            raise RuntimeError('Resume work lacks a regular ' + name + ' directory')
    expected = set()
    prefix = 'llama.cpp-' + COMMIT + '/'
    with tarfile.open(kit / 'bundles/llama.cpp-source.tar.gz', 'r:gz') as archive:
        for member in archive:
            if member.isdir():
                continue
            if not member.isfile() or not member.name.startswith(prefix):
                raise RuntimeError('Unexpected source archive member')
            with archive.extractfile(member) as stream:
                check_member(work / 'source', member.name[len(prefix):], stream, expected)
    check_inventory(work / 'source', expected)
    expected = set()
    wheel = next(name for name in BUNDLES if name.endswith('.whl'))
    with zipfile.ZipFile(kit / 'bundles' / wheel) as archive:
        for member in archive.infolist():
            if member.is_dir():
                continue
            with archive.open(member) as stream:
                check_member(work / 'cmake', member.filename, stream, expected)
    check_inventory(work / 'cmake', expected)
    cache = work / 'build/CMakeCache.txt'
    if not cache.is_file() or cache.is_symlink():
        raise RuntimeError('Resume cache is incomplete: CMakeCache.txt is missing')
    settings = {}
    for line in cache.read_text().splitlines():
        match = re.match(r'^([^#/:][^:]*):[^=]+=(.*)$', line)
        if match:
            settings[match.group(1)] = match.group(2)
    for key, expected_value in RESUME_SETTINGS.items():
        if settings.get(key) != expected_value:
            raise RuntimeError('Resume cache is incompatible or incomplete: ' + key)
    if settings.get('CMAKE_MAKE_PROGRAM') not in ('/usr/bin/make', '/usr/bin/gmake'):
        raise RuntimeError('Resume cache has an unexpected make program')
    flags = work / 'build/ggml/src/ggml-cuda/CMakeFiles/ggml-cuda.dir/flags.make'
    if not flags.is_file() or flags.is_symlink() or 'GGML_CUDA_NO_FA' in flags.read_text():
        raise RuntimeError('Resume CUDA compile flags are missing or disable Flash Attention')
    state_path = work / 'build-state.json'
    if state_path.exists():
        state = json.loads(state_path.read_text())
        if state.get('base_image_id') != BASE_IMAGE or state.get('bundle_sha256') != BUNDLES:
            raise RuntimeError('Resume state names a different source or base-image profile')
    return {'source_commit': COMMIT, 'bundle_sha256': BUNDLES, 'base_image_id': BASE_IMAGE,
            'cache_settings_verified': True, 'archive_contents_verified': True,
            'prior_base_record_present': state_path.exists()}


def assert_work_inactive(work):
    names = set()
    if re.fullmatch(r'[0-9a-f]{32}', work.name):
        names.add('gauge-runtime-build-' + work.name)
    state_path = work / 'build-state.json'
    if state_path.exists():
        state = json.loads(state_path.read_text())
        if re.fullmatch(r'[0-9a-f]{32}', str(state.get('build_id', ''))):
            names.add('gauge-runtime-build-' + state['build_id'])
    for name in sorted(names):
        result = docker('container', 'inspect', name, check=False)
        if result.returncode:
            if 'No such object' in result.stderr or 'No such container' in result.stderr:
                continue
            raise RuntimeError('Cannot confirm prior compiler is stopped: ' + name)
        row = json.loads(result.stdout)[0]
        if row.get('State', {}).get('Running') or row.get('State', {}).get('Restarting'):
            raise RuntimeError('A compiler for this work directory is still active: ' + name)


def choose_resume_work(kit, explicit=None, fresh=False):
    if fresh:
        return None, None
    candidates = [Path(explicit).absolute()] if explicit else sorted(set(
        path.absolute() for root in (kit / 'work', PREVIOUS_PILOT_KIT / 'work', LEGACY_KIT / 'work') if root.is_dir()
        for path in root.iterdir() if path.is_dir() and re.fullmatch(r'[0-9a-f]{32}', path.name)))
    valid, invalid = [], []
    for work in candidates:
        # An orphaned compiler must block all automatic alternatives, not merely
        # be skipped in favor of starting another build.
        assert_work_inactive(work)
        try:
            evidence = validate_resume_inputs(kit, work)
            valid.append((work, evidence))
        except (OSError, ValueError, RuntimeError) as error:
            invalid.append((work, str(error)))
    if len(valid) > 1:
        raise RuntimeError('Multiple verified builds can resume. Use --resume-work PATH:\n' +
                           '\n'.join(str(work) for work, _ in valid))
    if explicit and invalid:
        raise RuntimeError('Resume refused: ' + invalid[0][1])
    if valid:
        return valid[0]
    if invalid:
        raise RuntimeError('Existing build work is incomplete, active or incompatible; it was preserved. '
                           'Use --resume-work PATH to inspect one, or --fresh for a separate new build.\n' +
                           '\n'.join(str(work) + ': ' + reason for work, reason in invalid))
    return None, None


def update_build_state(kit, work, build_id, stage, **detail):
    path = work / 'build-state.json'
    old = json.loads(path.read_text()) if path.is_file() else {}
    state = dict(old, schema='project-gauge-ai/runtime-build-status/1', build_id=build_id,
                 work_directory=str(work), stage=stage, base_image_id=BASE_IMAGE,
                 source_commit=COMMIT, bundle_sha256=BUNDLES,
                 updated_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                 updated_epoch=time.time(), gpu_validation='NOT_PERFORMED')
    state.update(detail)
    atomic_receipt(path, state)
    atomic_receipt(kit / 'build-results/build_status.json', state)
    return state


def show_build_status(kit, explicit=None):
    path = Path(explicit) / 'build-state.json' if explicit else kit / 'build-results/build_status.json'
    if path.is_file():
        state = json.loads(path.read_text())
        work = Path(state['work_directory'])
    elif explicit:
        work = Path(explicit)
        state = {'stage': 'unknown', 'work_directory': str(work), 'saved_state_available': False}
    else:
        print('No saved build status. Use --status --resume-work PATH for a legacy build.')
        return
    log = work / 'compile.log'
    if log.is_file():
        stat = log.stat()
        with log.open('rb') as stream:
            stream.seek(max(0, stat.st_size - 8192))
            lines = stream.read().decode('utf-8', errors='replace').splitlines()
        state['last_log_line'] = lines[-1] if lines else None
        state['log_modified_seconds_ago'] = max(0, round(time.time() - stat.st_mtime, 1))
    state['live_process_checked'] = False
    print(json.dumps(state, indent=2))


def emit_new_log(log, offset, pending=''):
    """Stream only newly appended output; never invent compiler progress."""
    with log.open('rb') as stream:
        stream.seek(offset)
        block = stream.read()
        offset = stream.tell()
    if not block:
        return offset, pending, None
    text = pending + block.decode('utf-8', errors='replace')
    lines = text.split('\n')
    pending = lines.pop()
    for line in lines:
        print(line, flush=True)
    return offset, pending, lines[-1] if lines else None


def compiler_args(kit, work, build_id):
    return ['run', '-d', '--pull=never', '--name', 'gauge-runtime-build-' + build_id,
            '--label', 'org.project-gauge.runtime-build=' + build_id,
            '--runtime', 'runc', '--network', 'none', '--read-only',
            '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
            '--cpus', '1', '--memory', '4g', '--memory-swap', '4g',
            '--pids-limit', '256', '--user', '%d:%d' % (os.getuid(), os.getgid()),
            '--env', 'TMPDIR=/work/tmp', '--env', 'CMAKE_BUILD_PARALLEL_LEVEL=1',
            '--mount', 'type=bind,src=%s,dst=/kit,readonly' % kit,
            '--mount', 'type=bind,src=%s,dst=/work' % work,
            '--workdir', '/work', '--entrypoint', '/bin/sh', BASE_IMAGE,
            '/kit/build_inside.sh']


def owned_container(cid, build_id):
    result = docker('container', 'inspect', cid)
    row = json.loads(result.stdout)[0]
    if row.get('Id') != cid or row.get('Config', {}).get('Labels', {}).get(
            'org.project-gauge.runtime-build') != build_id:
        raise RuntimeError('Build container identity mismatch; no container was signalled')
    return row


def compile_runtime(kit, work, build_id):
    cid = docker(*compiler_args(kit, work, build_id)).stdout.strip()
    if not re.fullmatch(r'[0-9a-f]{64}', cid):
        raise RuntimeError('Docker did not return a valid build container ID')
    log = work / 'compile.log'
    logger = None
    try:
        row = owned_container(cid, build_id)
        host = row.get('HostConfig', {})
        if (host.get('Memory') != 4 * GIB or host.get('MemorySwap') != 4 * GIB or
                host.get('NanoCpus') != 1000000000 or host.get('NetworkMode') != 'none' or
                host.get('Runtime') != 'runc' or host.get('Devices') or host.get('DeviceRequests')):
            raise RuntimeError('Docker did not confirm requested compiler isolation/limits')
        with log.open('a') as stream:
            stream.write('\nCompiler attempt ' + build_id + '\n')
            stream.flush()
            offset, pending = log.stat().st_size, ''
            logger = subprocess.Popen(['sudo', '-n', 'docker', 'logs', '--follow', cid],
                                      stdout=stream, stderr=subprocess.STDOUT)
            last_report = last_renew = last_saved = 0.0
            started = time.monotonic()
            last_output, last_line = started, None
            update_build_state(kit, work, build_id, 'compiling', container_id=cid,
                               last_log_line=None, compiler_output_age_seconds=0)
            while True:
                now = time.monotonic()
                offset, pending, line = emit_new_log(log, offset, pending)
                if line is not None:
                    last_output, last_line = now, line
                if now - last_renew > 20:
                    command(['sudo', '-n', '-v'])
                    last_renew = now
                state = owned_container(cid, build_id).get('State', {})
                if not state.get('Running'):
                    if state.get('ExitCode') != 0:
                        logger.wait(timeout=15)
                        offset, pending, line = emit_new_log(log, offset, pending)
                        if pending:
                            print(pending, flush=True)
                        tail = '\n'.join(log.read_text(errors='replace').splitlines()[-40:])
                        if tail:
                            print('Last compiler output:\n' + tail, flush=True)
                        reason = 'Compiler exceeded its 4 GiB memory limit' if state.get('OOMKilled') else 'Compiler failed'
                        raise RuntimeError(reason + '; see ' + str(log))
                    break
                available = memory_available()
                if available < MIN_RUNNING_RAM:
                    raise RuntimeError('Host available RAM fell below 2 GiB; stopping only this compiler container')
                if now - last_saved > 5:
                    update_build_state(kit, work, build_id, 'compiling', container_id=cid,
                                       elapsed_seconds=round(now - started, 1),
                                       available_ram_bytes=available, last_log_line=last_line,
                                       compiler_output_age_seconds=round(now - last_output, 1))
                    last_saved = now
                if now - last_report > 30:
                    print('Build active: %.0f s this attempt; %.2f GiB RAM available; '
                          'last compiler output %.0f s ago. Log: %s' %
                          (now - started, available / GIB, now - last_output, log), flush=True)
                    last_report = now
                time.sleep(1)
            logger.wait(timeout=15)
            offset, pending, line = emit_new_log(log, offset, pending)
            if pending:
                print(pending, flush=True)
            if logger.returncode:
                raise RuntimeError('Build log capture failed; build receipt was not issued')
    finally:
        try:
            row = owned_container(cid, build_id)
            if row.get('State', {}).get('Running'):
                docker('stop', '--time', '5', cid, timeout=20)
            docker('rm', cid, timeout=20)
            update_build_state(kit, work, build_id, 'compiler_stopped',
                               compiler_cleanup_confirmed=True)
        finally:
            if logger is not None and logger.poll() is None:
                logger.terminate()
                try:
                    logger.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    logger.kill()
                    logger.wait(timeout=5)


def validate_build(work):
    cache_path = work / 'build/CMakeCache.txt'
    cache = cache_path.read_text()
    required = {'GGML_CUDA:BOOL': 'ON', 'GGML_CUDA_FA:BOOL': 'ON',
                'CMAKE_CUDA_ARCHITECTURES:STRING': '72',
                'GGML_CUDA_GRAPHS:BOOL': 'OFF', 'GGML_CUDA_NO_VMM:BOOL': 'ON'}
    for key, value in required.items():
        if not re.search(r'^' + re.escape(key + '=' + value) + r'$', cache, re.M):
            raise RuntimeError('Successful build cache did not confirm ' + key + '=' + value)
    flags = work / 'build/ggml/src/ggml-cuda/CMakeFiles/ggml-cuda.dir/flags.make'
    if not flags.is_file() or 'GGML_CUDA_NO_FA' in flags.read_text():
        raise RuntimeError('CUDA compile flags unavailable or explicitly disable Flash Attention')
    binary = work / 'build/bin/llama-server'
    with binary.open('rb') as stream:
        header = stream.read(20)
    if header[:6] != b'\x7fELF\x02\x01' or int.from_bytes(header[18:20], 'little') != 183:
        raise RuntimeError('Output llama-server is not a little-endian ARM64 ELF binary')
    if not os.access(str(binary), os.X_OK):
        raise RuntimeError('Built llama-server is not executable')
    cuda = list((work / 'build/bin').glob('libggml-cuda.so*'))
    if not cuda:
        raise RuntimeError('Built CUDA backend library is missing')
    return {'confirmed_cache_settings': required, 'cuda_no_fa_define_absent': True,
            'llama_server_sha256': sha256(binary),
            'cuda_library_sha256': {p.name: sha256(p) for p in cuda if p.is_file()},
            'runtime_gpu_validation': 'NOT_PERFORMED'}


def package_image(work, build_id, evidence):
    if inspect_image(TAG, missing_ok=True) is not None:
        raise RuntimeError('Candidate tag already exists; it was not overwritten: ' + TAG)
    context = work / ('image-context-' + build_id)
    context.mkdir()
    shutil.copytree(work / 'build/bin', context / 'bin', symlinks=True)
    metadata = context / 'metadata'
    metadata.mkdir()
    shutil.copy2(work / 'build/CMakeCache.txt', metadata / 'CMakeCache.txt')
    shutil.copy2(work / 'build/ggml/src/ggml-cuda/CMakeFiles/ggml-cuda.dir/flags.make', metadata / 'cuda-flags.make')
    (metadata / 'build-evidence.json').write_text(json.dumps(evidence, indent=2) + '\n')
    # Docker COPY owns files as root. Keep the resulting runtime usable by spot.
    for path in context.rglob('*'):
        if path.is_symlink():
            continue
        path.chmod(0o755 if path.is_dir() or os.access(str(path), os.X_OK) else 0o644)
    text = 'FROM ' + BASE_IMAGE + '\n'
    text += 'COPY bin/ /opt/llama.cpp/build/bin/\nCOPY metadata/ /opt/gauge-runtime-build/\n'
    labels = dict(LABELS, **{'org.project-gauge.autowalk-runtime.base-image': BASE_IMAGE,
                            'org.project-gauge.autowalk-runtime.build-id': build_id})
    text += ''.join('LABEL %s=%s\n' % (key, json.dumps(value)) for key, value in labels.items())
    (context / 'Dockerfile').write_text(text)
    print('Compilation completed. Packaging the candidate runtime image offline...', flush=True)
    env = dict(os.environ, DOCKER_BUILDKIT='0')
    # No RUN instructions, GPU access, model weights, downloads or service starts.
    result = command(['sudo', '-n', 'env', 'DOCKER_BUILDKIT=0', 'docker', 'build',
                      '--network=none', '--pull=false', '--memory=4g', '--memory-swap=4g',
                      '--cpu-period=100000', '--cpu-quota=100000', '-t', TAG, str(context)],
                     timeout=600, env=env, check=False)
    (work / 'image-build.log').write_text(result.stdout + result.stderr)
    if result.returncode:
        raise RuntimeError('Candidate image packaging failed; see ' + str(work / 'image-build.log'))
    row = inspect_image(TAG)
    if row.get('Architecture') != 'arm64' or row.get('Os') != 'linux':
        raise RuntimeError('Candidate image platform verification failed')
    for key, value in labels.items():
        if row.get('Config', {}).get('Labels', {}).get(key) != value:
            raise RuntimeError('Candidate runtime label verification failed')
    image_id = row.get('Id', '')
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', image_id):
        raise RuntimeError('Candidate immutable image ID unavailable')
    return image_id, labels


def reuse_receipt(kit, image):
    """An existing tag is reusable only with its matching successful-build record."""
    path = kit / 'build-results/runtime_receipt.json'
    previous_path = PREVIOUS_PILOT_KIT / 'build-results/runtime_receipt.json'
    source_path = path if path.exists() else (previous_path if previous_path.exists() else
                                             LEGACY_KIT / 'build-results/runtime_receipt.json')
    try:
        if source_path.stat().st_size > 512 * 1024:
            raise ValueError('Receipt is too large')
        record = json.loads(source_path.read_text())
        required = {'GGML_CUDA:BOOL': 'ON', 'GGML_CUDA_FA:BOOL': 'ON',
                    'CMAKE_CUDA_ARCHITECTURES:STRING': '72',
                    'GGML_CUDA_GRAPHS:BOOL': 'OFF', 'GGML_CUDA_NO_VMM:BOOL': 'ON'}
        valid = (record.get('schema') == 'project-gauge-ai/runtime-build/1' and
                 record.get('image_id') == image.get('Id') and
                 re.fullmatch(r'sha256:[0-9a-f]{64}', record.get('image_id', '')) and
                 record.get('source_commit') == COMMIT and record.get('base_image_id') == BASE_IMAGE and
                 record.get('bundle_sha256') == BUNDLES and
                 record.get('source_sha256') == BUNDLES['llama.cpp-source.tar.gz'] and
                 record.get('cmake_sha256') == next(v for k, v in BUNDLES.items() if k.endswith('.whl')) and
                 image.get('Architecture') == 'arm64' and image.get('Os') == 'linux' and
                 record.get('build_evidence', {}).get('confirmed_cache_settings') == required and
                 record.get('build_evidence', {}).get('cuda_no_fa_define_absent') is True)
        for key, value in LABELS.items():
            valid = valid and image.get('Config', {}).get('Labels', {}).get(key) == value
            valid = valid and record.get('labels', {}).get(key) == value
        if not valid:
            raise ValueError('Receipt does not match the image and expected build settings')
    except (OSError, ValueError, TypeError, AttributeError):
        raise RuntimeError('Candidate tag exists without a matching verified build receipt; it was not overwritten') from None
    if source_path != path:
        atomic_receipt(path, record)
        print('Imported the matching verified runtime receipt from ' + str(source_path))
    print('EXISTING CANDIDATE BUILD VERIFIED: ' + record['image_id'])
    print('Receipt: ' + str(path))
    print('Compilation skipped. This does not establish GPU readiness or inference success.')
    return record


def atomic_receipt(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name('.runtime-receipt-' + uuid.uuid4().hex)
    fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(str(temporary), str(path))
    finally:
        if temporary.exists():
            temporary.unlink()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data', default='/data/home/spot/autowalk-ai-data')
    parser.add_argument('--source', default='/data/home/spot/coreio-standalone-v2')
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument('--resume-work', help='Resume this verified existing work directory in place')
    choice.add_argument('--fresh', action='store_true', help='Preserve prior work and start a separate build')
    parser.add_argument('--status', action='store_true', help='Read saved build state and last log activity')
    args = parser.parse_args(argv)
    kit = Path(__file__).resolve().parent
    if args.status:
        show_build_status(kit, args.resume_work)
        return 0
    if sys.platform != 'linux' or platform.machine() not in ('aarch64', 'arm64'):
        raise RuntimeError('Run BUILD_RUNTIME.sh on Core I/O (native ARM64 Linux), not the NUC')
    if os.geteuid() == 0:
        raise RuntimeError('Run as spot, without sudo; this script prompts for Docker access')
    for tool in ('sudo', 'docker'):
        if not shutil.which(tool):
            raise RuntimeError('Required host command missing: ' + tool)
    subprocess.run(['sudo', '-v'], check=True)
    original = inspect_image(BASE_IMAGE)
    if original.get('Architecture') != 'arm64' or original.get('Os') != 'linux':
        raise RuntimeError('Pinned existing base image is not ARM64 Linux')
    build_id = uuid.uuid4().hex
    with lifecycle_locks(Path(args.data).resolve(), Path(args.source).resolve()):
        assert_no_model()
        existing = inspect_image(TAG, missing_ok=True)
        if existing is not None:
            reuse_receipt(kit, existing)
            return 0
        if memory_available() < MIN_START_RAM:
            raise RuntimeError('At least 6 GiB available host RAM is required before compiling')
        if shutil.disk_usage(str(kit)).free < MIN_DISK:
            raise RuntimeError('At least 8 GiB free disk space is required')
        work, resume_evidence = choose_resume_work(kit, args.resume_work, args.fresh)
        resumed = work is not None
        if not resumed:
            work = kit / 'work' / build_id
            work.mkdir(parents=True, mode=0o700)
            (work / 'tmp').mkdir(mode=0o700)
        if shutil.disk_usage(str(work)).free < MIN_DISK:
            raise RuntimeError('At least 8 GiB free space is required on the build-work filesystem')
        try:
            if resumed:
                print('RESUMING VERIFIED BUILD: ' + str(work), flush=True)
                print('Existing compiled objects are retained; CMake will build unfinished targets.', flush=True)
                update_build_state(kit, work, build_id, 'resuming', resumed=True,
                                   resume_evidence=resume_evidence)
            else:
                print('Preparing offline build in ' + str(work), flush=True)
                update_build_state(kit, work, build_id, 'preparing', resumed=False)
                extract_sources(kit, work)
            if memory_available() < MIN_START_RAM:
                raise RuntimeError('Host RAM fell below 6 GiB before compiler startup')
            print('Keep this terminal open. If interrupted, rerun this command to resume verified work.', flush=True)
            compile_runtime(kit, work, build_id)
            evidence = validate_build(work)
            update_build_state(kit, work, build_id, 'packaging', build_evidence=evidence)
            image_id, labels = package_image(work, build_id, evidence)
            receipt = {'schema': 'project-gauge-ai/runtime-build/1', 'image_id': image_id,
                       'tag': TAG, 'source_commit': COMMIT, 'base_image_id': BASE_IMAGE,
                       'labels': labels, 'build_id': build_id, 'build_evidence': evidence,
                       'bundle_sha256': BUNDLES, 'source_sha256': BUNDLES['llama.cpp-source.tar.gz'],
                       'cmake_sha256': next(value for name, value in BUNDLES.items() if name.endswith('.whl')),
                       'built_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
                       'work_directory': str(work), 'resumed_prior_work': resumed,
                       'selected': False, 'inference_run': False}
            path = kit / 'build-results/runtime_receipt.json'
            atomic_receipt(path, receipt)
            update_build_state(kit, work, build_id, 'complete', image_id=image_id)
        except KeyboardInterrupt:
            update_build_state(kit, work, build_id, 'interrupted',
                               error='Interrupted by operator or terminal disconnect; work preserved')
            print('Build interrupted. Existing work is preserved in ' + str(work), flush=True)
            raise
        except Exception as error:
            update_build_state(kit, work, build_id, 'failed', error=str(error))
            raise
        print('CANDIDATE RUNTIME BUILT: ' + image_id)
        print('Receipt: ' + str(path))
        print('No model was started or selected. GPU readiness and image inference still require validation.')
    return 0


if __name__ == '__main__':
    def interrupted(signum, frame):
        raise KeyboardInterrupt('Runtime build interrupted')
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, interrupted)
    try:
        sys.exit(main())
    except (Exception, KeyboardInterrupt) as error:
        print('BUILD STOP: ' + str(error), file=sys.stderr)
        sys.exit(1)
