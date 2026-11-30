#!/usr/bin/env bash
source "$(dirname "$0")/_common.sh"
if [[ -e /etc/project-gauge-ai/service.json ]]; then
  if [[ $# != 0 ]]; then
    echo 'The installed unattended service uses its protected configuration; PILOT_START.sh accepts no overrides.' >&2
    exit 2
  fi
  if ! systemctl is-active --quiet project-gauge-model.service || ! systemctl is-active --quiet project-gauge-pipeline.service || ! systemctl is-active --quiet project-gauge-model-recovery.timer; then
    sudo systemctl start project-gauge-model.service project-gauge-pipeline.service project-gauge-model-recovery.timer
  fi
  exec python3 -I /opt/project-gauge-ai/releases/0.7.0/service_entry.py status --config /etc/project-gauge-ai/service.json
fi
exec "$PYTHON_BIN" -u -m mission_inspection.pilot start "$@"
