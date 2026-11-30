#!/usr/bin/env bash
source "$(dirname "$0")/_common.sh"
if [[ -e /etc/project-gauge-ai/service.json ]]; then
  if [[ $# != 0 ]]; then
    echo 'The installed unattended service uses its protected configuration; PILOT_STATUS.sh accepts no overrides.' >&2
    exit 2
  fi
  exec python3 -I /opt/project-gauge-ai/releases/0.7.0/service_entry.py status --config /etc/project-gauge-ai/service.json
fi
exec "$PYTHON_BIN" -m mission_inspection.pilot status "$@"
