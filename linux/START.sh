#!/usr/bin/env bash
# Switch the reader on (also after every power-up).
source "$(dirname -- "$0")/_robot.sh"
on_coreio start "$@"
