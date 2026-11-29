#!/bin/sh
# Installs the 3-hourly transcription job (launchd, this user only). Undo with uninstall.sh.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../.." && pwd)
uv=$(command -v uv) || { echo "uv not found on PATH" >&2; exit 1; }
label=com.f1data.transcribe
dest="$HOME/Library/LaunchAgents/$label.plist"
log="$HOME/Library/Logs/f1data-transcribe.log"

mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
sed -e "s|__UV__|$uv|g" -e "s|__REPO__|$repo|g" -e "s|__LOG__|$log|g" "$here/$label.plist" > "$dest"
plutil -lint "$dest" >/dev/null
launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$dest"
echo "installed $dest (every 3 h while awake, on AC power only)"
echo "log: $log"
echo "run now: launchctl kickstart gui/$(id -u)/$label"
