#!/usr/bin/env bash
source "$(dirname "$0")/_common.sh"
echo 'Offline unit/integration tests; no robot connection and no model inference.'
exec "$PYTHON_BIN" -m unittest discover -s tests -v
