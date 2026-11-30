#!/usr/bin/env bash
source "$(dirname "$0")/_common.sh"
case "$(uname -m)" in aarch64|arm64) ;; *) echo 'Run this on CORE I/O (ARM64).'; exit 2 ;; esac
if [[ "$(id -u)" == 0 ]]; then echo 'Run as spot, not sudo bash.'; exit 2; fi
sudo -v
exec "$PYTHON_BIN" -u -m mission_inspection.model_service start "$@"
