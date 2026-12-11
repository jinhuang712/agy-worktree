#!/bin/sh
# AGY hook wrapper: agy-wt hook session-start reads the hook payload on stdin.
here=${0%/*}
[ "$here" = "$0" ] && here=.
exec python3 "$here/../scripts/agy_wt.py" hook session-start
