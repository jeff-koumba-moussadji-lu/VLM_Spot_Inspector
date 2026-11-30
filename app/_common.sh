#!/usr/bin/env bash
set -Eeuo pipefail
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
cd "$ROOT"
export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
export MISSION_SPOOL="${MISSION_SPOOL:-$HOME/autowalk-ai-data}"
PYTHON_BIN="${PYTHON:-python3}"
"$PYTHON_BIN" -c 'import sys; assert sys.version_info >= (3,8), "Python 3.8+ required"'

if [ -d "$ROOT/.sdk" ]; then
  export PYTHONPATH="$ROOT/.sdk${PYTHONPATH:+:$PYTHONPATH}"
fi
