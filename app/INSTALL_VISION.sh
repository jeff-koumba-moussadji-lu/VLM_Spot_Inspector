#!/usr/bin/env bash
# Unpacks the bundled, checksum-pinned vision wheels into .vision (no pip, no network).
set -Eeuo pipefail
cd "$(dirname "$0")"
exec python3 -I INSTALL_VISION.py "$@"
