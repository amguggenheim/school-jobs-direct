#!/bin/bash
# check_jobsweep.sh — "is the scheduled sweep still alive?" Run it any time.
#
# A daily job that quietly stops is indistinguishable from a quiet job
# market. This reads the breadcrumb run_jobsweep.sh drops on every
# successful run and complains if it has gone stale.
set -uo pipefail
# The repo root, derived from this script's own location so a fresh clone
# works wherever it lands (previously hardcoded to one Mac's home directory).
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
LOG_DIR="$REPO/logs/jobsweep"
STALE_AFTER_HOURS=48

echo "launchd job:"
launchctl list 2>/dev/null | grep -E "com\.oneboard\.jobsweep" || echo "  NOT LOADED — the sweep is not scheduled."

if [[ -f "$LOG_DIR/last_success" ]]; then
    LAST="$(cat "$LOG_DIR/last_success")"
    LAST_EPOCH=$(date -j -f "%Y-%m-%dT%H:%M:%SZ" "$LAST" +%s 2>/dev/null || echo 0)
    AGE_H=$(( ( $(date +%s) - LAST_EPOCH ) / 3600 ))
    echo "last successful run: $LAST (${AGE_H}h ago)"
    [[ "$AGE_H" -gt "$STALE_AFTER_HOURS" ]] && echo "  *** STALE — no successful run in ${AGE_H}h. Check $LOG_DIR."
else
    echo "last successful run: NEVER (no breadcrumb at $LOG_DIR/last_success)"
fi

echo "recent logs:"
ls -1t "$LOG_DIR"/*.log 2>/dev/null | head -5 | sed 's/^/  /' || echo "  none"
echo "last 15 log lines:"
tail -15 "$(ls -1t "$LOG_DIR"/*.log 2>/dev/null | head -1)" 2>/dev/null | sed 's/^/  /' || echo "  none"
