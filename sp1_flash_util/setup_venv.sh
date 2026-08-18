#!/usr/bin/env bash
# Create a local virtualenv with the one dependency, next to this script.
#
#   ./setup_venv.sh          # creates ./venv
#   ./venv/bin/python sp1_flash.py --list-ports
#
# You do not need this if pyserial is already importable by your python3 --
# check with:  python3 -c "import serial; print(serial.__version__)"
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
py="${PYTHON:-python3}"

"$py" -m venv "$here/venv"
"$here/venv/bin/python" -m pip install --upgrade pip
"$here/venv/bin/python" -m pip install -r "$here/requirements.txt"

echo
echo "done. Verify with:"
echo "  $here/venv/bin/python $here/sp1_flash.py --list-ports"
