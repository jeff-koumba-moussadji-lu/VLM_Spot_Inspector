#!/usr/bin/env bash
# VLM_Spot_Inspector 1.6.6 — helper that runs ON THE CORE I/O (uploaded by the Linux/Windows scripts).
#   coreio_tools.sh preflight                 what is present / missing on this Core I/O (changes nothing)
#   coreio_tools.sh install-base <folder>     load the Docker image and place the model files from an uploaded base folder
#                                             (files the robot already has may be left out; split files *.partNN are joined)
#   coreio_tools.sh verify-base               check the image and model files that are installed
#   coreio_tools.sh base-needs <SHA256SUMS>   which files of a base the robot still needs (NEED/HAVE lines; no sudo)
#   coreio_tools.sh check-extension           stop if the VLM_Spot_Inspector Spot Extension (web-portal install) is present
#   coreio_tools.sh export-base <folder>      write the base (image + models + SHA256SUMS) from THIS Core I/O into <folder>
#   coreio_tools.sh unpack-kit <tgz>          unpack an uploaded kit archive into gauge-ai/incoming
#   coreio_tools.sh put-assets <csv>          make an uploaded csv the asset table (previous kept as assets.csv.previous)
#   coreio_tools.sh rollback                  go back to the previous installed version
#   coreio_tools.sh version
set -Eeuo pipefail
HOME_DIR=/data/home/spot/gauge-ai
APP="$HOME_DIR/app"
DATA=/data/home/spot/autowalk-ai-data
IMAGE=inspection-qwen:xavier-r35.4.1-coreio2
IMAGE_FILE=inspection-qwen_xavier-r35.4.1-coreio2.tar.gz
MODEL_ROOT=/data/home/spot/vlm-trial/models
MODELS_4B=(Qwen3VL-4B-Instruct-Q4_K_M.gguf mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf)
MODELS_2B=(Qwen3VL-2B-Instruct-Q4_K_M.gguf mmproj-Qwen3VL-2B-Instruct-Q8_0.gguf)
PAYLOAD_CREDENTIAL=/opt/payload_credentials/payload_guid_and_secret
BASE_STATUS="$HOME_DIR/base_status.txt"     # written by verify-base (with sudo), read by base-needs (without)
ROBOT=192.168.50.3
NEED_FREE_GB=25

say()  { printf '%s\n' "$*"; }
ok()   { printf '  OK       %s\n' "$*"; }
miss() { printf '  MISSING  %s\n' "$*"; FAILS=$((FAILS+1)); }
warn() { printf '  WARNING  %s\n' "$*"; }
die()  { printf 'STOPPED: %s\n' "$*" >&2; exit 1; }
FAILS=0

sudo_ok() {   # NO_PROMPT=1 (SUPPORT): never ask; a password typed into a captured session can end up in the file
  sudo -n true 2>/dev/null && return 0
  [[ "${NO_PROMPT:-}" == 1 ]] && return 1
  sudo -v; }

extension_folders() {   # the reader or base installed as a Spot Extension through the CORE I/O web portal
  local f
  for f in /data/.extensions/*/vlm_spot_inspector_start.sh /data/.extensions/*/vlm_spot_inspector_base.sh; do
    [[ -f "$f" ]] && dirname "$f"
  done
  return 0
}
EXTENSION_HELP="uninstall it first: open https://<robot IP>:21443 (robot admin account) -> Extensions -> trash icon on VLM_Spot_Inspector and on VLM_Spot_Inspector_BASE. The program, settings, results, model files and Docker image stay on the robot; then run this again."

check_models() {   # prints one line per model size; returns number of missing/corrupt files
  local bad=0 size files f dir sums
  for size in 4b 2b; do
    if [[ $size == 4b ]]; then files=("${MODELS_4B[@]}"); else files=("${MODELS_2B[@]}"); fi
    dir="$MODEL_ROOT/$size"
    for f in "${files[@]}"; do
      if [[ ! -s "$dir/$f" ]]; then miss "model $size: $dir/$f"; bad=$((bad+1)); fi
    done
    sums="$dir/SHA256SUMS"
    if [[ -f "$sums" ]]; then
      if ( cd "$dir" && sha256sum --quiet -c SHA256SUMS >/dev/null 2>&1 ); then ok "model $size: files match $sums"
      else miss "model $size: checksum mismatch against $sums"; bad=$((bad+1)); fi
    elif [[ $bad -eq 0 ]]; then warn "model $size: no SHA256SUMS next to the files, size only checked"; fi
  done
  return $bad
}

