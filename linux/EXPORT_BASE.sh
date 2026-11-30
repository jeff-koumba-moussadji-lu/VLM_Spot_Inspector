#!/usr/bin/env bash
# For the person preparing the rollout, once: copy the base (Docker image + model files) FROM a robot that
# already has it into a local folder, to upload to OneDrive.   bash linux/EXPORT_BASE.sh ~/VLM_Spot_Inspector_BASE
source "$(dirname -- "$0")/_robot.sh"
OUT="${1:-}"; [ -n "$OUT" ] || { echo "STOPPED: give a local output folder, e.g.  bash linux/EXPORT_BASE.sh ~/VLM_Spot_Inspector_BASE"; exit 2; }
[ -e "$OUT" ] && { echo "STOPPED: $OUT already exists; give a new folder"; exit 2; }
EXP=/data/home/spot/gauge-ai-base-export
put_tools
tools export-base "$EXP"
echo "== Downloading to $OUT (several GB) ..."
mkdir -p "$OUT"
rcp -r "$(to "$EXP/image")" "$(to "$EXP/models")" "$(to "$EXP/SHA256SUMS")" "$(to "$EXP/BASE_INFO.txt")" "$OUT/"
( cd "$OUT" && sha256sum -c SHA256SUMS ) || { echo "STOPPED: the download does not match; run again"; exit 1; }
rssh "rm -rf $EXP" && echo "Removed the export copy on the Core I/O."
echo "EXPORT_BASE: DONE. Upload the whole folder $OUT to OneDrive (keep the folder structure)."
