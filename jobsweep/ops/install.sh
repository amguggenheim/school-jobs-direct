#!/bin/bash
# install.sh — schedule (or reschedule) the weekly sweep via launchd.
# Idempotent: safe to re-run after editing the plist.
set -euo pipefail
PLIST="com.oneboard.jobsweep.plist"
SRC="/Users/aaronguggenheim/oneboard-app/jobsweep/ops/$PLIST"
DEST="$HOME/Library/LaunchAgents/$PLIST"
LABEL="com.oneboard.jobsweep"

plutil -lint "$SRC"
mkdir -p "$HOME/Library/LaunchAgents" "/Users/aaronguggenheim/oneboard-app/logs/jobsweep"
cp "$SRC" "$DEST"

# bootout first so a re-run picks up plist edits; ignore "not loaded".
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$DEST"
echo "Scheduled. Verify with: launchctl list | grep $LABEL"
echo "Run it once now, without waiting for Sunday 18:00:  launchctl kickstart -p gui/$(id -u)/$LABEL"
