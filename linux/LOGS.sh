#!/usr/bin/env bash
# Last lines of the service logs (for support).
source "$(dirname -- "$0")/_robot.sh"
on_coreio logs "$@"
