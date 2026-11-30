#!/usr/bin/env bash
set -Eeuo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
echo 'Read-only model diagnostics. Enter the Core I/O Linux sudo password if prompted.' >&2
sudo -v
exec "${PYTHON:-python3}" "$here/mission_inspection/model_diagnostics.py" --root "$here" "$@"
