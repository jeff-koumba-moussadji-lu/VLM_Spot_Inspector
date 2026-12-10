#!/usr/bin/env bash
# Runs ON THE CORE I/O. The scripts in the kit's top folder call this over SSH.
#   coreio.sh install | start | stop | restart | status | results | uninstall | save-account | logs
set -Eeuo pipefail
HOME_DIR=/data/home/spot/gauge-ai          # everything lives on /data: the only place that survives a power cycle
APP="$HOME_DIR/app"
CONFIG="$HOME_DIR/config/local.json"
DATA="${MISSION_SPOOL:-/data/home/spot/autowalk-ai-data}"
NAME=spot-gauge-ai
MODEL_NAME=gauge-ai-vlm
DEFAULT_IMAGE=inspection-qwen:xavier-r35.4.1-coreio2
PY=/usr/bin/python3
export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1 MISSION_SPOOL="$DATA"

say() { printf '%s\n' "$*"; }
die() { printf 'STOPPED: %s\n' "$*" >&2; exit 1; }
py() { ( cd "$APP" && PYTHONPATH="$APP/.sdk" "$PY" "$@" ); }

pick_image() {
  # any local image that has chroot can host the boot service; the model image is tried first
  local image
  for image in "$DEFAULT_IMAGE" $(sudo docker images --format '{{.Repository}}:{{.Tag}}' | grep -v '<none>' || true); do
    if sudo docker run --rm --pull never --entrypoint /usr/sbin/chroot "$image" --version >/dev/null 2>&1; then
      printf '%s' "$image"; return 0
    fi
  done
  return 1
}

boot_args() {
  printf '%s\n' /host /usr/bin/env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    LANG=C.UTF-8 PYTHONUNBUFFERED=1 PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1 \
    "PYTHONPATH=$APP:$APP/.sdk" "MISSION_SPOOL=$DATA" \
    "$PY" -m mission_inspection.service --kit "$APP" --data "$DATA" --config "$CONFIG" --user spot
}

# "$HOME_DIR/previous" is the version ROLLBACK goes back to. Installing the SAME version again (a second run, or a run
# after a stop) must not put the copy being reinstalled there and lose the older one, so only a different version is
# kept, and an installed copy without a VERSION file (unfinished) never replaces it. Installing a different version
# keeps the one installed now.
keep_previous() {
  local incoming="$1" now new back
  [[ -d "$APP" ]] || return 0
  now=$(tr -d '[:space:]' < "$APP/VERSION" 2>/dev/null || true)
  new=$(tr -d '[:space:]' < "$incoming/VERSION" 2>/dev/null || true)
  if [[ -d "$HOME_DIR/previous" && ( -z "$now" || "$now" == "$new" ) ]]; then
    back=$(tr -d '[:space:]' < "$HOME_DIR/previous/VERSION" 2>/dev/null || true)
    rm -rf "$APP"
    if [[ -z "$now" ]]; then say "The installed copy has no version (an unfinished install?); it is replaced. ROLLBACK still goes back to ${back:-?} ($HOME_DIR/previous)"
    else say "Installing ${new} again; ROLLBACK still goes back to ${back:-?} ($HOME_DIR/previous)"; fi
  else
    rm -rf "$HOME_DIR/previous"; mv "$APP" "$HOME_DIR/previous"
    say "Previous version ${now:-?} kept at $HOME_DIR/previous ($(date -u +%Y%m%dT%H%M%SZ)); ROLLBACK goes back to it"
  fi
}

