#!/bin/bash
# PC2Sonos installer for Debian and Ubuntu (run from this folder):  ./install.sh
#
#   --no-autostart   don't start PC2Sonos at login
#   --no-start       don't start it now
#
# 1. Installs the system packages it needs with apt (asks for your password).
# 2. Creates a Python virtualenv here and installs the dependencies.
# 3. Adds PC2Sonos to the applications menu and to the desktop's autostart.
# 4. Starts it.
#
# Run it as yourself, not with sudo. Re-running is safe.
# ./uninstall.sh reverses it.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
DATA_DIR="$CONFIG_HOME/PC2Sonos"
AUTOSTART_FILE="$CONFIG_HOME/autostart/pc2sonos.desktop"
MENU_FILE="${XDG_DATA_HOME:-$HOME/.local/share}/applications/pc2sonos.desktop"
VENV="$HERE/venv"
AUTOSTART=1
START=1

say() { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n' "$*"; }

for arg in "$@"; do
  case "$arg" in
    --no-autostart) AUTOSTART=0 ;;
    --no-start) START=0 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

if [[ "$(uname -s)" != "Linux" ]] || ! command -v apt-get >/dev/null 2>&1; then
  echo "This installer is for Debian, Ubuntu and their relatives (apt)." >&2; exit 1
fi
if [[ $EUID -eq 0 ]]; then
  echo "Run this as your normal user, without sudo: PC2Sonos captures your own session's audio." >&2; exit 1
fi

# --- 1. system packages ---------------------------------------------------------
missing() { ! dpkg-query -W -f='${Status}' "$1" 2>/dev/null | grep -q "install ok installed"; }

need=()
for pkg in python3-venv pulseaudio-utils; do
  if missing "$pkg"; then need+=("$pkg"); fi
done
# the tray icon is optional: the dashboard works without it
tray=()
for pkg in python3-gi gir1.2-ayatanaappindicator3-0.1; do
  if missing "$pkg"; then tray+=("$pkg"); fi
done
if (( ${#need[@]} + ${#tray[@]} )); then
  say "Installing system packages: ${need[*]:-} ${tray[*]:-}"
  sudo apt-get update -q
  if (( ${#need[@]} )); then sudo apt-get install -y "${need[@]}"; fi
  if (( ${#tray[@]} )); then
    sudo apt-get install -y "${tray[@]}" || warn "No tray icon support on this system; use the dashboard."
  fi
fi

python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || {
  warn "Python 3.10 or newer is required (Debian 12+, Ubuntu 22.04+)."; exit 1; }

# --- 2. Python environment ------------------------------------------------------
if [[ ! -x "$VENV/bin/python" ]]; then
  say "Creating virtualenv"
  # system site packages: the tray icon needs the distribution's python3-gi
  python3 -m venv --system-site-packages "$VENV"
fi
say "Installing Python dependencies"
"$VENV/bin/pip" install --quiet --upgrade pip
# --upgrade: an old system copy of a dependency must not stand in for a
# current one (Sonos gets MP3, which needs a recent soundfile/libsndfile)
"$VENV/bin/pip" install --quiet --upgrade -r "$HERE/requirements.txt"

mkdir -p "$DATA_DIR"

if ! pactl info >/dev/null 2>&1; then
  warn "No PulseAudio or PipeWire sound server answered. PC2Sonos needs one."
  warn "On a desktop without it:  sudo apt install pipewire-pulse   then log out and in."
fi

# --- 3. menu entry and autostart --------------------------------------------------
desktop_entry() {  # $1 = file, $2 = extra environment
  mkdir -p "$(dirname "$1")"
  cat > "$1" <<ENTRY
[Desktop Entry]
Type=Application
Name=PC2Sonos
Comment=Play this computer's audio on your Sonos speakers
Exec=env PC2SONOS_LOG=1 $2 "$VENV/bin/python" "$HERE/main.py"
Icon=audio-speakers
Terminal=false
Categories=AudioVideo;Audio;
ENTRY
}
# from the menu, opening it again while it runs shows the dashboard
desktop_entry "$MENU_FILE" "PC2SONOS_OPEN=1"
if (( AUTOSTART )); then
  desktop_entry "$AUTOSTART_FILE" ""
  say "PC2Sonos will start when you log in"
else
  rm -f "$AUTOSTART_FILE"
fi

# --- 4. firewall ------------------------------------------------------------------
# Reported, not changed: opening ports is your call.
if grep -qi '^ENABLED=yes' /etc/ufw/ufw.conf 2>/dev/null; then
  warn "The ufw firewall is on. Sonos has to reach this computer; allow your home network:"
  warn "    sudo ufw allow from 192.168.1.0/24 to any port 5757 proto tcp   # the audio stream"
  warn "    sudo ufw allow from 192.168.1.0/24 proto udp                    # finding speakers"
  warn "(use your own network's address range)"
fi

# --- 5. start ---------------------------------------------------------------------
if (( START )); then
  say "Starting PC2Sonos"
  pkill -TERM -f "$HERE/main.py" 2>/dev/null && sleep 2 || true
  PC2SONOS_LOG=1 setsid -f "$VENV/bin/python" "$HERE/main.py" >/dev/null 2>&1 </dev/null
fi

cat <<MSG

PC2Sonos is installed.

  Dashboard:  http://127.0.0.1:5757   (opens automatically on first run)
  Stop it:    pkill -TERM -f "$HERE/main.py"
  Log:        $DATA_DIR/pc2sonos.log
  Settings:   $DATA_DIR/config.json

While it runs, your default output is the virtual output "PC2Sonos"; your
previous one comes back when PC2Sonos stops. Keep this folder: PC2Sonos
runs from it.
MSG
