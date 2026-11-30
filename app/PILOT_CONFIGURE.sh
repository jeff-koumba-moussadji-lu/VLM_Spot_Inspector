#!/usr/bin/env bash
source "$(dirname "$0")/_common.sh"
if [[ "${1:-}" != '--orbit' ]]; then
  echo 'Normal pilot operation uses Spot DAQ and native Orbit synchronization; no Orbit token is required on Core I/O.'
  echo 'One-time robot credential and reboot startup setup: run PREPARE_PILOT.sh from the complete v0.7.0 kit.'
  echo 'Optional direct Orbit API observer setup: bash PILOT_CONFIGURE.sh --orbit (on a host that can reach Orbit).'
  exit 0
fi
shift
exec "$PYTHON_BIN" -m mission_inspection.pilot configure-orbit "$@"
