#!/usr/bin/env bash
# Remove the boot service. Program, photos and results stay on /data.
source "$(dirname -- "$0")/_robot.sh"
on_coreio uninstall "$@"
