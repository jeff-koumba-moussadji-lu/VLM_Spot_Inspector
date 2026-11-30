#!/usr/bin/env bash
# Run once on the Core I/O, inside the deployed kit. No sudo, no network, no model.
# Verifies the kit, unpacks the bundled libraries, proves they work and times one sample read.
set -Eeuo pipefail
cd "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
echo '== 1/5 package checksums'
python3 VERIFY_PACKAGE.py
echo '== 2/5 Spot SDK (bundled)'
if [[ -d .sdk ]]; then echo '.sdk already installed'; else python3 INSTALL_BUNDLED_SDK.py; fi
echo '== 3/5 vision libraries (bundled)'
if [[ -d .vision ]]; then echo '.vision already installed'; else python3 -I INSTALL_VISION.py; fi
echo '== 4/5 self-test'
bash CHECK_VISION.sh
echo '== 5/5 two sample reads on this machine (rendered drawings: timing only, not accuracy)'
bash READ_GAUGE_IMAGE.sh examples/rendered_gauge_6p3_bar.png examples/rendered_display_vfd.png --out /tmp/gauge-trial-output
echo
echo 'READY. Next:'
echo '  bash SETUP_GAUGE.sh --username <Spot robot account>'
echo '     (or, to keep the settings of the earlier kit:  bash SETUP_GAUGE.sh --import-from /data/home/spot/Spot_Autowalk_Pilot_v0.6.0)'
echo '  bash START_GAUGE_PIPELINE.sh'
