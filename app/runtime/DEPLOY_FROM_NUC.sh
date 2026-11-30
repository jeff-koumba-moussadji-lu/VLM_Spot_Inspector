#!/usr/bin/env bash
set -Eeuo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
core_host=${1:-192.168.50.5}
if [[ ! "$core_host" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
  echo 'Provide the Core I/O IP or hostname.' >&2
  exit 2
fi
python3 "$here/VERIFY_PACKAGE.py"
# Runtime/build outputs are never transferred back into the device.
tar --mtime='@0' --exclude='./work' --exclude='./build-results' --exclude='__pycache__' \
  -czf - -C "$here" . | ssh "spot@$core_host" 'set -eu
umask 077
target=/data/home/spot/Spot_Autowalk_Runtime_Fix_v0.3.4
stage=$(mktemp -d /data/home/spot/.autowalk-runtime-0.3.4.XXXXXX)
trap '\''rm -rf -- "$stage"'\'' EXIT
tar -xzf - -C "$stage"
python3 "$stage/VERIFY_PACKAGE.py"
if [ -e "$target" ]; then
  if cmp -s "$stage/PACKAGE_FILES.json" "$target/PACKAGE_FILES.json"; then
    python3 "$target/VERIFY_PACKAGE.py"
    echo "This package is already deployed: $target"
    exit 0
  fi
  echo "A different package already exists at $target; it was preserved." >&2
  exit 2
fi
mv -- "$stage" "$target"
echo "Deployed runtime repair package: $target"
echo "On Core I/O: cd $target && bash BUILD_AND_TRY.sh"'
