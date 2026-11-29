#!/bin/sh
# Removes the transcription job installed by install.sh. Leaves the log, models and the store worktree.
set -eu
label=com.f1data.transcribe
launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
rm -f "$HOME/Library/LaunchAgents/$label.plist"
echo "uninstalled $label"
