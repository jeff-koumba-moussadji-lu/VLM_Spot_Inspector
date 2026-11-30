#!/usr/bin/env bash
# From the NUC (or any PC on the robot network): copy this kit to the Core I/O and prepare it.
#   bash DEPLOY_GAUGE_FROM_NUC.sh            (Core I/O at 192.168.50.5)
#   bash DEPLOY_GAUGE_FROM_NUC.sh 10.0.0.5 --deploy-only
# Nothing is installed system-wide, no service is created, the robot is not contacted.
set -Eeuo pipefail
pilot_here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
pilot_host=192.168.50.5
pilot_run=1
for pilot_arg in "$@"; do
  case "$pilot_arg" in
    --deploy-only) pilot_run=0 ;;
    --*) echo "Unknown option: $pilot_arg" >&2; exit 2 ;;
    *) pilot_host=$pilot_arg ;;
  esac
done
if [[ ! "$pilot_host" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
  echo 'Provide the Core I/O IP or hostname.' >&2; exit 2
fi
python3 "$pilot_here/VERIFY_PACKAGE.py"
pilot_ssh_dir=$(mktemp -d /tmp/gauge-pilot-ssh.XXXXXX)
chmod 700 "$pilot_ssh_dir"
pilot_ssh=(-o ControlPath="$pilot_ssh_dir/control" -o ControlMaster=auto -o ControlPersist=600)
pilot_cleanup() {
  ssh "${pilot_ssh[@]}" -O exit "spot@$pilot_host" >/dev/null 2>&1 || true
  rm -rf -- "$pilot_ssh_dir"
}
trap pilot_cleanup EXIT
echo 'Authenticate to the Core I/O (SSH account spot).'
ssh "${pilot_ssh[@]}" -fnNT "spot@$pilot_host"
tar --mtime='@0' --exclude='./runtime/work' --exclude='./runtime/build-results' \
  --exclude='./.sdk' --exclude='./.vision' --exclude='__pycache__' --exclude='./config' \
  --exclude='./commissioning' -czf - -C "$pilot_here" . | ssh "${pilot_ssh[@]}" "spot@$pilot_host" 'set -eu
umask 077
target=/data/home/spot/Spot_Autowalk_Pilot_v0.7.0
stage=$(mktemp -d /data/home/spot/.autowalk-pilot-0.7.0.XXXXXX)
trap '\''rm -rf -- "$stage"'\'' EXIT
tar -xzf - -C "$stage"
python3 "$stage/VERIFY_PACKAGE.py"
if [ -e "$target" ]; then
  if cmp -s "$stage/PACKAGE_FILES.json" "$target/PACKAGE_FILES.json"; then
    python3 "$target/VERIFY_PACKAGE.py"
    echo "Pilot kit already deployed; configuration and libraries are preserved: $target"
  else
    echo "A different pilot kit exists at $target; it was preserved. Move it aside first." >&2
    exit 2
  fi
else
  mv -- "$stage" "$target"
  echo "Pilot kit deployed: $target"
fi'
if [[ "$pilot_run" == 1 ]]; then
  ssh -tt "${pilot_ssh[@]}" "spot@$pilot_host" \
    'cd /data/home/spot/Spot_Autowalk_Pilot_v0.7.0 && bash PREPARE_GAUGE_ON_COREIO.sh'
else
  echo 'On Core I/O: cd /data/home/spot/Spot_Autowalk_Pilot_v0.7.0 && bash PREPARE_GAUGE_ON_COREIO.sh'
fi
