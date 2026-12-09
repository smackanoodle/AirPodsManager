#!/bin/sh
# Installs AirPods Manager for the current user: a venv (using the system PyQt6),
# the launcher in the app menu, and optionally autostart.
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
if ! python3 -c "import PyQt6" 2>/dev/null; then
    echo "PyQt6 is missing. Install it first, e.g.:  sudo dnf install python3-pyqt6   (or: sudo apt install python3-pyqt6)"
    exit 1
fi
[ -d "$DIR/venv" ] || python3 -m venv --system-site-packages "$DIR/venv"
"$DIR/venv/bin/pip" install -q -r "$DIR/requirements.txt"
chmod +x "$DIR/airpods-manager" "$DIR/airpods_manager.py" "$DIR/tools/capture_states.py"
APPS="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
mkdir -p "$APPS"
rm -f "$APPS/airpods-manager.desktop"
sed "s|@DIR@|$DIR|g" "$DIR/airpods-manager.desktop.in" > "$APPS/airpods-manager.desktop"
echo "Installed. Start \"AirPods Manager\" from the app menu or run $DIR/airpods-manager"
