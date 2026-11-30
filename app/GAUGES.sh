#!/usr/bin/env bash
# Commissioned gauges: list | propose | approve | scale | remove   (bash GAUGES.sh --help)
source "$(dirname "$0")/_common.sh"
exec "$PYTHON_BIN" -m mission_inspection.gauge_registry "$@"
