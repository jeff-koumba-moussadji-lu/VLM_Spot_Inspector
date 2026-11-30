#!/usr/bin/env bash
# Restart the reader.
source "$(dirname -- "$0")/_robot.sh"
on_coreio restart "$@"
