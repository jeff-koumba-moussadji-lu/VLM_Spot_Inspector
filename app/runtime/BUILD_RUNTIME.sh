#!/usr/bin/env bash
set -Eeuo pipefail
kit_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
exec python3 "$kit_root/build_runtime.py" "$@"
