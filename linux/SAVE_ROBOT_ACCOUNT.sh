#!/usr/bin/env bash
# Only if STATUS says NEEDS A ROBOT LOGIN: save a Spot robot account for the service.
source "$(dirname -- "$0")/_robot.sh"
on_coreio save-account "$@"
