#!/usr/bin/env python3
"""Opens the base files and checks that they are complete, independently of any checksum list.

    python3 -I tools/check_base_files.py <base folder>             image + models (2 to 4 minutes for 10 GB)
    python3 -I tools/check_base_files.py --models-only <base folder>   models only (seconds)

Docker image (image/*.tar.gz, whole or in .partNN): reads the whole gzip stream (a cut file fails here), then checks
what `docker load` checks on the robot: manifest.json names the image, the config file has the checksum in its name,
and every layer inside has the checksum the config lists for it (rootfs.diff_ids). BASE_INFO.txt (written on the
robot at export time) gives the image id: it must be the config's checksum.
Model files (models/**/*.gguf): reads the GGUF header and the tensor list, and checks the file is long enough to hold
every tensor (a cut download is too short).
Writes nothing. Prints OK / PROBLEM lines; exit code 1 when there is a problem. Python 3.6+, standard library only.
"""
import gzip
import hashlib
import json
import os
import re
import struct
import sys
import tarfile
import time
import zlib

IMAGE_TAG = 'inspection-qwen:xavier-r35.4.1-coreio2'
CHUNK = 4 << 20
problems = []


def ok(text):
    print('  OK       ' + text, flush=True)


def problem(text):
    print('  PROBLEM  ' + text, flush=True)
    problems.append(text)


def pieces(path):
    """The file itself, or its parts <file>.part00, .part01 ... in order (as cut for a FAT32 USB drive)."""
    if os.path.isfile(path):
        return [path]
    folder, leaf = os.path.split(path)
    if not os.path.isdir(folder):
        return []
    found = []
    for name in os.listdir(folder):
        tail = name[len(leaf) + 5:]
        if name.startswith(leaf + '.part') and tail.isdigit():
            found.append((int(tail), os.path.join(folder, name)))
    return [p for _, p in sorted(found)]


class Chain:
    """Reads several files as one stream."""

    def __init__(self, paths):
        self.paths = list(paths)
        self.size = sum(os.path.getsize(p) for p in self.paths)
        self.done = 0
        self.current = None

    def read(self, n=-1):
        out = b''
        while n < 0 or len(out) < n:
            if self.current is None:
                if not self.paths:
                    break
                self.current = open(self.paths.pop(0), 'rb')
            block = self.current.read(CHUNK if n < 0 else n - len(out))
            if not block:
                self.current.close()
                self.current = None
                continue
            out += block
            self.done += len(block)
        return out

    def close(self):
        if self.current is not None:
            self.current.close()


# ---------------------------------------------------------------- Docker image
def hex_in(name):
    m = re.search(r'([0-9a-f]{64})', name or '')
    return m.group(1) if m else None


