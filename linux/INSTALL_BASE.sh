#!/usr/bin/env bash
# Step 3, once per robot: put the Docker image and the Qwen3-VL model files on the Core I/O.
#   bash linux/INSTALL_BASE.sh                     (the base inside this package)
#   bash linux/INSTALL_BASE.sh /path/to/VLM_Spot_Inspector_BASE
# Copies only what the Core I/O does not have yet. A stopped copy continues where it stopped: run it again.
# Big files may also be in parts (<file>.part00, .part01 ... e.g. from a FAT32 USB drive): they are joined on the Core I/O.
source "$(dirname -- "$0")/_robot.sh"
BASE="${1:-}"
[ -z "$BASE" ] && [ -f "$KIT/VLM_Spot_Inspector_BASE/SHA256SUMS" ] && BASE="$KIT/VLM_Spot_Inspector_BASE"   # inside the package
put_tools
echo "== Is the base already on the Core I/O?"
if tools verify-base; then echo "Base already installed. Nothing to do. Next:  bash linux/INSTALL.sh"; exit 0; fi
[ -n "$BASE" ] && [ -f "$BASE/SHA256SUMS" ] || { echo "STOPPED: this package has no VLM_Spot_Inspector_BASE folder inside (with SHA256SUMS, image/, models/). Use the full package, or give the base folder:  bash linux/INSTALL_BASE.sh <folder>"; exit 2; }
echo "== Copying what the Core I/O still needs (up to 10 GB: about 10 minutes on the rear ethernet cable, much longer on Wi-Fi)."
echo "   If it stops, run this again: the copy continues where it stopped."
send_base "$BASE"
tools install-base "$REMOTE/base_upload" || { echo "STOPPED: see above. Run this again: only damaged or missing files are copied."; exit 1; }
echo "Next:  bash linux/INSTALL.sh"
