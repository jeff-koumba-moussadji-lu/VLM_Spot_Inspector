#!/usr/bin/env bash
set -Eeuo pipefail
source "$(dirname -- "$0")/_common.sh"
exec "$PYTHON_BIN" -m mission_inspection.binding_review "$@"
