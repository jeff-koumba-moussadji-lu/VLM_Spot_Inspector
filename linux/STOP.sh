#!/usr/bin/env bash
# Switch the reader off; stays off after reboots until START. Photos and results kept.
source "$(dirname -- "$0")/_robot.sh"
on_coreio stop "$@"
