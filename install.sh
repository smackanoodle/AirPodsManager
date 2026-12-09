#!/bin/sh
# Installs AirPods Manager for the current user: a venv, the launcher in the app menu.
# Uses the distro's PyQt6 if it has one; otherwise installs PyQt6 into the venv with pip,
# so no root is needed (Arch, SteamOS, or any distro without a PyQt6 package).
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"

if ! python3 -c "import venv, ensurepip" 2>/dev/null; then
    echo "Python's venv module is missing. Install it first, e.g.:  sudo apt install python3-venv"
    exit 1
fi
[ -d "$DIR/venv" ] || python3 -m venv --system-site-packages "$DIR/venv"
PY="$DIR/venv/bin/python"
"$PY" -m pip install -q --upgrade pip
"$PY" -m pip install -q -r "$DIR/requirements.txt"
if ! "$PY" -c "import PyQt6.QtWidgets" 2>/dev/null; then
    echo "No PyQt6 from your distro; installing it into the app's venv (about 100 MB)..."
    "$PY" -m pip install -q "PyQt6>=6.4"
fi
if ! "$PY" -c "import socket; socket.BTPROTO_L2CAP" 2>/dev/null; then
    echo "Note: this Python has no Bluetooth socket support, so AAP (1% battery, ear detection,"
    echo "noise control) won't work. Battery will come from the Bluetooth broadcast instead."
fi
command -v pactl >/dev/null 2>&1 || \
    echo "Note: pactl not found; the audio profile switch is disabled (install pipewire-pulse or libpulse)."

chmod +x "$DIR/airpods-manager" "$DIR/airpods_manager.py" "$DIR/tools/capture_states.py"
APPS="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
mkdir -p "$APPS"
rm -f "$APPS/airpods-manager.desktop"
sed "s|@DIR@|$DIR|g" "$DIR/airpods-manager.desktop.in" > "$APPS/airpods-manager.desktop"
echo "Installed. Start \"AirPods Manager\" from the app menu or run $DIR/airpods-manager"
