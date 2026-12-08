#!/bin/sh
# Installs the `onekey` command. Works on Linux, macOS and Termux.
set -eu
cd "$(dirname "$0")"

if command -v pipx >/dev/null 2>&1; then
    pipx install --force .
else
    python3 -m pip install --user --upgrade .
fi

echo
echo "Installed. Next steps:"
echo "  onekey setup     # paste your one API key"
echo "  onekey doctor    # check everything is wired up"
echo "  onekey run \"add input validation to my script\""
