#!/usr/bin/env bash
# For the person preparing the technicians' package (Linux, e.g. the NUC; on Windows: windows\MAKE_PACKAGE.cmd):
# puts the base INSIDE this package, opens every base file to prove it is complete, records that, and checks the
# whole package. The technicians then get ONE folder (or ONE zip) with everything: scripts, base, site tables, docs.
#     bash linux/MAKE_PACKAGE.sh ~/Robot_Backup_2026-12-02/VLM_Spot_Inspector_BASE
#     ... --usb    also cuts the 5.2 GB image in parts under 4 GB (FAT32 USB drive; the installer joins them on the robot)
#     ... --zip    also makes ONE zip next to this folder: VLM_Spot_Inspector_<version>_FULL.zip, one file of about
#                  9.6 GB (the image inside in parts under 4 GB, for every unzip tool). Copy it by OneDrive, the network,
#                  or a USB drive formatted exFAT or NTFS: a FAT32 drive cannot hold a file over 4 GB (for FAT32, use
#                  --usb without --zip and copy the whole folder)
# The base folder given is only read, never changed. Needs about 10 GB free here (20 GB with --zip). 10 to 20 minutes.
set -Eeuo pipefail
KIT=$(cd -- "$(dirname -- "$0")/.." && pwd)
SRC=""; USB=0; ZIP=0
for a in "$@"; do case "$a" in --usb) USB=1;; --zip) ZIP=1; USB=1;; *) SRC="$a";; esac; done
die() { echo "STOPPED: $*" >&2; exit 1; }
[ -n "$SRC" ] && [ -d "$SRC" ] || die "give the base folder, e.g.  bash linux/MAKE_PACKAGE.sh ~/Robot_Backup_2026-12-02/VLM_Spot_Inspector_BASE"
SRC=$(cd "$SRC" && pwd)
DST="$KIT/VLM_Spot_Inspector_BASE"
VERSION=$(tr -d '\r\n' < "$KIT/VERSION")
command -v python3 >/dev/null 2>&1 || die "python3 is needed here to open the base files (sudo apt install python3)"
if [ "$SRC" != "$DST" ]; then
  need=$(du -sb "$SRC" | cut -f1); [ "$ZIP" = 1 ] && need=$((need * 2))
  free=$(df -PB1 "$KIT" | awk 'NR==2 {print $4}')
  [ "$free" -gt $((need + 500000000)) ] || die "not enough free space next to the package: need $((need / 1000000000 + 1)) GB"
fi

if [ ! -f "$KIT/PACKAGE_FILES.sha256" ]; then
  # code downloaded from GitHub has no file list yet: list every code file with its checksum, as it is here
  echo "== the code files get their checksum list (PACKAGE_FILES.sha256), taken from this folder as it is"
  ( cd "$KIT" && find . -type f ! -name PACKAGE_FILES.sha256 ! -path './VLM_Spot_Inspector_BASE/*' ! -path './.git/*' \
      ! -path '*/__pycache__/*' ! -path '*/.pytest_cache/*' ! -path './developer/install_tests/logs/*' \
      ! -name robot.conf ! -name .known_hosts ! -name 'support_*' ! -name '*.copying' -print0 \
    | LC_ALL=C sort -z | xargs -0 sha256sum | sed 's#  \./#  #' > PACKAGE_FILES.sha256 )
fi

echo "== 1/5 the base goes inside the package: $DST"
if [ "$SRC" = "$DST" ]; then
  echo "   already inside"
