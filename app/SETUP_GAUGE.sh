#!/usr/bin/env bash
# One-time: bash SETUP_GAUGE.sh --username <Spot robot account> [--robot 192.168.50.3]
source "$(dirname "$0")/_common.sh"
exec "$PYTHON_BIN" -m mission_inspection.gauge_setup "$@"
