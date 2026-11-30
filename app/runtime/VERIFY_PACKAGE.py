"""Verify distributed files without importing or executing the payload."""
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def verify(root=ROOT):
    manifest = json.loads((root / 'PACKAGE_FILES.json').read_text())
    for relative, expected in manifest['files'].items():
        path = root / relative
        if path.is_symlink() or path.resolve().parent == root.parent or not path.is_file():
            raise ValueError('Missing or non-regular package file: ' + relative)
        try:
            path.resolve().relative_to(root.resolve())
        except ValueError:
            raise ValueError('Invalid package path') from None
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(chunk)
        if digest.hexdigest() != expected:
            raise ValueError('Package checksum mismatch: ' + relative)
    print('Runtime repair package checksums verified.')


if __name__ == '__main__':
    verify()