cmd_install() {
  local incoming="$HOME_DIR/incoming/app" image root
  [[ -d "$incoming/mission_inspection" ]] || die "No new kit under $incoming (run INSTALL.sh from the NUC)"
  findmnt -n /data >/dev/null || die '/data is not a mounted volume on this machine; is this the Core I/O?'
  "$PY" -c 'import sys; assert sys.version_info[:2] >= (3, 8), sys.version' || die 'Python 3.8 or newer is required'
  say '== 1/6 Docker access (your Core I/O password may be asked once)'
  sudo -v || die 'sudo is required to create the boot service'
  root=$(sudo docker info --format '{{.DockerRootDir}}')
  case "$root" in /data/*|/persist/*) say "Docker keeps its containers on $root (survives power cycles)";;
    *) say "WARNING: Docker root is $root. If it is not on /data or /persist the service will not come back after a reboot.";; esac
  say '== 2/6 stop any earlier pipeline'
  sudo docker rm -f "$NAME" "$MODEL_NAME" >/dev/null 2>&1 || true
  sudo systemctl disable --now spot-gauge-inspection-v09.service spot-gauge-model-v09.service >/dev/null 2>&1 || true
  for old in "$APP" /data/home/spot/Spot_Autowalk_Pilot_v0.7.0 /data/home/spot/Spot_Autowalk_Pilot_v0.6.0; do
    [[ -f "$old/STOP.sh" ]] && ( cd "$old" && bash STOP.sh >/dev/null 2>&1 ) || true
  done
  say '== 3/6 put the new version in place'
  keep_previous "$incoming"
  mv "$incoming" "$APP"; rmdir "$HOME_DIR/incoming" 2>/dev/null || true
  mkdir -p "$HOME_DIR/config" "$DATA"; chmod 700 "$HOME_DIR/config"
  say '== 4/6 libraries bundled with the kit (no internet needed)'
  ( cd "$APP" && "$PY" VERIFY_PACKAGE.py && "$PY" INSTALL_BUNDLED_SDK.py && "$PY" -I INSTALL_VISION.py ) || die 'Library installation failed; nothing was started'
  ( cd "$APP" && bash CHECK_VISION.sh ) || die 'The reader self-test failed; nothing was started'
  say '== 5/6 settings'
  if [[ ! -f "$CONFIG" ]]; then
    local import=()
    for old in /data/home/spot/Spot_Autowalk_Pilot_v0.7.0 /data/home/spot/Spot_Autowalk_Pilot_v0.6.0; do
      if [[ -f "$old/config/local.json" ]]; then import=(--import-from "$old"); break; fi
    done
    py -m mission_inspection.gauge_setup --config "$CONFIG" ${import[@]+"${import[@]}"}
  else
    say "Keeping $CONFIG"
  fi
  say '== 6/6 boot service'
  image=$(pick_image) || die 'No local Docker image can host the boot service'
  mapfile -t args < <(boot_args)
  sudo docker run --rm --pull never --pid host --network host -v /:/host --entrypoint /usr/sbin/chroot "$image" \
    /host "$PY" -c 'import sys; print("host Python reachable from the service:", sys.version.split()[0])' \
    || die 'The boot service cannot reach the host Python; nothing was started'
  sudo docker run -d --name "$NAME" --restart unless-stopped --pull never --pid host --network host \
    --log-driver json-file --log-opt max-size=5m --log-opt max-file=2 -v /:/host --entrypoint /usr/sbin/chroot "$image" "${args[@]}" >/dev/null
  say "Boot service created from image $image. It starts by itself every time the robot powers up."
  sleep 20
  cmd_status
  say ''
  say 'INSTALLED. You can disconnect. Run a mission from Orbit; each inspection gets its reading card.'
}

cmd_start()   { sudo docker start "$NAME" >/dev/null && say 'Started. It will also start after every power-up.'; }
cmd_stop()    { sudo docker stop --time 60 "$NAME" >/dev/null && sudo docker rm -f "$MODEL_NAME" >/dev/null 2>&1 || true
                say 'Stopped. It stays off (also after a reboot) until START is run. Photos and results are kept.'; }
cmd_restart() { sudo docker restart --time 60 "$NAME" >/dev/null && say 'Restarted.'; }
cmd_logs()    {   # never asks for a password (1.6.5): a prompt inside SUPPORT's captured output can echo what is typed
  sudo -n docker logs --tail 40 "$NAME" 2>&1 || say "(container log skipped: it needs sudo; the service log follows)"
  tail -n 40 "$DATA/logs/service-session.log" 2>/dev/null || true; }
cmd_status()  { py -m mission_inspection.service_report status --data "$DATA" --config "$CONFIG"
                if sudo -n true 2>/dev/null; then
                  say "Boot service container: $(sudo docker inspect -f '{{.State.Status}} (restart policy {{.HostConfig.RestartPolicy.Name}})' "$NAME" 2>/dev/null || echo 'not installed')"
                fi; }
cmd_results() { py -m mission_inspection.service_report results --data "$DATA" "$@"; }
cmd_uninstall() {
  sudo docker rm -f "$NAME" "$MODEL_NAME" >/dev/null 2>&1 || true
  say "Removed the boot service. Nothing else on the robot was changed."
  say "Kept: the program in $HOME_DIR and the photos and results in $DATA. Delete those two folders to remove everything."
}
cmd_live_test() { py -m mission_inspection --data "$DATA" live-test "$@"; }
cmd_save_account() { py -m mission_inspection.service_report save-account --config "$CONFIG"; }

case "${1:-}" in
  install) cmd_install;; start) cmd_start;; stop) cmd_stop;; restart) cmd_restart;; status) cmd_status;;
  results) shift; cmd_results "$@";; live-test) shift; cmd_live_test "$@";; uninstall) cmd_uninstall;; save-account) cmd_save_account;; logs) cmd_logs;;
  *) die 'use: install | start | stop | restart | status | results | live-test | uninstall | save-account | logs';;
esac
