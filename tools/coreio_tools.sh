#!/usr/bin/env bash
# VLM_Spot_Inspector 1.5.0 — helper that runs ON THE CORE I/O (uploaded by the Linux/Windows scripts).
#   coreio_tools.sh preflight                 what is present / missing on this Core I/O (changes nothing)
#   coreio_tools.sh install-base <folder>     load the Docker image and place the model files from an uploaded base folder
#   coreio_tools.sh verify-base               check the image and model files that are installed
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
ROBOT=192.168.50.3
NEED_FREE_GB=25

say()  { printf '%s\n' "$*"; }
ok()   { printf '  OK       %s\n' "$*"; }
miss() { printf '  MISSING  %s\n' "$*"; FAILS=$((FAILS+1)); }
warn() { printf '  WARNING  %s\n' "$*"; }
die()  { printf 'STOPPED: %s\n' "$*" >&2; exit 1; }
FAILS=0

sudo_ok() { sudo -n true 2>/dev/null || sudo -v; }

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
  if /usr/bin/python3 -c 'import sys; assert sys.version_info[:2] >= (3, 8)' 2>/dev/null; then ok "python3 $(/usr/bin/python3 -c 'import sys;print(sys.version.split()[0])')"
  else miss "/usr/bin/python3 3.8 or newer"; fi
  command -v docker >/dev/null && ok "docker command present" || miss "docker command"
  say "  (sudo password may be asked once)"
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
  else
    miss "sudo (needed for Docker)"
  fi
  check_models || true
  if timeout 5 bash -c "exec 3<>/dev/tcp/$ROBOT/443" 2>/dev/null; then ok "robot API $ROBOT:443 reachable from the Core I/O"
  else miss "robot API $ROBOT:443 not reachable from the Core I/O"; fi
  if [[ -f "$APP/VERSION" ]]; then say "  INFO     installed kit version: $(cat "$APP/VERSION")"; else say "  INFO     no kit installed yet"; fi
  [[ -f "$DATA/assets.csv" ]] && say "  INFO     asset table: $(( $(wc -l < "$DATA/assets.csv") - 1 )) rows" || say "  INFO     no asset table (optional)"
  say ""
  if (( FAILS == 0 )); then say "PREFLIGHT: READY"; else say "PREFLIGHT: $FAILS item(s) MISSING (see above)"; fi
}

cmd_verify_base() {
  sudo_ok || die "sudo is required"
  local id; id=$(sudo docker image inspect -f '{{.Id}}' "$IMAGE" 2>/dev/null || true)
  [[ -n "$id" ]] && ok "image $IMAGE ($id)" || miss "image $IMAGE"
  check_models || true
  (( FAILS == 0 )) && say "BASE: OK" || { say "BASE: $FAILS item(s) MISSING"; exit 1; }
}

cmd_install_base() {
  local src="${1:-}"; [[ -d "$src" ]] || die "no uploaded base folder: $src"
  src=$(cd "$src" && pwd)
  [[ -f "$src/SHA256SUMS" ]] || die "$src/SHA256SUMS missing: the base folder is incomplete"
  say "== 1/4 checking the uploaded files against SHA256SUMS (takes a few minutes)"
  ( cd "$src" && sha256sum -c SHA256SUMS ) || die "an uploaded file is damaged or incomplete; upload the base again"
  sudo_ok || die "sudo is required"
  say "== 2/4 Docker image"
  if sudo docker image inspect "$IMAGE" >/dev/null 2>&1; then
    say "  $IMAGE already present: not loaded again"
  else
    [[ -f "$src/image/$IMAGE_FILE" ]] || die "image file missing: $src/image/$IMAGE_FILE"
    say "  loading $IMAGE (10 to 20 minutes) ..."
    sudo docker load -i "$src/image/$IMAGE_FILE"
    sudo docker image inspect "$IMAGE" >/dev/null 2>&1 || die "after loading, $IMAGE is still not present"
  fi
  say "== 3/4 model files -> $MODEL_ROOT"
  local size f
  for size in 4b 2b; do
    [[ -d "$src/models/$size" ]] || { warn "no models/$size in the base folder"; continue; }
    mkdir -p "$MODEL_ROOT/$size"
    for f in "$src/models/$size"/*; do
      [[ -f "$f" ]] || continue
      mv -f "$f" "$MODEL_ROOT/$size/"
    done
    ( cd "$MODEL_ROOT/$size" && ls *.gguf >/dev/null 2>&1 && sha256sum *.gguf > SHA256SUMS ) || true
  done
  say "== 4/4 check"
  FAILS=0; cmd_verify_base
  rm -rf "$src"
  say "Uploaded copy removed ($src). INSTALL_BASE: DONE"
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
  rm -rf "$HOME_DIR/incoming"; mkdir -p "$HOME_DIR/incoming"
  tar -C "$HOME_DIR/incoming" -xzf "$tgz"; rm -f "$tgz"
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
  rollback) cmd_rollback;;
  version) cat "$APP/VERSION" 2>/dev/null || echo 'not installed';;
  *) die 'use: preflight | install-base <folder> | verify-base | export-base <folder> | unpack-kit <tgz> | put-assets <csv> | rollback | version';;
esac
