#!/usr/bin/env bash
# Shared by the scripts in this folder (Linux edition). Reads robot.conf written by CONFIGURE.sh.
set -Eeuo pipefail
KIT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)   # the folder that holds app/, linux/, windows/
[ -f "$KIT/robot.conf" ] && source "$KIT/robot.conf"
if [ -n "${COREIO:-}" ]; then COREIO_USER="${COREIO%@*}"; COREIO_HOST="${COREIO#*@}"; fi   # old style: COREIO=spot@host
COREIO_USER="${COREIO_USER:-spot}"; COREIO_HOST="${COREIO_HOST:-192.168.50.5}"; COREIO_PORT="${COREIO_PORT:-22}"
TARGET="$COREIO_USER@$COREIO_HOST"
REMOTE=/data/home/spot/gauge-ai
KEY="$HOME/.ssh/spot_gauge_ai_ed25519"
mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh"
COMMON=(-o ConnectTimeout=10 -o "UserKnownHostsFile=$KIT/.known_hosts" -o StrictHostKeyChecking=accept-new
        -o ControlMaster=auto -o "ControlPath=$HOME/.ssh/sgai-%C" -o ControlPersist=600)
[ -f "$KEY" ] && COMMON+=(-i "$KEY")
rssh()   { ssh -n -p "$COREIO_PORT" "${COMMON[@]}" "$TARGET" "$@"; }
rssh_t() { ssh -t -p "$COREIO_PORT" "${COMMON[@]}" "$TARGET" "$@"; }
rcp()    { scp -P "$COREIO_PORT" "${COMMON[@]}" "$@"; }          # rcp [-r] LOCAL... :REMOTE_PATH
to()     { printf '%s:%s' "$TARGET" "$1"; }
put_tools() { rssh "mkdir -p $REMOTE/tools" && rcp -q "$KIT/tools/coreio_tools.sh" "$(to "$REMOTE/tools/coreio_tools.sh")"; }
on_coreio() { rssh_t "bash $REMOTE/app/service/coreio.sh $*"; }
tools()     { rssh_t "bash $REMOTE/tools/coreio_tools.sh $*"; }
echo "Robot: ${ROBOT_NAME:-unnamed}  Core I/O: $TARGET port $COREIO_PORT"
