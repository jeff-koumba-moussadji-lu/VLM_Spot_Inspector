#!/usr/bin/env bash
# Checks this package on THIS computer before going to a robot (no robot needed, changes nothing):
#   1. every file of the kit is complete and unchanged (PACKAGE_FILES.sha256);
#   2. the base (Docker image + 4 model files, 10 GB) is complete: every file against its checksum, and against the
#      checksums of the base exported from the OC19 pilot robot on 2 Dec (tools/base_expected.sha256);
#   3. the site asset tables can be read; 4. the tools the install needs are on this computer.
#     bash linux/CHECK_PACKAGE.sh                 (base in VLM_Spot_Inspector/VLM_Spot_Inspector_BASE)
#     bash linux/CHECK_PACKAGE.sh <base folder>   (base somewhere else)
#     bash linux/CHECK_PACKAGE.sh --deep          (also opens the Docker image and checks every layer inside, as
#                                                  `docker load` will on the robot: 1 to 3 minutes more. MAKE_PACKAGE
#                                                  does this once and records it in the base folder: BASE_CHECKED.txt)
# Takes 2 to 5 minutes (it reads the 10 GB). Ends with PACKAGE OK or PACKAGE NOT READY.
set -uo pipefail
KIT=$(cd -- "$(dirname -- "$0")/.." && pwd)
DEEP=0; BASE=""; NOBASE=0
for a in "$@"; do case "$a" in --deep) DEEP=1;; *) BASE="$a";; esac; done
GIVEN="$BASE"; BASE="${BASE:-$KIT/VLM_Spot_Inspector_BASE}"
PROBLEMS=0
ok()   { printf '  OK       %s\n' "$*"; }
bad()  { printf '  MISSING  %s\n' "$*"; PROBLEMS=$((PROBLEMS + 1)); }
info() { printf '  INFO     %s\n' "$*"; }
sums_lines() { tr -d '\r' < "$1" | awk 'NF >= 2 && length($1) == 64 { p = $2; sub(/^\*/, "", p); sub(/^\.\//, "", p); print tolower($1), p }'; }

echo "VLM_Spot_Inspector $(cat "$KIT/VERSION" 2>/dev/null || echo '?'): checking the package in $KIT"

