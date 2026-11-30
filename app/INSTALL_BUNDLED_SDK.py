"""Install pinned wheel contents locally; no pip, venv, administrator or network required."""
import hashlib
import ast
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
if platform.system() != 'Linux' or platform.machine().lower() not in ('aarch64', 'arm64') or sys.version_info[:2] != (3, 8):
    sys.exit('Bundled SDK targets Linux ARM64 CPython 3.8 only. Use an appropriate SDK-enabled interpreter on other systems.')
manifest = json.loads((root/'sdk_wheels/manifest.json').read_text())
target = root / '.sdk'
if target.exists():
    sys.exit('.sdk already exists. Run CHECK_SDK.sh; no existing installation was overwritten.')
work = Path(tempfile.mkdtemp(prefix='.sdk-install-', dir=str(root)))
try:
    for item in manifest['wheels']:
        wheel = root / 'sdk_wheels' / item['name']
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
                        continue  # No console-script or system install location is needed.
                    parts = parts[2:]
                output = work.joinpath(*parts)
                if output.exists():
                    if output.read_bytes() != archive.read(entry):
                        # The official split bosdyn wheels share a namespace initializer;
                        # some include an extra license comment. Accept only equivalent code.
                        equivalent_namespace = (str(name) == 'bosdyn/__init__.py' and
                            ast.dump(ast.parse(output.read_bytes().decode())) ==
                            ast.dump(ast.parse(archive.read(entry).decode())))
                        if not equivalent_namespace:
                            raise RuntimeError('Conflicting wheel path: ' + str(name))
                    continue
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_bytes(archive.read(entry))
    code = ('import sys; sys.path.insert(0, sys.argv[1]); '
            'import grpc, numpy, PIL, bosdyn.client; '
            'from bosdyn.api import data_acquisition_store_pb2 as p; '
            'assert "captures_from_id" in p.QueryParameters.DESCRIPTOR.fields_by_name; '
            'print("SDK import and capture-query capability checks passed")')
    subprocess.run([sys.executable, '-c', code, str(work)], check=True)
    os.rename(str(work), str(target))
    print('Installed isolated SDK:', target)
    print('SDK 5.1.1 is a bundled client version. CHECK.sh and the first capture verify compatibility with your robot.')
finally:
    if work.exists():
        shutil.rmtree(work)
