#!/usr/bin/env bash
# Developer: builds the technician package zip from the files tracked in git (no base inside: the base is put in on
# the NUC with linux/MAKE_PACKAGE.sh). Writes PACKAGE_FILES.sha256 (every file of the package with its checksum),
# which CHECK_PACKAGE uses on Linux and Windows to find missing or damaged files.
#     bash developer/make_release.sh <output folder>
set -Eeuo pipefail
KIT=$(cd -- "$(dirname -- "$0")/.." && pwd)
OUT="${1:?give the output folder}"
VERSION=$(tr -d '\r\n' < "$KIT/VERSION")
STAGE=$(mktemp -d); trap 'rm -rf -- "${STAGE:?}"' EXIT
PKG="$STAGE/VLM_Spot_Inspector"; mkdir -p "$PKG" "$OUT"
( cd "$KIT" && git ls-files -z --cached | grep -zv '^PACKAGE_FILES.sha256$' | tar --null -T - -cf - ) | tar -xf - -C "$PKG"
( cd "$PKG" && find . -type f ! -name PACKAGE_FILES.sha256 -print0 | LC_ALL=C sort -z | xargs -0 sha256sum \
    | sed 's#  \./#  #' > PACKAGE_FILES.sha256 )
ZIPFILE="$OUT/VLM_Spot_Inspector_${VERSION}_TECHNICIAN.zip"
rm -f "$ZIPFILE"
( cd "$STAGE" && zip -qr -X "$ZIPFILE" VLM_Spot_Inspector )
CHECK=$(mktemp -d); unzip -q "$ZIPFILE" -d "$CHECK"
diff -r "$PKG" "$CHECK/VLM_Spot_Inspector" >/dev/null || { echo "zip differs from the staged files"; exit 1; }
rm -rf -- "${CHECK:?}"
echo "$ZIPFILE  $(stat -c %s "$ZIPFILE") bytes  $(wc -l < "$PKG/PACKAGE_FILES.sha256") files listed"
sha256sum "$ZIPFILE"
