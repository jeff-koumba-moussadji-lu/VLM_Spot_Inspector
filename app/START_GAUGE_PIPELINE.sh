#!/usr/bin/env bash
# Capture -> CPU gauge reading -> marked image + JSON + metadata on the original Spot action.
# No language model is started or required.
source "$(dirname "$0")/_common.sh"
exec "$PYTHON_BIN" -m mission_inspection start --reader gauge --publish-results "$@"
