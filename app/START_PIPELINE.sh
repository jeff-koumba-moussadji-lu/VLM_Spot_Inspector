#!/usr/bin/env bash
source "$(dirname "$0")/_common.sh"
exec "$PYTHON_BIN" -m mission_inspection start --reader auto --publish-results "$@"
