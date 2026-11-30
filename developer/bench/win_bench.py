#!/usr/bin/env python3
"""Run hybrid_bench.py on native Windows (no WSL, no admin rights needed).

Same arguments as hybrid_bench.py:

    python win_bench.py --images D:\\photos --split dev --out runs\\dev_2b.jsonl --model-name "Qwen3-VL 2B"

The reader code is the robot's, unchanged. This launcher only fills three gaps that exist on Windows:

1. ``fcntl`` (file locks) does not exist: a single bench process needs no lock, so a no-op stands in.
2. Windows cannot open a folder to flush it (``os.O_DIRECTORY``): files are still written atomically,
   only the extra folder flush, which matters for power loss on the robot, is skipped.
3. Python on Windows reads text files in the local code page: the bench is restarted in UTF-8 mode so
   the labels (°F, kgf/cm²) read and print correctly.
"""
import os
import subprocess
import sys
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _utf8_restart():
    if sys.flags.utf8_mode:
        return
    env = dict(os.environ, PYTHONUTF8='1', PYTHONIOENCODING='utf-8')
    sys.exit(subprocess.call([sys.executable, '-X', 'utf8', str(Path(__file__).resolve())] + sys.argv[1:], env=env))


def _kit_from_args(argv):
    for i, arg in enumerate(argv):
        if arg == '--kit' and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith('--kit='):
            return arg.split('=', 1)[1]
    return str(HERE.parent.parent / 'app')   # developer/bench -> top folder/app


def _install_stubs():
    if 'fcntl' not in sys.modules:
        try:
            import fcntl  # noqa: F401  (present on Linux/macOS: nothing to do)
        except ImportError:
            stub = types.ModuleType('fcntl')
            stub.LOCK_SH, stub.LOCK_EX, stub.LOCK_NB, stub.LOCK_UN = 1, 2, 4, 8
            stub.flock = lambda fd, op: None
            stub.lockf = lambda fd, op, *a: None
            sys.modules['fcntl'] = stub


def _patch_util(kit):
    sys.path.insert(0, kit)
    from mission_inspection import util
    if hasattr(os, 'O_DIRECTORY'):
        return util
    import tempfile

    def atomic_bytes(path, data):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix='.writing-', dir=str(path.parent))
        try:
            with os.fdopen(fd, 'wb') as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temporary, str(path))
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    util.atomic_bytes = atomic_bytes          # before any other module copies the name with "from .util import"
    return util


def main():
    _utf8_restart()
    _install_stubs()
    _patch_util(_kit_from_args(sys.argv[1:]))
    sys.path.insert(0, str(HERE))
    import hybrid_bench
    sys.argv[0] = str(HERE / 'hybrid_bench.py')
    hybrid_bench.main()


if __name__ == '__main__':
    main()
