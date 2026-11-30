#!/usr/bin/env bash
set -Eeuo pipefail
pilot_here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
pilot_kit=${PILOT_KIT:-/data/home/spot/Spot_Autowalk_Pilot_v0.7.0}
if [[ -f "$pilot_here/install_unattended.py" && -f "$pilot_here/PACKAGE_FILES.json" ]]; then
  pilot_kit=$pilot_here
fi
if [[ "$(id -u)" == 0 ]]; then
  exec /usr/bin/python3 -I "$pilot_kit/install_unattended.py" --source "$pilot_kit" "$@"
fi
exec sudo /usr/bin/python3 -I "$pilot_kit/install_unattended.py" --source "$pilot_kit" "$@"
