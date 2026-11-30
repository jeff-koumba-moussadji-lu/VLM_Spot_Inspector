#!/usr/bin/env bash
# Optional: put this site's asset table on the Core I/O. Used from the next photo on; no restart.
#   bash linux/ASSET_TABLE.sh sites/MYSITE/assets.csv
source "$(dirname -- "$0")/_robot.sh"
FILE="${1:-}"
[ -n "$FILE" ] && [ ! -f "$FILE" ] && [ -f "$KIT/$FILE" ] && FILE="$KIT/$FILE"   # path given from the top folder
[ -n "$FILE" ] && [ -f "$FILE" ] || { echo "STOPPED: give the csv, e.g.  bash linux/ASSET_TABLE.sh sites/MYSITE/assets.csv"; exit 2; }
head -1 "$FILE" | tr -d '\r\357\273\277' | grep -q '^asset_id_or_action,instrument' \
  || { echo "STOPPED: $FILE does not start with the header asset_id_or_action,instrument,..."; exit 2; }
put_tools
rcp -q "$FILE" "$(to "$REMOTE/assets_upload.csv")"
rssh "bash $REMOTE/tools/coreio_tools.sh put-assets $REMOTE/assets_upload.csv"
on_coreio status | grep -E 'VLM_Spot_Inspector|Spot Gauge AI|^Assets' || true