echo "== 1/4 kit files"
if [ -f "$KIT/PACKAGE_FILES.sha256" ]; then
  n=0; wrong=0
  while read -r sha rel; do
    n=$((n + 1))
    if [ ! -f "$KIT/$rel" ]; then bad "$rel is missing"; wrong=$((wrong + 1))
    elif [ "$(sha256sum "$KIT/$rel" | cut -d' ' -f1)" != "$sha" ]; then
      case "$rel" in
        sites/*) info "$rel was changed after the package was made (fine if someone edited the site table on purpose)";;
        *) bad "$rel is damaged or was changed"; wrong=$((wrong + 1));;
      esac
    fi
  done < <(sums_lines "$KIT/PACKAGE_FILES.sha256")
  [ "$wrong" = 0 ] && ok "all $n kit files complete and unchanged"
else
  bad "PACKAGE_FILES.sha256 is missing: unzip the package again"
fi

echo "== 2/4 base: $BASE"
if [ ! -d "$BASE" ] && [ -z "$GIVEN" ]; then
  info "no VLM_Spot_Inspector_BASE folder inside: this package only updates robots that already have the base"; NOBASE=1
elif [ ! -d "$BASE" ]; then
  bad "no base folder at $BASE"
elif [ ! -f "$BASE/SHA256SUMS" ]; then
  bad "$BASE has no SHA256SUMS (copy the whole VLM_Spot_Inspector_BASE folder)"
else
  same=0; total=0; before=$PROBLEMS
  while read -r sha rel; do
    total=$((total + 1))
    want_pilot=$(sums_lines "$KIT/tools/base_expected.sha256" | awk -v r="$rel" '$2 == r {print $1}')
    if [ -f "$BASE/$rel" ]; then
      src="whole"; size=$(stat -c %s "$BASE/$rel")
      [ "$size" -gt 0 ] || { bad "$rel is empty (an unfinished download?)"; continue; }
      printf '  ...      %s (%s MB): checking\n' "$rel" "$((size / 1000000))"
      got=$(sha256sum "$BASE/$rel" | cut -d' ' -f1)
    else
      mapfile -t parts < <(ls -1 "$BASE/$rel".part[0-9]* 2>/dev/null | sort -V)
      if [ "${#parts[@]}" = 0 ]; then bad "$rel is not in the base folder"; continue; fi
      src="${#parts[@]} parts"; size=0; for p in "${parts[@]}"; do size=$((size + $(stat -c %s "$p"))); done
      printf '  ...      %s (%s MB in %s): checking\n' "$rel" "$((size / 1000000))" "$src"
      got=$(cat "${parts[@]}" | sha256sum | cut -d' ' -f1)
    fi
    if [ "$got" != "$sha" ]; then
      bad "$rel ($src) does not match its checksum: damaged or incomplete copy. Copy it again from the NUC."
    else
      ok "$rel ($((size / 1000000)) MB, $src)"
      [ "$sha" = "$want_pilot" ] && same=$((same + 1))
    fi
  done < <(sums_lines "$BASE/SHA256SUMS")
  for rel in $(sums_lines "$KIT/tools/base_expected.sha256" | awk '{print $2}'); do
    sums_lines "$BASE/SHA256SUMS" | awk '{print $2}' | grep -qxF "$rel" || bad "$rel is not listed in $BASE/SHA256SUMS"
  done
  if [ "$same" = 5 ] && [ "$total" = 5 ]; then ok "the base is exactly the one exported from the OC19 pilot robot on 2 Dec (5 files)"
  else info "$same of the 5 files are the ones exported from the OC19 pilot on 2 Dec (a newer base is fine if its files are OK above)"; fi
  # opened, not only compared: complete Docker image (every layer) and complete model files
  if [ "$PROBLEMS" != "$before" ]; then
    :   # a file is missing or does not match: copy it again first, opening it adds nothing
  elif command -v python3 >/dev/null 2>&1; then
    what=--models-only; [ "$DEEP" = 1 ] && what=--all
    python3 -I "$KIT/tools/check_base_files.py" "$what" "$BASE" || PROBLEMS=$((PROBLEMS + 1))
  else
    info "python3 not on this computer: the model files were compared, not opened"
  fi
  if [ "$DEEP" = 0 ] && [ "$PROBLEMS" = "$before" ]; then
    if [ -f "$BASE/BASE_CHECKED.txt" ] && diff -q <(sums_lines "$BASE/SHA256SUMS" | sort) \
         <(sums_lines "$BASE/BASE_CHECKED.txt" | sort) >/dev/null; then
      ok "Docker image opened and found complete when the package was made ($(head -1 "$BASE/BASE_CHECKED.txt" | tr -d '\r'))"
    else
      info "the Docker image was not opened yet (only compared): run  bash linux/CHECK_PACKAGE.sh --deep  once"
    fi
  fi
fi

echo "== 3/4 site asset tables"
found=0
for t in "$KIT"/sites/*/assets.csv; do
  [ -f "$t" ] || continue
  name=$(basename "$(dirname "$t")"); [ "$name" = TEMPLATE ] && continue
  if head -1 "$t" | tr -d '\r\357\273\277' | grep -q '^asset_id_or_action,instrument'; then
    ok "sites/$name/assets.csv ($(( $(wc -l < "$t") - 1 )) rows)"; found=$((found + 1))
  else bad "sites/$name/assets.csv does not start with asset_id_or_action,instrument,..."; fi
done
[ "$found" -gt 0 ] || info "no site table (the reader then works from the photos and names only)"
if [ -f "$KIT/sites/DEFAULT" ]; then
  d=$(tr -d '\r' < "$KIT/sites/DEFAULT" | head -1 | tr -d '[:space:]')
  if [ -f "$KIT/sites/$d/assets.csv" ]; then ok "INSTALL_ALL puts sites/$d/assets.csv on every robot (sites/DEFAULT)"
  else bad "sites/DEFAULT names $d, which has no assets.csv"; fi
fi

echo "== 4/4 tools on this computer"
for t in ssh scp sftp ssh-keygen tar sha256sum setsid; do
  if command -v "$t" >/dev/null 2>&1; then ok "$t"; else bad "$t (install openssh-client / coreutils)"; fi
done

echo
if [ "$PROBLEMS" = 0 ] && [ "$NOBASE" = 1 ]; then
  echo "PACKAGE OK FOR UPDATES ONLY: no base inside, so only for robots that already have it. A new robot needs the full package."
elif [ "$PROBLEMS" = 0 ]; then
  echo "PACKAGE OK: ready for a robot. Next: cable in Spot's rear port, then  bash linux/INSTALL_ALL.sh"
else
  echo "PACKAGE NOT READY: $PROBLEMS problem(s) above."
  exit 1
fi
