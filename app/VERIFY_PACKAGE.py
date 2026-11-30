"""Verify the complete offline pilot kit before deployment or preparation."""
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def verify(root=ROOT):
    root = Path(root).resolve()
    document = json.loads((root / 'PACKAGE_FILES.json').read_text())
    if document.get('schema') != 'project-gauge-ai/package/1' or not document.get('files'):
        raise ValueError('Invalid package inventory')
    for relative, expected in document['files'].items():
        part = Path(relative)
        path = root / part
        if (part.is_absolute() or '..' in part.parts or path.is_symlink() or
                path.resolve() != path or not path.is_file()):
            raise ValueError('Invalid package file: ' + relative)
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(block)
        if digest.hexdigest() != expected:
            raise ValueError('Package checksum mismatch: ' + relative)
    print('Pilot package checksums verified.', flush=True)


if __name__ == '__main__':
    verify()
