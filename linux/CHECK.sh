#!/usr/bin/env bash
# Step 2: check what is present and missing on the Core I/O. Changes nothing.
source "$(dirname -- "$0")/_robot.sh"
for t in ssh scp tar sha256sum; do command -v $t >/dev/null || { echo "MISSING on this computer: $t"; exit 1; }; done
put_tools
tools preflight
