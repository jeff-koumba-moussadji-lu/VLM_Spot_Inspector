#!/usr/bin/env bash
set -Eeuo pipefail
pilot_here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
pilot_kit=${PILOT_KIT:-/data/home/spot/Spot_Autowalk_Pilot_v0.7.0}
if [[ -f "$pilot_here/prepare_pilot.py" && -f "$pilot_here/runtime/build_runtime.py" ]]; then
  pilot_kit=$pilot_here
fi
export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
exec python3 -u "$pilot_kit/prepare_pilot.py" "$@"
