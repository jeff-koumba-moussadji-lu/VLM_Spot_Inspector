#!/usr/bin/env bash
# Step 3, once per robot: put the Docker image and the Qwen3-VL model files on the Core I/O.
#   bash linux/INSTALL_BASE.sh /path/to/VLM_Spot_Inspector_BASE      (the folder downloaded from OneDrive)
# Skips the upload when the Core I/O already has a good base.
source "$(dirname -- "$0")/_robot.sh"
BASE="${1:-}"
put_tools
echo "== Is the base already on the Core I/O?"
if tools verify-base; then echo "Base already installed. Nothing to do. Next:  bash linux/INSTALL.sh"; exit 0; fi
[ -n "$BASE" ] && [ -f "$BASE/SHA256SUMS" ] || { echo "STOPPED: give the base folder (with SHA256SUMS, image/, models/), e.g.  bash linux/INSTALL_BASE.sh ~/Downloads/VLM_Spot_Inspector_BASE"; exit 2; }
echo "== Checking the downloaded base on this computer (a few minutes)"
( cd "$BASE" && sha256sum -c SHA256SUMS ) || { echo "STOPPED: the download is damaged or incomplete; download it again"; exit 1; }
echo "== Uploading to the Core I/O ($(du -sh "$BASE" | cut -f1); 15 to 60 minutes, longer on Wi-Fi). Keep this window open."
rssh "rm -rf $REMOTE/base_upload && mkdir -p $REMOTE/base_upload"
rcp -r "$BASE/image" "$BASE/models" "$BASE/SHA256SUMS" "$(to "$REMOTE/base_upload/")"
tools install-base "$REMOTE/base_upload"
echo "Next:  bash linux/INSTALL.sh"