else
  mkdir -p "$DST"
  if [ -f "$SRC/SHA256SUMS" ]; then cp "$SRC/SHA256SUMS" "$DST/SHA256SUMS"
  else echo "   ($SRC has no SHA256SUMS: using the checksums of the pilot export of 2 Dec)"; cp "$KIT/tools/base_expected.sha256" "$DST/SHA256SUMS"; fi
  [ -f "$SRC/BASE_INFO.txt" ] && cp "$SRC/BASE_INFO.txt" "$DST/BASE_INFO.txt"
  while read -r _sha rel; do
    rel=${rel#\*}; rel=${rel#./}
    mkdir -p "$DST/$(dirname "$rel")"
    if [ -f "$SRC/$rel" ]; then
      if [ -f "$DST/$rel" ] && [ "$(stat -c %s "$DST/$rel")" = "$(stat -c %s "$SRC/$rel")" ]; then echo "   $rel: already there"
      elif ls "$DST/$rel".part[0-9]* >/dev/null 2>&1; then echo "   $rel: already there (in parts)"
      else echo "   $rel ($(( $(stat -c %s "$SRC/$rel") / 1000000 )) MB)"; cp "$SRC/$rel" "$DST/$rel.copying" && mv -f "$DST/$rel.copying" "$DST/$rel"; fi
    elif ls "$SRC/$rel".part[0-9]* >/dev/null 2>&1; then
      echo "   $rel (in parts)"; cp "$SRC/$rel".part[0-9]* "$DST/$(dirname "$rel")/"
    else
      die "$rel is not in $SRC"
    fi
  done < <(tr -d '\r' < "$DST/SHA256SUMS" | awk 'NF >= 2 && length($1) == 64')
fi

if [ "$USB" = 1 ]; then
  echo "== 2/5 cutting files over 3.9 GB in parts (FAT32 USB drive, zip)"
  find "$DST" -type f -size +3900M ! -name '*.part[0-9]*' ! -name '*.copying' | while read -r big; do
    echo "   $(basename "$big")"
    split -b 3900M -d "$big" "$big.part" && rm -f -- "${big:?}"
  done
else
  echo "== 2/5 (files kept whole; --usb cuts them for a FAT32 USB drive)"
fi

echo "== 3/5 opening every base file (Docker image layer by layer, model files): 2 to 4 minutes"
rm -f "$DST/BASE_CHECKED.txt"
python3 -I "$KIT/tools/check_base_files.py" "$DST" || die "a base file is incomplete or damaged (see above): the package was NOT made"
{ echo "checked $(date '+%Y-%m-%d %H:%M') on $(hostname) by MAKE_PACKAGE $VERSION: every layer of the Docker image and every model file opened, complete"
  tr -d '\r' < "$DST/SHA256SUMS"; } > "$DST/BASE_CHECKED.txt"

echo "== 4/5 checking the whole package"
bash "$KIT/linux/CHECK_PACKAGE.sh" "$DST" || die "the package is not ready (see above)"

if [ "$ZIP" = 1 ]; then
  OUT="$(dirname "$KIT")/VLM_Spot_Inspector_${VERSION}_FULL.zip"
  echo "== 5/5 one zip: $OUT (stored, not compressed: the base is already compressed)"
  python3 -I - "$KIT" "$OUT" <<'PY'
import os, sys, zipfile
kit, out = sys.argv[1], sys.argv[2]
skip_names = {'robot.conf', '.known_hosts'}
tmp = out + '.making'
n = 0
with zipfile.ZipFile(tmp, 'w', compression=zipfile.ZIP_STORED, allowZip64=True) as z:
    for root, dirs, files in os.walk(kit):
        dirs[:] = sorted(d for d in dirs if d not in ('__pycache__', '.pytest_cache', '.git'))
        for name in sorted(files):
            if name in skip_names or name.startswith('support_') or name.endswith('.copying'):
                continue
            path = os.path.join(root, name)
            z.write(path, os.path.join('VLM_Spot_Inspector', os.path.relpath(path, kit)))
            n += 1
with zipfile.ZipFile(tmp) as z:
    bad = z.testzip()
    if bad:
        sys.exit('STOPPED: the zip is damaged at ' + bad)
os.replace(tmp, out)
print('   {} files, {:.1f} GB, read back OK'.format(n, os.path.getsize(out) / 1e9))
PY
  echo
  echo "PACKAGE READY: $OUT"
  echo "Give the technicians this one zip (OneDrive, the network, or a USB drive formatted exFAT or NTFS: FAT32 cannot"
  echo "hold a file over 4 GB). They unzip it and run CHECK_PACKAGE first."
else
  echo "== 5/5 (no zip; --zip makes one)"
  echo
  echo "PACKAGE READY: $KIT"
  echo "Give the technicians this whole folder (OneDrive, or a USB drive made with --usb), or run again with --zip."
fi