def check_image(base, rel):
    files = pieces(os.path.join(base, rel))
    if not files:
        problem(rel + ' is not in the base folder')
        return
    raw = Chain(files)
    total = raw.size
    print('  ...      {} ({} MB): opening every layer, 1 to 3 minutes'.format(rel, total // 1000000), flush=True)
    shas, small, links = {}, {}, {}
    started = shown = time.time()
    try:
        gz = gzip.GzipFile(fileobj=raw, mode='rb') if rel.endswith('.gz') else raw
        with tarfile.open(fileobj=gz, mode='r|') as tar:
            for member in tar:
                name = member.name.lstrip('./')
                if member.issym() or member.islnk():
                    target = member.linkname
                    if member.issym():
                        target = os.path.normpath(os.path.join(os.path.dirname(name), target))
                    links[name] = target.lstrip('./')
                    continue
                if not member.isfile():
                    continue
                handle = tar.extractfile(member)
                digest, keep = hashlib.sha256(), member.size <= (4 << 20)
                kept = []
                while True:
                    block = handle.read(CHUNK)
                    if not block:
                        break
                    digest.update(block)
                    if keep:
                        kept.append(block)
                    if time.time() - shown > 10:
                        shown = time.time()
                        print('           {}% read'.format(100 * raw.done // max(total, 1)), flush=True)
                shas[name] = digest.hexdigest()
                if keep:
                    small[name] = b''.join(kept)
        while gz.read(CHUNK):   # to the end of the gzip stream: checks its length and CRC
            pass
    except (EOFError, OSError, tarfile.TarError, zlib.error) as exc:
        problem('{}: the file is cut or damaged ({}). Copy it again from the NUC; if the NUC copy also fails, '
                'export the base again from the pilot robot (EXPORT_BASE).'.format(rel, exc))
        return
    finally:
        raw.close()

    def sha_of(name):
        seen = 0
        while name in links and seen < 20:
            name, seen = links[name], seen + 1
        return shas.get(name)

    if 'manifest.json' not in small:
        problem(rel + ': no manifest.json inside: this is not a complete `docker save` file')
        return
    try:
        manifest = json.loads(small['manifest.json'].decode('utf-8'))
    except ValueError:
        problem(rel + ': manifest.json inside cannot be read')
        return
    entry = next((e for e in manifest if IMAGE_TAG in (e.get('RepoTags') or [])), None)
    if entry is None:
        problem('{}: the image inside is not {} (tags: {})'.format(
            rel, IMAGE_TAG, ', '.join(t for e in manifest for t in (e.get('RepoTags') or [])) or 'none'))
        entry = manifest[0] if manifest else {}
    else:
        ok('{}: image {}'.format(rel, IMAGE_TAG))
    config_name = (entry.get('Config') or '').lstrip('./')
    config_hex = hex_in(config_name)
    if config_name not in small:
        problem('{}: the image config {} is missing inside'.format(rel, config_name or '?'))
        return
    if hashlib.sha256(small[config_name]).hexdigest() != config_hex:
        problem('{}: the image config is damaged (its checksum is not the one in its name)'.format(rel))
        return
    info = os.path.join(base, 'BASE_INFO.txt')
    if os.path.isfile(info):
        with open(info, encoding='utf-8', errors='replace') as f:
            robot_id = hex_in(next((l for l in f if l.startswith('image ')), ''))
        if robot_id and robot_id != config_hex:
            problem('{}: image id {} is not the one recorded on the robot at export ({}, BASE_INFO.txt)'.format(
                rel, config_hex[:12], robot_id[:12]))
        elif robot_id:
            ok('{}: image id sha256:{}... is the one the pilot robot had (BASE_INFO.txt)'.format(rel, config_hex[:12]))
    try:
        diff_ids = [hex_in(d) for d in json.loads(small[config_name].decode('utf-8'))['rootfs']['diff_ids']]
    except (ValueError, KeyError, TypeError):
        problem(rel + ': the image config has no layer list (rootfs.diff_ids)')
        return
    layers = [l.lstrip('./') for l in (entry.get('Layers') or [])]
    if len(layers) != len(diff_ids):
        problem('{}: {} layers inside, the image lists {}'.format(rel, len(layers), len(diff_ids)))
        return
    bad = [i + 1 for i, (layer, want) in enumerate(zip(layers, diff_ids)) if sha_of(layer) != want]
    if bad:
        problem('{}: layer(s) {} of {} missing or damaged'.format(rel, ', '.join(map(str, bad)), len(layers)))
    else:
        ok('{}: all {} layers complete, each with the checksum the image lists ({:.0f} s)'.format(
            rel, len(layers), time.time() - started))


# ---------------------------------------------------------------- GGUF model files
GGML_SIZES = {  # type id: (bytes per block, values per block)
    0: (4, 1), 1: (2, 1), 2: (18, 32), 3: (20, 32), 6: (22, 32), 7: (24, 32), 8: (34, 32),
    10: (84, 256), 11: (110, 256), 12: (144, 256), 13: (176, 256), 14: (210, 256), 15: (292, 256),
    24: (1, 1), 25: (2, 1), 26: (4, 1), 27: (8, 1), 28: (8, 1), 30: (2, 1),
}
SCALAR = {0: '<B', 1: '<b', 2: '<H', 3: '<h', 4: '<I', 5: '<i', 6: '<f', 7: '<?', 10: '<Q', 11: '<q', 12: '<d'}


class Reader:
    def __init__(self, stream):
        self.s, self.pos = stream, 0

    def take(self, n):
        data = self.s.read(n)
        if len(data) != n:
            raise EOFError('file ends inside the header')
        self.pos += n
        return data

    def num(self, fmt):
        return struct.unpack(fmt, self.take(struct.calcsize(fmt)))[0]

    def text(self):
        n = self.num('<Q')
        if n > (1 << 24):
            raise ValueError('header damaged')
        return self.take(n).decode('utf-8', 'replace')

    def value(self, kind):
        if kind == 8:
            return self.text()
        if kind == 9:
            inner, count = self.num('<I'), self.num('<Q')
            if count > (1 << 26):
                raise ValueError('header damaged')
            if inner in SCALAR:   # skip numbers quickly
                self.take(struct.calcsize(SCALAR[inner]) * count)
                return None
            for _ in range(count):
                self.value(inner)
            return None
        if kind in SCALAR:
            return self.num(SCALAR[kind])
        raise ValueError('unknown value type {}'.format(kind))


def check_gguf(base, rel):
    files = pieces(os.path.join(base, rel))
    if not files:
        problem(rel + ' is not in the base folder')
        return
    stream = Chain(files)
    size = stream.size
    try:
        r = Reader(stream)
        if r.take(4) != b'GGUF':
            problem(rel + ': not a GGUF model file (wrong start)')
            return
        version = r.num('<I')
        tensors, kvs = r.num('<Q'), r.num('<Q')
        if version < 2 or tensors > 100000 or kvs > 100000:
            problem(rel + ': GGUF header damaged')
            return
        alignment = 32
        for _ in range(kvs):
            key = r.text()
            value = r.value(r.num('<I'))
            if key == 'general.alignment' and value:
                alignment = int(value)
        end, unknown = 0, 0
        for _ in range(tensors):
            r.text()
            dims = [r.num('<Q') for _ in range(r.num('<I'))]
            kind, offset = r.num('<I'), r.num('<Q')
            count = 1
            for d in dims:
                count *= d
            if kind in GGML_SIZES:
                block, per = GGML_SIZES[kind]
                end = max(end, offset + count // per * block)
            else:
                unknown += 1
                end = max(end, offset + 1)
        start = (r.pos + alignment - 1) // alignment * alignment
        need = start + end
    except (EOFError, ValueError, struct.error) as exc:
        problem('{}: cannot read its header ({}): cut or damaged file'.format(rel, exc))
        return
    finally:
        stream.close()
    if size < need:
        problem('{}: cut: {:,} bytes, its {} tensors need {:,} bytes. Copy it again.'.format(rel, size, tensors, need))
    else:
        ok('{}: complete GGUF v{}, {} tensors, {} MB'.format(rel, version, tensors, size // 1000000)
           + (' ({} of unknown type, checked by start only)'.format(unknown) if unknown else ''))


def listed(base):
    sums = os.path.join(base, 'SHA256SUMS')
    out = []
    if os.path.isfile(sums):
        with open(sums, encoding='utf-8', errors='replace') as f:
            for line in f:
                m = re.match(r'^([0-9a-fA-F]{64})\s+\*?(?:\./)?(\S+)\s*$', line.strip())
                if m:
                    out.append(m.group(2))
    return out


def main(argv):
    models_only = '--models-only' in argv
    args = [a for a in argv if not a.startswith('--')]
    if len(args) != 1 or not os.path.isdir(args[0]):
        print(__doc__)
        return 2
    base = args[0]
    names = listed(base) or ['image/inspection-qwen_xavier-r35.4.1-coreio2.tar.gz']
    for rel in names:
        if rel.endswith('.gguf'):
            check_gguf(base, rel)
    if not models_only:
        for rel in names:
            if rel.endswith('.tar.gz') or rel.endswith('.tar'):
                check_image(base, rel)
    if problems:
        print('BASE FILES: {} problem(s)'.format(len(problems)))
        return 1
    print('BASE FILES: complete')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
