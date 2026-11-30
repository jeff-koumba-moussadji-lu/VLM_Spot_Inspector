#!/usr/bin/env bash
# Read one image file with the CPU gauge reader. Nothing is queued or published.
#   bash READ_GAUGE_IMAGE.sh /path/to/photo.jpg [--out DIR] [--action "ACTION NAME"]
source "$(dirname "$0")/_common.sh"
exec "$PYTHON_BIN" -m mission_inspection.gauge_trial "$@"
