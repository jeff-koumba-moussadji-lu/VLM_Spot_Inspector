#!/usr/bin/env bash
# Used by INSTALL_ALL.sh (Linux): the questions, the connection with the Core I/O password
# typed once, and running Core I/O commands that need sudo with that password.
# The password is kept in this script's memory only. It is never saved, never put on a command line, and never
# written to a log.
set -Eeuo pipefail
KIT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
KEY="$HOME/.ssh/spot_gauge_ai_ed25519"
REMOTE=/data/home/spot/gauge-ai
PW=""

step() { printf '\n==== %s\n' "$*"; }
stop() { printf '\nSTOPPED: %s\n' "$*" >&2; exit 1; }

ask_connection() {
  if [ -f "$KIT/robot.conf" ]; then
    # shellcheck disable=SC1091
    source "$KIT/robot.conf"
    local yn; read -r -p "Use the saved robot '${ROBOT_NAME:-?}' (Core I/O ${COREIO_HOST:-?}, port ${COREIO_PORT:-?})? [Y/n] " yn || yn=y
    [[ "$yn" =~ ^[Nn] ]] || return 0
  fi
  echo "How is this computer connected to the robot?"
  echo "  1) Cable in Spot's rear ethernet port (robot 10.0.0.3)"
  echo "  2) The robot's own Wi-Fi (robot 192.168.80.3)"
  echo "  3) The robot is on the site network (you type its IP)"
  echo "  4) The robot's payload network (Core I/O 192.168.50.5, like the NUC)"
  local choice host port name site
  read -r -p "Choice [1-4]: " choice
  case "$choice" in
    1) host=10.0.0.3; port=20022;;
    2) host=192.168.80.3; port=20022;;
    3) read -r -p "Robot IP address: " host; port=20022;;
    4) host=192.168.50.5; port=22;;
    *) stop "answer 1, 2, 3 or 4";;
  esac
  read -r -p "Robot name (label for you, e.g. spot-siteA-01): " name
  read -r -p "Site name (label, e.g. OC19): " site
  cat > "$KIT/robot.conf" <<C
# written by INSTALL_ALL $(date -u +%Y-%m-%dT%H:%M:%SZ); no passwords are stored
ROBOT_NAME='${name//\'/}'
SITE='${site//\'/}'
COREIO_USER=spot
COREIO_HOST='${host//\'/}'
COREIO_PORT=$port
C
  rm -f "$KIT/.known_hosts"
}

ask_password() {
  read -r -s -p "Core I/O password (user spot; typed once, never saved): " PW; echo
  [ -n "$PW" ] || stop "no password given"
}

check_reachable() {   # $1 host  $2 port
  if ! timeout 6 bash -c "exec 3<>/dev/tcp/$1/$2" 2>/dev/null; then
    echo "This computer cannot reach $1 port $2."
    if [ "$1" = 10.0.0.3 ]; then
      echo "For Spot's rear port this computer needs an address in 10.0.0.x. On Linux, for example:"
      echo "    sudo ip addr add 10.0.0.10/24 dev <the cable's network interface, see: ip link>"
    fi
    stop "check the cable or Wi-Fi and the address, then run this again"
  fi
}

connect_with_password() {   # installs a login key with the typed password (asked once); then SSH never asks again
  mkdir -p "$HOME/.ssh"; chmod 700 "$HOME/.ssh"
  [ -f "$KEY" ] || ssh-keygen -q -t ed25519 -N "" -C "spot-gauge-ai@$(hostname)" -f "$KEY"
  # shellcheck disable=SC1091
  source "$KIT/linux/_robot.sh"
  check_reachable "$COREIO_HOST" "$COREIO_PORT"
  close_shared
  local err
  if err=$(ssh -n -o BatchMode=yes -o ControlPath=none -p "$COREIO_PORT" "${COMMON[@]}" "$TARGET" true 2>&1); then
    echo "Login key already accepted by the Core I/O."
    return 0
  fi
  if grep -q 'IDENTIFICATION HAS CHANGED\|Host key verification failed' <<< "$err"; then
    stop "the robot at $COREIO_HOST is not the saved robot '${ROBOT_NAME:-?}' (its Core I/O identity is different). If the cable is now on another robot: run this again and answer n to 'Use the saved robot'. (A Core I/O that was re-flashed also has a new identity: answer n too.)"
  fi
  local ask pub; ask=$(mktemp); pub=$(cat "$KEY.pub")
  printf '#!/bin/sh\nprintf "%%s\\n" "$SGAI_PW"\n' > "$ask"; chmod 700 "$ask"   # the file holds no password
  local runner=(); command -v setsid >/dev/null 2>&1 && runner=(setsid -w)
  SGAI_PW="$PW" SSH_ASKPASS="$ask" SSH_ASKPASS_REQUIRE=force DISPLAY="${DISPLAY:-:0}" "${runner[@]}" \
    ssh -n -o ControlPath=none -o NumberOfPasswordPrompts=1 -o PreferredAuthentications=password,keyboard-interactive \
        -p "$COREIO_PORT" "${COMMON[@]}" "$TARGET" \
        "umask 077; mkdir -p ~/.ssh; grep -qxF '$pub' ~/.ssh/authorized_keys 2>/dev/null || echo '$pub' >> ~/.ssh/authorized_keys" \
    || true
  rm -f "$ask"
  ssh -n -o BatchMode=yes -o ControlPath=none -p "$COREIO_PORT" "${COMMON[@]}" "$TARGET" true 2>/dev/null \
    || stop "the Core I/O did not accept the password for user spot (or SSH login is blocked)"
  echo "Connected; login key installed."
}

put_install_tools() {
  rssh "mkdir -p $REMOTE/tools"
  rcp -q "$KIT/tools/coreio_tools.sh" "$KIT/tools/with_password.sh" "$(to "$REMOTE/tools/")"
}

rsudo() {   # run a Core I/O command whose sudo calls get the typed password (sent on stdin, never on a command line)
  printf '%s\n' "$PW" | ssh -p "$COREIO_PORT" "${COMMON[@]}" "$TARGET" "bash $REMOTE/tools/with_password.sh $*"
}
