#!/bin/bash
# PC2Sonos uninstaller for Debian and Ubuntu:  ./uninstall.sh [--purge]
# Stops the app, restores the default output, removes the virtual output,
# the menu and autostart entries and the virtualenv. Settings and log in
# ~/.config/PC2Sonos are kept unless --purge is given.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
DATA_DIR="$CONFIG_HOME/PC2Sonos"
VENV="$HERE/venv"
say() { printf '\033[1;32m==>\033[0m %s\n' "$*"; }

say "Stopping PC2Sonos"
pkill -TERM -f "$HERE/main.py" 2>/dev/null && sleep 3
pkill -KILL -f "$HERE/main.py" 2>/dev/null

if [[ -x "$VENV/bin/python" ]]; then
  say "Restoring the default output"  # no-op if it already shut down cleanly
  (cd "$HERE" && "$VENV/bin/python" linux_audio.py restore)
fi

rm -f "$CONFIG_HOME/autostart/pc2sonos.desktop" \
      "${XDG_DATA_HOME:-$HOME/.local/share}/applications/pc2sonos.desktop"
rm -rf "$VENV"
if [[ "${1:-}" == "--purge" ]]; then
  say "Removing settings and logs"; rm -rf "$DATA_DIR"
else
  say "Settings and log kept in: $DATA_DIR  (pass --purge to delete)"
fi
say "Done."