cmd_preflight() {
  say "== Core I/O check (changes nothing) — $(hostname) $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  findmnt -n /data >/dev/null && ok "/data is mounted" || miss "/data is not a mounted volume: is this the Core I/O?"
  local free_gb; free_gb=$(df -BG --output=avail /data 2>/dev/null | tail -1 | tr -dc 0-9); free_gb=${free_gb:-0}
  if (( free_gb >= NEED_FREE_GB )); then ok "/data free: ${free_gb} GB"; else miss "/data free: ${free_gb} GB (need ${NEED_FREE_GB} GB for the base)"; fi
  local avail; avail=$(awk '/MemAvailable/ {printf "%.1f", $2/1048576}' /proc/meminfo)
  ok "memory available now: ${avail} GiB (the reader starts the 2B model when about 4.4 GiB are free, the 4B at about 7.3 GiB; below that it reads without the model)"
  local others; others=$(sudo -n docker ps --format '{{.Names}}' 2>/dev/null | grep -vx 'spot-gauge-ai\|gauge-ai-vlm' | tr '\n' ' ' || true)
  if [[ -n "$others" ]]; then
    say "  INFO     other containers on this Core I/O (other extensions): $others"
    sudo -n docker stats --no-stream --format '  INFO       {{.Name}}: memory {{.MemUsage}}, CPU {{.CPUPerc}}' 2>/dev/null || true
    say "  INFO     they share its memory and CPU: photos may wait during a mission and are read once the Core I/O is quieter;"
    say "           with less than about 4.4 GiB free the model is not used (gauges and displays are read without it)"
  fi
  if /usr/bin/python3 -c 'import sys; assert sys.version_info[:2] >= (3, 8)' 2>/dev/null; then ok "python3 $(/usr/bin/python3 -c 'import sys;print(sys.version.split()[0])')"
  else miss "/usr/bin/python3 3.8 or newer"; fi
  command -v docker >/dev/null && ok "docker command present" || miss "docker command"
  [[ "${NO_PROMPT:-}" == 1 ]] || say "  (sudo password may be asked once)"
  if sudo_ok; then
    ok "sudo works"
    local root; root=$(sudo docker info --format '{{.DockerRootDir}}' 2>/dev/null || true)
    case "$root" in /data/*|/persist/*) ok "Docker root $root (survives power cycles)";;
      "") miss "Docker daemon not answering";;
      *) warn "Docker root is $root: the service may not come back after a power cycle";; esac
    sudo docker info 2>/dev/null | grep -qi 'nvidia' && ok "nvidia container runtime listed" || warn "nvidia runtime not listed by docker info (model needs it)"
    local id; id=$(sudo docker image inspect -f '{{.Id}}' "$IMAGE" 2>/dev/null || true)
    if [[ -n "$id" ]]; then ok "image $IMAGE ($id)"
    else miss "image $IMAGE  -> run INSTALL_BASE with the base folder"; fi
    if sudo test -s "$PAYLOAD_CREDENTIAL"; then ok "payload credential present ($PAYLOAD_CREDENTIAL)"
    else warn "no payload credential at $PAYLOAD_CREDENTIAL: register/approve the Core I/O payload in Spot's admin console, or use SAVE_ROBOT_ACCOUNT after install"; fi
    local state; state=$(sudo docker inspect -f '{{.State.Status}}' spot-gauge-ai 2>/dev/null || echo 'not installed')
    say "  INFO     service container spot-gauge-ai: $state"
    local project; project=$(sudo docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' spot-gauge-ai 2>/dev/null || true)
    [[ -n "$project" && "$project" != "<no value>" ]] && miss "spot-gauge-ai is run by the Spot Extension '$project' (web-portal install): $EXTENSION_HELP"
  elif [[ "${NO_PROMPT:-}" == 1 ]]; then
    say "  INFO     Docker checks skipped: the support bundle never asks for the Core I/O password"
  else
    miss "sudo (needed for Docker)"
  fi
  check_models || true
  if timeout 5 bash -c "exec 3<>/dev/tcp/$ROBOT/443" 2>/dev/null; then ok "robot API $ROBOT:443 reachable from the Core I/O"
  else miss "robot API $ROBOT:443 not reachable from the Core I/O"; fi
  local ext; for ext in $(extension_folders); do miss "Spot Extension in $ext (web-portal install): $EXTENSION_HELP"; done
  if [[ -f "$APP/VERSION" ]]; then say "  INFO     installed kit version: $(cat "$APP/VERSION")"; else say "  INFO     no kit installed yet"; fi
  [[ -f "$DATA/assets.csv" ]] && say "  INFO     asset table: $(( $(wc -l < "$DATA/assets.csv") - 1 )) rows" || say "  INFO     no asset table (optional)"
  say ""
  if (( FAILS == 0 )); then say "PREFLIGHT: READY"; else say "PREFLIGHT: $FAILS item(s) MISSING (see above)"; fi
}

cmd_verify_base() {
  sudo_ok || die "sudo is required"
  local id; id=$(sudo docker image inspect -f '{{.Id}}' "$IMAGE" 2>/dev/null || true)
  [[ -n "$id" ]] && ok "image $IMAGE ($id)" || miss "image $IMAGE"
  { mkdir -p "$HOME_DIR" && { [[ -n "$id" ]] && echo "image present $IMAGE" || echo "image missing $IMAGE"; } > "$BASE_STATUS"; } 2>/dev/null || true
  check_models || true
  (( FAILS == 0 )) && say "BASE: OK" || { say "BASE: $FAILS item(s) MISSING"; exit 1; }
}

image_installed() { sudo docker image inspect "$IMAGE" >/dev/null 2>&1; }

model_installed() {   # <sha> <relative path models/...>: the installed file has this checksum
  local dst="$MODEL_ROOT/${2#models/}"
  [[ -f "$dst" ]] || return 1
  grep -qsxF "$1  $(basename "$dst")" "$(dirname "$dst")/SHA256SUMS" && return 0
  [[ "$(sha256sum "$dst" | cut -d' ' -f1)" == "$1" ]]
}

sums_lines() {   # <SHA256SUMS> -> "<sha> <relative path>" per line
  tr -d '\r' < "$1" | awk 'NF >= 2 && $1 ~ /^[0-9a-fA-F]+$/ && length($1) == 64 { p = $2; sub(/^\*/, "", p); sub(/^\.\//, "", p); print tolower($1), p }'
}

