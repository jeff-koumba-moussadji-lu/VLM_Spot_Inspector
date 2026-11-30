#!/usr/bin/env bash
# Is the reader running? Counts and latest results.
source "$(dirname -- "$0")/_robot.sh"
on_coreio status "$@"
