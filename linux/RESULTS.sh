#!/usr/bin/env bash
# Latest readings (add --limit 100 for more, --json for everything).
source "$(dirname -- "$0")/_robot.sh"
on_coreio results "$@"
