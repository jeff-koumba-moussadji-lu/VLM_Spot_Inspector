"""Prepare native Spot delivery and install the unattended pilot services."""
import argparse
import json
import os
import platform
import subprocess
import sys
from pathlib import Path

from VERIFY_PACKAGE import verify

ROOT = Path(__file__).resolve().parent
DEFAULT_TARGET = '/data/home/spot/Spot_Autowalk_AI_v0.2.0'


def invoke(command, **kwargs):
    return subprocess.run(command, check=True, **kwargs)


def prepare(args):
    if platform.system() != 'Linux' or platform.machine() not in ('arm64', 'aarch64'):
        raise RuntimeError('Prepare on Core I/O as spot, not on the NUC.')
    if os.geteuid() == 0:
        raise RuntimeError('Run as spot without sudo bash; individual Docker operations request access.')
    verify(ROOT)
    target = Path(args.target).expanduser().resolve()
    spool = Path(args.data).expanduser().resolve()
    config = target / 'config/local.json'
    if not config.is_file():
        raise RuntimeError('Configured existing Autowalk installation missing: ' + str(config))
    env = dict(os.environ, MISSION_SPOOL=str(spool), PYTHONDONTWRITEBYTECODE='1', PYTHONNOUSERSITE='1')
    # Native Spot synchronization is the delivery route. Core I/O does not need
    # external DNS, an Orbit token, or direct access to Orbit to prepare or run.
    check = subprocess.run([sys.executable, str(ROOT / 'INSTALL_ON_COREIO.py'), '--target', str(target),
                            '--spool', str(spool), '--check-installed'], env=env)
    if check.returncode not in (0, 3):
        raise RuntimeError('Application verification failed; existing files were preserved.')
    selection = target / 'config/model_runtime.json'
    # A completed, installed selection can be restarted without stopping a healthy
    # model or recompiling. PILOT_START rechecks immutable identity and live profile.
    already_prepared = (check.returncode == 0 and selection.is_file() and
                        not args.fresh and not args.resume_work)
    if not already_prepared:
        if check.returncode == 3:
            # The preimage check above verifies these owned shutdown scripts.
            # Quiesce this package only, before replacing any application code.
            invoke(['bash', str(target / 'STOP.sh')], env=env)
            invoke(['bash', str(target / 'STOP_MODEL.sh'), '--data', str(spool)], env=env)
        # Resolve installation/service conflicts before an expensive native
        # compile. Config, queue and backup stay intact if a later build fails.
        invoke([sys.executable, str(ROOT / 'INSTALL_ON_COREIO.py'), '--target', str(target),
                '--spool', str(spool)], env=env)
    invoke(['bash', str(target / 'CHECK_SDK.sh')], env=env)
    if not already_prepared:
        local = json.loads(config.read_text())
        command = ['bash', str(ROOT / 'runtime/BUILD_RUNTIME.sh'), '--data', str(spool),
                   '--source', str(Path(local['legacy_root']).expanduser().resolve())]
        if args.resume_work:
            command += ['--resume-work', str(Path(args.resume_work).expanduser().resolve())]
        if args.fresh:
            command.append('--fresh')
        print('Preparing the native runtime. This is a one-time compile, not image inference.', flush=True)
        print('Keep this terminal open; rerunning PREPARE_PILOT.sh resumes verified interrupted work.', flush=True)
        invoke(command, env=env)
        invoke([sys.executable, str(ROOT / 'runtime/SELECT_RUNTIME.py'), '--target', str(target),
                '--spool', str(spool)], env=env)
    invoke(['bash', str(ROOT / 'INSTALL_UNATTENDED.sh'), '--application', str(target),
            '--spool', str(spool), '--enable-now'], env=env)
    print('Next: launch the unchanged Autowalk on the tablet. The installed services restart after reboot.', flush=True)
    print('Inspect PILOT_STATUS.sh for real readiness and separate Spot/Orbit delivery evidence.', flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', default=DEFAULT_TARGET)
    parser.add_argument('--data', default=os.environ.get('MISSION_SPOOL', '/data/home/spot/autowalk-ai-data'))
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument('--resume-work')
    choice.add_argument('--fresh', action='store_true')
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        prepare(args)
        return 0
    except KeyboardInterrupt:
        print('Preparation interrupted. Build work and inspection records are preserved.', file=sys.stderr)
        return 130
    except Exception as error:
        print('PREPARATION STOPPED: ' + str(error), file=sys.stderr)
        print('Resolve the reported stage, then rerun PREPARE_PILOT.sh. No pilot success is implied.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
