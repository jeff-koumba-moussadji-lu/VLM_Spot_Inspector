"""Unpack the pinned vision wheels into .vision; no pip, venv, administrator or network required.

The gauge reader needs OpenCV and the ONNX text-recognition runtime. They are
bundled as official PyPI wheels for Linux ARM64 CPython 3.8 (the Core I/O), each
pinned by SHA-256 in vision_wheels/manifest.json. numpy and Pillow come from the
already-bundled .sdk. Nothing outside this kit directory is written.
"""
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

root = Path(__file__).resolve().parent


def main(argv):
    source = root / 'vision_wheels'
    foreign = False
    arguments = list(argv)
    while arguments:
        option = arguments.pop(0)
        if option == '--wheels' and arguments:        # test hook: another pinned wheel set
            source, foreign = Path(arguments.pop(0)).resolve(), True
        else:
            sys.exit('Usage: INSTALL_VISION.py [--wheels DIRECTORY_WITH_manifest.json]')
    arm = platform.system() == 'Linux' and platform.machine().lower() in ('aarch64', 'arm64')
    if not foreign and (not arm or sys.version_info[:2] != (3, 8)):
        sys.exit('The bundled vision wheels target Linux ARM64 CPython 3.8 only (the Core I/O).')
    manifest = json.loads((source / 'manifest.json').read_text())
    target = root / '.vision'
    if target.exists():
        sys.exit('.vision already exists. Run CHECK_VISION.sh; no existing installation was overwritten.')
    work = Path(tempfile.mkdtemp(prefix='.vision-install-', dir=str(root)))
    try:
        for item in manifest['wheels']:
            wheel = source / item['name']
            if hashlib.sha256(wheel.read_bytes()).hexdigest() != item['sha256']:
                raise RuntimeError('Wheel checksum mismatch: ' + wheel.name)
            with zipfile.ZipFile(wheel) as archive:
                for entry in archive.infolist():
                    if entry.is_dir():
                        continue
                    name = PurePosixPath(entry.filename)
                    if name.is_absolute() or '..' in name.parts:
                        raise RuntimeError('Invalid wheel path')
                    parts = name.parts
                    if parts[0].endswith('.data'):
                        if len(parts) < 3 or parts[1] not in ('purelib', 'platlib'):
                            continue          # no console script or system location is needed
                        parts = parts[2:]
                    output = work.joinpath(*parts)
                    data = archive.read(entry)
                    if output.exists():
                        if output.read_bytes() != data:
                            raise RuntimeError('Conflicting wheel path: ' + str(name))
                        continue
                    output.parent.mkdir(parents=True, exist_ok=True)
                    output.write_bytes(data)
                    if entry.external_attr >> 16 & 0o111:
                        output.chmod(0o755)
        paths = [str(work), str(root)] + ([str(root / '.sdk')] if (root / '.sdk').is_dir() else [])
        code = ('import sys; sys.path[:0] = sys.argv[1:]; '
                'import numpy, PIL, cv2, onnxruntime, pyclipper, shapely, yaml, rapidocr_onnxruntime; '
                'from gauge_reader import ocr; r = ocr.self_test(); '
                'assert r.get("ready") is True, r; '
                'print("OpenCV", cv2.__version__, "| onnxruntime", onnxruntime.__version__, '
                '"| text recognition read the test card:", r["read"])')
        environment = dict(os.environ, PYTHONNOUSERSITE='1', PYTHONDONTWRITEBYTECODE='1', OMP_NUM_THREADS='2')
        subprocess.run([sys.executable, '-c', code] + paths, check=True, env=environment)
        os.rename(str(work), str(target))
        print('Installed isolated vision libraries:', target)
    finally:
        if work.exists():
            shutil.rmtree(work)


if __name__ == '__main__':
    main(sys.argv[1:])
