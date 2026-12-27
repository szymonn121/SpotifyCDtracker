#!/bin/sh
# Linux: creates the virtual environment and a menu entry.
set -e
dir=$(dirname "$(readlink -f "$0")")
for cmd in python3 pactl parecord; do
    command -v "$cmd" >/dev/null || { echo "Missing: $cmd (see README.md)" >&2; exit 1; }
done
python3 -m venv "$dir/.venv"
"$dir/.venv/bin/pip" install -q -r "$dir/requirements.txt"
apps="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
mkdir -p "$apps"
cat > "$apps/cdtracker.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=CD tracker
Comment=Shows on Spotify and Discord which CD you are listening to
Exec="$dir/.venv/bin/python" "$dir/app.py"
Icon=$dir/assets/icon.png
Terminal=false
Categories=AudioVideo;Audio;
Keywords=spotify;cd;music;discord;
EOF
echo "Done. Start “CD tracker” from your menu."
