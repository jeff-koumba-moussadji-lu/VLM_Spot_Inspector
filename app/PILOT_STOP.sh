#!/usr/bin/env bash
source "$(dirname "$0")/_common.sh"
if [[ -e /etc/project-gauge-ai/service.json ]]; then
  if [[ $# != 0 ]]; then
    echo 'The installed unattended service uses its protected configuration; PILOT_STOP.sh accepts no overrides.' >&2
    exit 2
  fi
  sudo systemctl stop project-gauge-model-recovery.timer
  exec sudo systemctl stop project-gauge-pipeline.service project-gauge-model.service
fi
exec "$PYTHON_BIN" -m mission_inspection.pilot stop "$@"
