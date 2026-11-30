#!/usr/bin/env bash
# Confirms that the bundled OpenCV / ONNX text recognition load and work on this machine.
source "$(dirname "$0")/_common.sh"
exec "$PYTHON_BIN" -m mission_inspection.gauge_trial --self-test "$@"
