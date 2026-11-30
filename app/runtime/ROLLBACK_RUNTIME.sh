#!/usr/bin/env bash
set -Eeuo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
echo 'Stop the managed model with STOP_MODEL.sh before restoring the previous runtime selection.'
sudo -v
exec python3 "$here/SELECT_RUNTIME.py" --restore
