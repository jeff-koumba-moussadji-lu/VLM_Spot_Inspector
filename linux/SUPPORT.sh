#!/usr/bin/env bash
# Collect check + status + logs + latest results into one text file to send to support.
source "$(dirname -- "$0")/_robot.sh"
OUT="$KIT/support_${ROBOT_NAME:-robot}_$(date +%Y%m%d_%H%M%S).txt"
put_tools
# Nothing here asks for the Core I/O password (no terminal, NO_PROMPT=1): the output is written to a file.
on_coreio() { rssh "NO_PROMPT=1 bash $REMOTE/app/service/coreio.sh $*"; }
tools()     { rssh "NO_PROMPT=1 bash $REMOTE/tools/coreio_tools.sh $*"; }
{ echo "VLM_Spot_Inspector support bundle $(date -u +%Y-%m-%dT%H:%M:%SZ)"; cat "$KIT/robot.conf" 2>/dev/null || true
  echo "### CHECK"; tools preflight || true
  echo "### STATUS"; on_coreio status || true
  echo "### RESULTS"; on_coreio results --limit 40 || true
  echo "### LOGS"; on_coreio logs || true
  echo "### MEMORY"; tools memory-report || true; } 2>&1 | tee "$OUT"
echo "Written: $OUT"
