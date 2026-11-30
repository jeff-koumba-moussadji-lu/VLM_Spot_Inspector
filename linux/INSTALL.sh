#!/usr/bin/env bash
# Step 4: install (or upgrade) the reader on the Core I/O. Earlier settings, queue and results are kept.
source "$(dirname -- "$0")/_robot.sh"
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
echo "Packing the kit ($(cat "$KIT/app/VERSION")) ..."
tar -C "$KIT" -czf "$TMP/kit.tgz" app
put_tools
echo "Copying the kit to the Core I/O ..."
rcp -q "$TMP/kit.tgz" "$(to "$REMOTE/kit_upload.tgz")"
rssh "bash $REMOTE/tools/coreio_tools.sh unpack-kit $REMOTE/kit_upload.tgz"
rssh_t "bash $REMOTE/incoming/app/service/coreio.sh install"
