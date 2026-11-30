#!/usr/bin/env bash
source "$(dirname "$0")/_common.sh"
bash "$ROOT/START_MODEL_BACKGROUND.sh"
exec "$PYTHON_BIN" -u -m mission_inspection.single_image_trial "$@"
