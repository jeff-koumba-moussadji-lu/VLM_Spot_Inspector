#!/usr/bin/env bash
source "$(dirname "$0")/_common.sh"
mkdir -p "$HOME/Downloads"
FILE="$HOME/Downloads/Mission_Inspection_$(date -u +%Y%m%dT%H%M%SZ)_$$.zip"
exec "$PYTHON_BIN" -m mission_inspection export --output "$FILE" "$@"
