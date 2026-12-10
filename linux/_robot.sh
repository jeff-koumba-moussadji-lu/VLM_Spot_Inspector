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
        -o ServerAliveInterval=15 -o ServerAliveCountMax=4
        -o ControlMaster=auto -o "ControlPath=$HOME/.ssh/sgai-%C" -o ControlPersist=120)
[ -f "$KEY" ] && COMMON+=(-i "$KEY")
# The shared connection (ControlMaster) is closed before a new install connects: every robot is 10.0.0.3 on the rear
# port, so after the cable moves to the next robot an open connection would still point at the previous one.
close_shared() { ssh -O exit -p "$COREIO_PORT" "${COMMON[@]}" "$TARGET" >/dev/null 2>&1 || true; }
rssh()   { ssh -n -p "$COREIO_PORT" "${COMMON[@]}" "$TARGET" "$@"; }
rssh_t() { ssh -t -p "$COREIO_PORT" "${COMMON[@]}" "$TARGET" "$@"; }
rcp()    { scp -P "$COREIO_PORT" "${COMMON[@]}" "$@"; }          # rcp [-r] LOCAL... :REMOTE_PATH
to()     { printf '%s:%s' "$TARGET" "$1"; }
put_tools() { rssh "mkdir -p $REMOTE/tools" && rcp -q "$KIT/tools/coreio_tools.sh" "$(to "$REMOTE/tools/coreio_tools.sh")"; }
on_coreio() { rssh_t "bash $REMOTE/app/service/coreio.sh $*"; }
tools()     { rssh_t "bash $REMOTE/tools/coreio_tools.sh $*"; }
type stop >/dev/null 2>&1 || stop() { printf '\nSTOPPED: %s\n' "$*" >&2; exit 1; }

# ---- copying the base: only what the Core I/O still needs, and a stopped copy continues where it stopped
# (a dropped cable or Wi-Fi link costs a retry, not a restart). Needs the login key (installed by CONFIGURE
# or INSTALL_ALL). Without SFTP on the Core I/O it falls back to scp, which restarts a file from zero.
SEND_MODE=sftp
remote_size() { rssh "stat -c %s '$1' 2>/dev/null || echo -1" 2>/dev/null | tr -dc '0-9-' || true; }

send_file() {   # send_file <local file> <remote path> <label>
  local src="$1" dst="$2" label="$3" want have before=-2 stuck=0 batch verb
  want=$(stat -c %s "$src")
  batch=$(mktemp)
  while :; do
    have=$(remote_size "$dst")
    if [ -z "$have" ]; then   # the Core I/O does not answer: wait, never restart the file because of it
      stuck=$((stuck + 1))
      [ "$stuck" -lt 6 ] || { rm -f -- "${batch:?}"; stop "the Core I/O stopped answering while copying $label. Check the cable or Wi-Fi and run this again: the copy continues where it stopped."; }
      echo "  (the Core I/O does not answer; trying again in 10 s)"; sleep 10; continue
    fi
    if [ "$have" = "$want" ]; then rm -f -- "${batch:?}"; echo "  $label: on the Core I/O ($((want / 1000000)) MB)"; return 0; fi
    if [ "$have" = "$before" ]; then stuck=$((stuck + 1)); else stuck=0; fi
    if [ "$stuck" -ge 3 ]; then
      rm -f -- "${batch:?}"
      stop "copying $label keeps failing (connection lost?). Check the cable or Wi-Fi and run this again: the copy continues where it stopped."
    fi
    before=$have
    if [ "$SEND_MODE" = scp ]; then
      echo "  $label: copying $((want / 1000000)) MB (scp; a stopped copy restarts this file)"
      rcp "$src" "$(to "$dst")" || sleep 5
      continue
    fi
    if [ "$have" -gt 0 ] 2>/dev/null && [ "$have" -lt "$want" ]; then
      verb=reput; echo "  $label: continuing at $((have / 1000000)) of $((want / 1000000)) MB"
    else
      verb=put; echo "  $label: copying $((want / 1000000)) MB"
    fi
    printf '@progress\n@%s "%s" "%s"\n' "$verb" "$src" "$dst" > "$batch"
    if ! sftp -q -b "$batch" -P "$COREIO_PORT" "${COMMON[@]}" -o ServerAliveInterval=15 -o ServerAliveCountMax=4 "$TARGET"; then
      if [ "$before" = -1 ] && [ "$(remote_size "$dst")" = -1 ] && [ "$stuck" = 0 ]; then
        echo "  (SFTP is not available on this Core I/O: copying with scp instead, without resume)"
        SEND_MODE=scp
      else
        echo "  $label: the copy stopped; trying again in 5 s"; sleep 5
      fi
    fi
  done
}

local_sha() {   # local_sha <base> <relative path>: checksum of the file, or of its parts (<file>.part00, .part01 ...) joined
  if [ -f "$1/$2" ]; then sha256sum "$1/$2" | cut -d' ' -f1
  else ls -1 "$1/$2".part[0-9]* 2>/dev/null | sort -V | xargs -r cat | sha256sum | cut -d' ' -f1; fi
}

send_base() {   # send_base <base folder>: copies to $REMOTE/base_upload what the Core I/O does not have yet
  local base="$1" up="$REMOTE/base_upload" state rel want parts part total have
  [ -f "$base/SHA256SUMS" ] || stop "$base has no SHA256SUMS: give the VLM_Spot_Inspector_BASE folder"
  rssh "mkdir -p $up"
  rcp -q "$base/SHA256SUMS" "$(to "$up/SHA256SUMS")"
  local needs; needs=$(rssh "bash $REMOTE/tools/coreio_tools.sh base-needs $up/SHA256SUMS") || stop "the Core I/O could not compare the base"
  while read -r state rel; do
    [ "$state" = HAVE ] && echo "  $rel: already on the robot, not copied"
  done <<< "$needs"
  while read -r state rel; do
    [ "$state" = NEED ] || continue
    want=$(tr -d '\r' < "$base/SHA256SUMS" | awk -v r="$rel" '{p=$2; sub(/^\*/, "", p); sub(/^\.\//, "", p)} p == r {print tolower($1); exit}')
    echo "  $rel: checking it on this computer ..."
    [ "$(local_sha "$base" "$rel")" = "$want" ] || stop "$rel in $base is damaged or incomplete (checksum differs, or the file is missing). Copy the package again; CHECK_PACKAGE shows which files are damaged"
    rssh "mkdir -p '$up/$(dirname "$rel")'"
    if [ -f "$base/$rel" ]; then
      send_file "$base/$rel" "$up/$rel" "$rel"
    else
      mapfile -t parts < <(ls -1 "$base/$rel".part[0-9]* | sort -V)
      total=0; for part in "${parts[@]}"; do total=$((total + $(stat -c %s "$part"))); done
      have=$(remote_size "$up/$rel")
      if [ "$have" = "$total" ]; then echo "  $rel: on the Core I/O (joined)"; continue; fi
      for part in "${parts[@]}"; do send_file "$part" "$up/$rel.${part##*.}" "$rel.${part##*.}"; done
    fi
  done <<< "$needs"
}
echo "Robot: ${ROBOT_NAME:-unnamed}  Core I/O: $TARGET port $COREIO_PORT"
