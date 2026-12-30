#!/bin/bash
# Installs reason-mcp on macOS: ~/reason-mcp + Reason Remote files + Claude Desktop config entry.
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="$HOME/reason-mcp"
UV="$(command -v uv || true)"
for c in "$HOME/.local/bin/uv" /opt/homebrew/bin/uv /usr/local/bin/uv; do
  if [ -z "$UV" ] && [ -x "$c" ]; then UV="$c"; fi
done
if [ -z "$UV" ]; then echo "ERROR: uv not found. Install it from https://docs.astral.sh/uv/ and run this script again."; exit 1; fi

echo "1/4 Copying files to $DEST"
mkdir -p "$DEST"
cp -R "$SRC/." "$DEST/"
echo "2/4 Installing Python 3.12 and the libraries"
"$UV" venv --quiet --allow-existing --python 3.12 "$DEST/.venv"
"$UV" pip install --quiet --reinstall-package reason-mcp --python "$DEST/.venv/bin/python" "$DEST"
echo "3/4 Adding the Claude control surface to Reason"
"$DEST/.venv/bin/python" "$DEST/tools/install_remote.py"
echo "4/4 Adding reason to the Claude Desktop settings"
"$DEST/.venv/bin/python" "$DEST/tools/add_to_claude.py"
"$DEST/.venv/bin/python" -c "import reason_mcp.server, mido; print('MIDI ports:', mido.get_output_names())"
echo "DONE. Restart Reason and Claude."
