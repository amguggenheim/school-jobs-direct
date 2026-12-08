#!/bin/bash
# install.sh — schedule (or reschedule) the weekly sweep via launchd.
# Idempotent: safe to re-run after editing the plist.
set -euo pipefail
# The repo root, derived from this script's own location so a fresh clone
# works wherever it lands (previously hardcoded to one Mac's home directory).
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
PLIST="com.oneboard.jobsweep.plist"
SRC="$REPO/jobsweep/ops/$PLIST"
DEST="$HOME/Library/LaunchAgents/$PLIST"
LABEL="com.oneboard.jobsweep"

plutil -lint "$SRC"
mkdir -p "$HOME/Library/LaunchAgents" "$REPO/logs/jobsweep"
cp "$SRC" "$DEST"
# The plist template names the original checkout; rewrite those paths to
# this clone on install so the scheduled job actually runs from here.
sed -i '' "s|/Users/aaronguggenheim/oneboard-app|$REPO|g" "$DEST"

# bootout first so a re-run picks up plist edits; ignore "not loaded".
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$DEST"
echo "Scheduled. Verify with: launchctl list | grep $LABEL"
echo "Run it once now, without waiting for Sunday 18:00:  launchctl kickstart -p gui/$(id -u)/$LABEL"
