#!/usr/bin/env bash
set -Eeuo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
target=/data/home/spot/Spot_Autowalk_AI_v0.2.0
python3 "$here/VERIFY_PACKAGE.py"
bash "$here/BUILD_RUNTIME.sh"
python3 "$here/APPLY_ON_COREIO.py"
python3 "$here/SELECT_RUNTIME.py"
cd "$target"
trial_status=0
bash TRY_ONE_IMAGE.sh || trial_status=$?
bash RESULTS.sh || true
bash DIAGNOSE_MODEL.sh || true
if (( trial_status != 0 )); then
  echo 'The candidate did not complete the guarded one-image trial. Keep the output above for diagnosis.' >&2
  exit "$trial_status"
fi
echo 'One-image trial completed. Inspect its value, unit, marks and timing before starting continuous processing.'
echo 'Next: cd /data/home/spot/Spot_Autowalk_AI_v0.2.0 && bash START_PIPELINE.sh'