cmd_base_needs() {   # no sudo: the image state comes from the last verify-base
  local sums="${1:-}" sha rel image_state
  [[ -f "$sums" ]] || die "no SHA256SUMS: $sums"
  image_state=$(cat "$BASE_STATUS" 2>/dev/null || echo 'image unknown')
  while read -r sha rel; do
    case "$rel" in
      image/*) if [[ "$image_state" == "image present"* ]]; then say "HAVE $rel"; else say "NEED $rel"; fi;;
      models/*) if model_installed "$sha" "$rel"; then say "HAVE $rel"; else say "NEED $rel"; fi;;
      *) say "NEED $rel";;
    esac
  done < <(sums_lines "$sums")
}

join_parts() {   # in <folder>: <file>.part00, .part01, ... -> <file>, when <file> itself is not there
  local first file parts
  while IFS= read -r first; do
    file="${first%.part*}"
    [[ -n "$file" && ! -f "$file" ]] || continue
    mapfile -t parts < <(ls -1 "$file".part[0-9]* 2>/dev/null | sort -V)
    say "  joining $(basename "$file") from ${#parts[@]} parts"
    if ! cat "${parts[@]}" > "$file.joining"; then
      rm -f -- "${file:?}.joining"; die "could not join $(basename "$file") (is /data full?)"
    fi
    mv -f "$file.joining" "$file"
    rm -f -- "${parts[@]:?}"
  done < <(find "$1" -type f -name '*.part00' | sort)
}

cmd_install_base() {
  local src="${1:-}"; [[ -d "$src" ]] || die "no uploaded base folder: $src"
  src=$(cd "$src" && pwd)
  [[ -n "$src" && "$src" != / ]] || die "bad upload folder"
  [[ -f "$src/SHA256SUMS" ]] || die "$src/SHA256SUMS missing: the base folder is incomplete"
  sudo_ok || die "sudo is required"
  say "== 1/4 checking the uploaded files against SHA256SUMS (a few minutes)"
  join_parts "$src"
  local sha rel bad=0 missing=0 load_image=0
  while read -r sha rel; do
    if [[ -f "$src/$rel" ]]; then
      if [[ "$(sha256sum "$src/$rel" | cut -d' ' -f1)" == "$sha" ]]; then
        ok "$rel"; [[ "$rel" == image/* ]] && load_image=1
      else
        rm -f -- "${src:?}/${rel:?}"; say "  DAMAGED  $rel (removed: it is copied again on the next run)"; bad=$((bad+1))
      fi
    elif [[ "$rel" == image/* ]] && image_installed; then ok "$rel (image already loaded on this robot)"
    elif [[ "$rel" == models/* ]] && model_installed "$sha" "$rel"; then ok "$rel (already on this robot)"
    else say "  MISSING  $rel"; missing=$((missing+1)); fi
  done < <(sums_lines "$src/SHA256SUMS")
  (( bad + missing == 0 )) || die "$bad damaged and $missing missing file(s). Run the install again: only those files are copied (the good ones stay on the Core I/O)."
  say "== 2/4 Docker image"
  if image_installed; then
    say "  $IMAGE already present: not loaded again"
  elif (( load_image )); then
    say "  loading $IMAGE (10 to 25 minutes) ..."
    sudo docker load -i "$src/image/$IMAGE_FILE"
    image_installed || die "after loading, $IMAGE is still not present (the checked file stays on the Core I/O; run again)"
  else
    die "image $IMAGE is not on this robot and was not uploaded"
  fi
  say "== 3/4 model files -> $MODEL_ROOT"
  local size f placed=0
  for size in 4b 2b; do
    [[ -d "$src/models/$size" ]] || continue
    mkdir -p "$MODEL_ROOT/$size"
    for f in "$src/models/$size"/*.gguf; do
      [[ -f "$f" ]] || continue
      mv -f "$f" "$MODEL_ROOT/$size/"; placed=$((placed+1))
    done
    ( cd "$MODEL_ROOT/$size" && ls *.gguf >/dev/null 2>&1 && sha256sum *.gguf > SHA256SUMS ) || true
  done
  say "  $placed model file(s) placed"
  say "== 4/4 check"
  FAILS=0; cmd_verify_base
  rm -rf -- "${src:?}"
  say "Uploaded copy removed ($src). INSTALL_BASE: DONE"
}

cmd_memory_report() {   # for SUPPORT: what the other extensions use, and the reader's memory log
  say "== memory now"; grep -E 'MemTotal|MemAvailable|SwapTotal|SwapFree' /proc/meminfo
  say "== containers (memory, CPU)"; sudo -n docker stats --no-stream --format '{{.Name}}: {{.MemUsage}} {{.CPUPerc}}' 2>/dev/null || say "(needs sudo)"
  local log="$DATA/memory.csv"
  if [[ -f "$log" ]]; then
    say "== free memory per hour, last 48 h (from $log: UTC hour, lowest, average GiB)"
    tail -n 2880 "$log" | awk -F, '{h=substr($1,1,13); if (!(h in lo) || $2<lo[h]) lo[h]=$2; s[h]+=$2; n[h]++} END {for (h in n) printf "%s  %.2f  %.2f\n", h, lo[h], s[h]/n[h]}' | sort
  else
    say "(no memory log yet: the reader writes $log once it runs)"
  fi
  say "== photos not read yet, by reason"
  python3 - "$DATA" <<'PY' 2>/dev/null || say "(queue not readable)"
import sqlite3, sys, collections, glob, os
dbs = glob.glob(os.path.join(sys.argv[1], '**', '*.sqlite3'), recursive=True) + glob.glob(os.path.join(sys.argv[1], '**', '*.db'), recursive=True)
for db in dbs:
    try:
        rows = sqlite3.connect('file:%s?mode=ro' % db, uri=True).execute(
            "SELECT state, attempts, substr(coalesce(error,''),1,60) FROM jobs WHERE state != 'done'").fetchall()
    except sqlite3.Error:
        continue
    count = collections.Counter(rows)
    print(db, ':', sum(count.values()), 'not done')
    for (state, attempts, error), n in count.most_common(15):
        print('  %4d  %-10s attempts=%s  %s' % (n, state, attempts, error))
PY
}

cmd_check_extension() {
  local found; found=$(extension_folders)
  if [[ -z "$found" ]] && sudo -n true 2>/dev/null; then
    local project; project=$(sudo docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' spot-gauge-ai 2>/dev/null || true)
    [[ -n "$project" && "$project" != "<no value>" ]] && found="docker compose project $project"
  fi
  [[ -z "$found" ]] || die "VLM_Spot_Inspector is installed on this robot as a Spot Extension (web-portal install: $(echo $found)). The script install would start a second reader next to it, so $EXTENSION_HELP"
  say "No VLM_Spot_Inspector Spot Extension on this robot: OK"
}

cmd_export_base() {
  local out="${1:-/data/home/spot/gauge-ai-base-export}"
  sudo_ok || die "sudo is required"
  sudo docker image inspect "$IMAGE" >/dev/null 2>&1 || die "$IMAGE is not on this Core I/O; export from a robot that has it"
  FAILS=0; check_models || die "model files incomplete on this Core I/O; export from a robot that has them"
  rm -rf "$out"; mkdir -p "$out/image" "$out/models/4b" "$out/models/2b"
  say "== saving $IMAGE (15 to 30 minutes on the Core I/O) ..."
  sudo docker save "$IMAGE" | gzip -1 > "$out/image/$IMAGE_FILE"
  cp -p "$MODEL_ROOT/4b/"*.gguf "$out/models/4b/"
  cp -p "$MODEL_ROOT/2b/"*.gguf "$out/models/2b/"
  {
    say "VLM_Spot_Inspector base, exported $(date -u +%Y-%m-%dT%H:%M:%SZ) from $(hostname)"
    say "image $IMAGE id $(sudo docker image inspect -f '{{.Id}}' "$IMAGE")"
    say "model root on the Core I/O: $MODEL_ROOT/{4b,2b}"
  } > "$out/BASE_INFO.txt"
  ( cd "$out" && find image models -type f | sort | xargs sha256sum > SHA256SUMS )
  du -sh "$out"; cat "$out/SHA256SUMS"
  say "EXPORT_BASE: written to $out"
}

cmd_unpack_kit() {
  local tgz="${1:-}"; [[ -f "$tgz" ]] || die "no uploaded kit archive: $tgz"
  [[ -z "$(extension_folders)" ]] || { rm -f -- "${tgz:?}"; die "VLM_Spot_Inspector is installed on this robot as a Spot Extension (web-portal install), so $EXTENSION_HELP"; }
  rm -rf "$HOME_DIR/incoming"; mkdir -p "$HOME_DIR/incoming"
  tar -C "$HOME_DIR/incoming" -mxzf "$tgz"; rm -f "$tgz"   # -m: the laptop clock may be ahead of the Core I/O
  [[ -d "$HOME_DIR/incoming/app/mission_inspection" ]] || die "the archive did not contain app/"
  # an archive made on Windows carries no execute bits; the scripts are run with bash anyway
  find "$HOME_DIR/incoming/app" -type d -exec chmod 755 {} + ; find "$HOME_DIR/incoming/app" -type f -exec chmod u+rw,go+r {} +
  find "$HOME_DIR/incoming/app" -type f -name '*.sh' -exec chmod 755 {} +
  say "Kit unpacked: $(cat "$HOME_DIR/incoming/app/VERSION")"
}

cmd_put_assets() {
  local csv="${1:-}"; [[ -f "$csv" ]] || die "no uploaded csv: $csv"
  head -1 "$csv" | tr -d '\r\357\273\277' | grep -q '^asset_id_or_action,instrument' \
    || { rm -f "$csv"; die "the file does not start with the header asset_id_or_action,instrument,..."; }
  mkdir -p "$DATA"
  [[ -f "$DATA/assets.csv" ]] && cp -p "$DATA/assets.csv" "$DATA/assets.csv.previous"
  mv -f "$csv" "$DATA/assets.csv"
  say "Asset table in place: $(( $(wc -l < "$DATA/assets.csv") - 1 )) rows (previous kept as assets.csv.previous)"
}

cmd_rollback() {
  [[ -d "$HOME_DIR/previous" ]] || die "no previous version kept on this Core I/O"
  sudo_ok || die "sudo is required"
  say "Going back from $(cat "$APP/VERSION" 2>/dev/null || echo '?') to $(cat "$HOME_DIR/previous/VERSION" 2>/dev/null || echo '?')"
  sudo docker stop --time 60 spot-gauge-ai >/dev/null 2>&1 || true
  sudo docker rm -f gauge-ai-vlm >/dev/null 2>&1 || true
  rm -rf "$HOME_DIR/rolled-back"; mv "$APP" "$HOME_DIR/rolled-back"; mv "$HOME_DIR/previous" "$APP"
  sudo docker start spot-gauge-ai >/dev/null
  say "ROLLED BACK. The version you left is kept in $HOME_DIR/rolled-back. Run STATUS."
}

case "${1:-}" in
  preflight) cmd_preflight;;
  verify-base) cmd_verify_base;;
  install-base) shift; cmd_install_base "$@";;
  export-base) shift; cmd_export_base "$@";;
  unpack-kit) shift; cmd_unpack_kit "$@";;
  put-assets) shift; cmd_put_assets "$@";;
  base-needs) shift; cmd_base_needs "$@";;
  check-extension) cmd_check_extension;;
  memory-report) cmd_memory_report;;
  rollback) cmd_rollback;;
  version) cat "$APP/VERSION" 2>/dev/null || echo 'not installed';;
  *) die 'use: preflight | install-base <folder> | verify-base | base-needs <sums> | check-extension | export-base <folder> | unpack-kit <tgz> | put-assets <csv> | rollback | version';;
esac
