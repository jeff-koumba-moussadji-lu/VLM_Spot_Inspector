#!/usr/bin/env bash
# One command for a technician (Linux): answer the questions, then everything installs by itself:
# connection + login key, check, base (Docker image + model files), program + boot service, site table, STATUS.
#     bash linux/INSTALL_ALL.sh
# The Core I/O password is typed once and never saved. About 1 hour on a new robot (mostly copying the base),
# a few minutes on a robot that already has the base. Running it again is safe: finished parts are skipped.
source "$(dirname -- "$0")/_install_common.sh"

echo "VLM_Spot_Inspector $(cat "$KIT/app/VERSION"): install everything on one robot"
echo
ask_connection

# base folder: needed only if the robot does not have the image and model files yet
BASE=""
for c in "$KIT/VLM_Spot_Inspector_BASE" "$(dirname "$KIT")/VLM_Spot_Inspector_BASE" "$HOME/VLM_Spot_Inspector_BASE" "$HOME/Downloads/VLM_Spot_Inspector_BASE" \
         "$HOME"/OneDrive*/VLM_Spot_Inspector_BASE "$HOME"/Robot_Backup_*/VLM_Spot_Inspector_BASE; do
  [ -f "$c/SHA256SUMS" ] && { BASE="$c"; break; }
done
read -r -p "Base folder (VLM_Spot_Inspector_BASE) [${BASE:-none found; Enter = robot already has it}]: " ans || ans=""
[ -n "$ans" ] && BASE="${ans/#\~/$HOME}"
if [ -n "$BASE" ]; then [ -f "$BASE/SHA256SUMS" ] || stop "$BASE has no SHA256SUMS: give the VLM_Spot_Inspector_BASE folder"; fi

# site table: the one named in sites/DEFAULT is used without asking (technicians choose nothing); otherwise a choice
SITES=(); for d in "$KIT"/sites/*/; do n=$(basename "$d"); [ "$n" != TEMPLATE ] && [ -f "$d/assets.csv" ] && SITES+=("$n"); done
TABLE=""
DEFAULT_SITE=""
[ -f "$KIT/sites/DEFAULT" ] && DEFAULT_SITE=$(tr -d '\r' < "$KIT/sites/DEFAULT" | head -1 | tr -d '[:space:]')
if [ -n "$DEFAULT_SITE" ]; then
  [ -f "$KIT/sites/$DEFAULT_SITE/assets.csv" ] || stop "sites/DEFAULT names $DEFAULT_SITE, which has no assets.csv: use the full package again"
  TABLE="$KIT/sites/$DEFAULT_SITE/assets.csv"
  echo "Asset table: sites/$DEFAULT_SITE/assets.csv (the package's table)"
elif [ ${#SITES[@]} -gt 0 ]; then
  echo "Asset table for this site (optional, raises accuracy):"
  echo "  0) none"
  for i in "${!SITES[@]}"; do echo "  $((i+1))) sites/${SITES[$i]}/assets.csv"; done
  read -r -p "Choice [0]: " t || t=0
  if [ -n "${t:-}" ] && [ "$t" != 0 ]; then
    [ "$t" -ge 1 ] 2>/dev/null && [ "$t" -le ${#SITES[@]} ] || stop "answer a number from the list"
    TABLE="$KIT/sites/${SITES[$((t-1))]}/assets.csv"
  fi
fi
ask_password
echo
echo "Starting. You can leave it running; it ends with RUNNING or with a clear message."

step "1/6 Connecting"
connect_with_password
put_install_tools

step "2/6 Checking the Core I/O (changes nothing)"
rsudo bash "$REMOTE/tools/coreio_tools.sh" preflight || true
rsudo bash "$REMOTE/tools/coreio_tools.sh" check-extension || stop "see above"

step "3/6 Base: Docker image and model files"
if rsudo bash "$REMOTE/tools/coreio_tools.sh" verify-base; then
  echo "Base already on the robot: nothing to copy."
else
  [ -n "$BASE" ] || stop "the robot has no base and this package has no VLM_Spot_Inspector_BASE folder inside. Use the full package (it has that folder; check it with  bash linux/CHECK_PACKAGE.sh), then run this again."
  echo "Copying what the Core I/O still needs (up to 10 GB: about 10 minutes on the rear ethernet cable, much longer on Wi-Fi)."
  echo "If it stops, run INSTALL_ALL again: the copy continues where it stopped."
  send_base "$BASE"
  rsudo bash "$REMOTE/tools/coreio_tools.sh" install-base "$REMOTE/base_upload" \
    || stop "installing the base did not finish (see above). Run INSTALL_ALL again: only damaged or missing files are copied."
fi

step "4/6 Program and boot service"
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
tar -C "$KIT" -czf "$TMP/kit.tgz" app
rcp -q "$TMP/kit.tgz" "$(to "$REMOTE/kit_upload.tgz")"
rssh "bash $REMOTE/tools/coreio_tools.sh unpack-kit $REMOTE/kit_upload.tgz"
rsudo bash "$REMOTE/incoming/app/service/coreio.sh" install || stop "the program install failed (see above)"

step "5/6 Site table"
if [ -n "$TABLE" ]; then
  rcp -q "$TABLE" "$(to "$REMOTE/assets_upload.csv")"
  rssh "bash $REMOTE/tools/coreio_tools.sh put-assets $REMOTE/assets_upload.csv"
else
  echo "None chosen (the reader works from the photos, Orbit tags and names)."
fi

step "6/6 Status"
STATE=""
for i in $(seq 1 12); do
  OUT=$(rsudo bash "$REMOTE/app/service/coreio.sh" status 2>&1 || true)
  STATE=$(printf '%s\n' "$OUT" | grep -oE 'RUNNING since|WAITING FOR THE ROBOT|NEEDS A ROBOT LOGIN|RESTARTING|STOPPED|NOT INSTALLED' | head -1 || true)
  [ "$STATE" = "RUNNING since" ] && break
  [ "$STATE" = "NEEDS A ROBOT LOGIN" ] && break
  sleep 10
done
printf '%s\n' "$OUT"
SUP="$KIT/support_${ROBOT_NAME:-robot}_install_$(date +%Y%m%d_%H%M%S).txt"
{ echo "VLM_Spot_Inspector INSTALL_ALL $(date -u +%Y-%m-%dT%H:%M:%SZ)"; cat "$KIT/robot.conf"
  echo "### CHECK"; rsudo bash "$REMOTE/tools/coreio_tools.sh" preflight 2>&1 || true
  echo "### STATUS"; printf '%s\n' "$OUT"; } > "$SUP" 2>&1
echo
case "$STATE" in
  "RUNNING since") echo "INSTALL_ALL: DONE. The reader is RUNNING. Run a short mission from Orbit; readings appear a few minutes after each photo.";;
  "NEEDS A ROBOT LOGIN") echo "INSTALL_ALL: installed, but the robot refused the Core I/O payload login. Approve the CORE I/O payload in Spot's admin console, then: bash linux/RESTART.sh";;
  "WAITING FOR THE ROBOT") echo "INSTALL_ALL: installed; the reader is waiting for the robot (Spot off or not reachable from the Core I/O). It connects by itself.";;
  "NOT INSTALLED") echo "INSTALL_ALL: the boot service did not start. Send $SUP";;
  *) echo "INSTALL_ALL: installed; status is '${STATE:-unknown}'. Run bash linux/STATUS.sh in a minute; if it does not say RUNNING, send $SUP";;
esac
echo "Record of this install: $SUP"
