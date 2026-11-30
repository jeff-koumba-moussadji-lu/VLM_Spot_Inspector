"""One-time configuration of the CPU gauge pipeline (no password is stored)."""
import argparse
import ipaddress
import os
import sys
from pathlib import Path

from .operations import DEFAULT_CONFIG
from .util import atomic_json, read_json

EARLIER_READER = Path('/data/home/spot/Spot_Autowalk_AI_v0.2.0')


def build(robot, username, root, vlm_assist=True, legacy_root=None):
    ipaddress.ip_address(robot)
    if not username or any(c.isspace() for c in username):
        raise ValueError('Give the Spot ROBOT account name (not the Core I/O SSH account)')
    root = Path(root)
    if legacy_root is None:
        legacy_root = EARLIER_READER if (EARLIER_READER / 'config/runtime.json').is_file() else root
    legacy_root = Path(legacy_root)
    return {'source': 'daq', 'reader': 'gauge', 'robot': robot, 'username': username,
            'publish_daq': True, 'discover_daq_files': True,
            'gauges': str(root / 'config/gauges.json'), 'bindings': str(root / 'config/bindings.json'),
            'legacy_root': str(legacy_root), 'vlm_assist': bool(vlm_assist),
            'strategy': 'fast', 'timeout': 420, 'interval': 5, 'epoch': 'autowalk-ai-v2'}


def main(argv=None):
    parser = argparse.ArgumentParser(description='Configure the CPU gauge pipeline')
    parser.add_argument('--robot', default='192.168.50.3', help='Spot API address as seen from the Core I/O')
    parser.add_argument('--username', help='Spot robot account used for the data service')
    parser.add_argument('--import-from', dest='import_from',
                        help='Earlier kit directory: take its robot address, account name and commissioned registry')
    parser.add_argument('--config', default=str(DEFAULT_CONFIG))
    parser.add_argument('--vlm-assist', action='store_true', help=argparse.SUPPRESS)   # kept for older scripts
    parser.add_argument('--no-model', action='store_true',
                        help='Classical readers only: never start the local vision-language model')
    parser.add_argument('--legacy-root', help='Directory whose config/runtime.json names the local model (assistant only)')
    parser.add_argument('--replace', action='store_true', help='Replace an existing configuration (the old one is kept as .previous)')
    args = parser.parse_args(argv)
    path = Path(args.config).resolve()
    os.umask(0o077)
    earlier, registry = None, None
    if args.import_from:
        earlier = read_json(Path(args.import_from) / 'config/local.json')
        args.username = args.username or earlier.get('username')
        if args.robot == '192.168.50.3' and earlier.get('robot'):
            args.robot = earlier['robot']
        old_registry = Path(args.import_from) / 'config/gauges.json'
        registry = read_json(old_registry) if old_registry.is_file() else None
    # With the Core I/O payload credential no robot account is needed; the name is then only a label.
    args.username = args.username or 'payload'
    cfg = build(args.robot, args.username, path.parent.parent, not args.no_model, args.legacy_root)
    if path.exists():
        if not args.replace:
            raise FileExistsError('Configuration already exists: %s (add --replace to change it)' % path)
        atomic_json(path.with_name(path.name + '.previous'), read_json(path))
    for name, empty in (('gauges', registry or {'schema': 'project-gauge-ai/gauge-registry/1', 'gauges': []}),
                        ('bindings', {'bindings': []})):
        if not Path(cfg[name]).exists():
            atomic_json(cfg[name], empty)
    if registry is not None:
        from .gauge_registry import load
        print('Imported %d commissioned entr(y/ies) from %s' % (len(load(cfg['gauges'])['gauges']), args.import_from))
    atomic_json(path, cfg)
    print('Saved:', path)
    print('Readers: needle geometry and OCR on the CPU%s.' % (
        ' + the local model, started on demand' if cfg['vlm_assist'] else ', local model switched off'))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError) as error:
        print('ERROR:', error, file=sys.stderr)
        sys.exit(2)
