#!/usr/bin/env bash
# Go back to the version that was installed before the last INSTALL.
source "$(dirname -- "$0")/_robot.sh"
put_tools
tools rollback
