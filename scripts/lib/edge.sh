# edge.sh — put an app's new config live when its installer runs on a running stack.
#
# Source it after common.sh. `supervise` leaves a running service alone, so without
# this a re-run would write new config that nothing loads.

# shellcheck shell=bash

# restart_supervised NAME -- cmd ...   like supervise, but replaces a running NAME.
restart_supervised() {
  unsupervise "$1"
  supervise "$@"
}
