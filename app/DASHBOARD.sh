#!/usr/bin/env bash
source "$(dirname "$0")/_common.sh"
exec "$PYTHON_BIN" -m mission_inspection serve --port 18783 "$@"
