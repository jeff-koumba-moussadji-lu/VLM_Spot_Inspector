#!/usr/bin/env bash
set -Eeuo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
core_host=${1:-192.168.50.5}
if [[ ! "$core_host" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then echo 'Provide the Core I/O IP or hostname.' >&2; exit 2; fi
if [[ ! -f "$here/UPGRADE_MANIFEST.json" ]]; then echo 'Extract the entire ZIP first.' >&2; exit 1; fi
# The manifest lists only release files. Existing config, SDK and data are kept.
# One SSH login streams the source into temporary staging and applies checked files.
tar --exclude='./__pycache__' --exclude='*/__pycache__' --exclude='./.sdk' --exclude='./config/local.json' --exclude='./config/orbit*' -czf - -C "$here" . | ssh "spot@$core_host" 'set -eu; umask 077; stage=$(mktemp -d); trap '\''rm -rf -- "$stage"'\'' EXIT; tar -xzf - -C "$stage"; python3 "$stage/UPGRADE_ON_COREIO.py"'
