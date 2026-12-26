#!/usr/bin/env sh
# Run Ledger on this computer only (Linux / macOS / Termux). Sets itself up on first run.
set -e
cd "$(dirname "$0")"
[ -d .venv ] || python3 -m venv .venv
. .venv/bin/activate
pip install -q -r requirements.txt
exec python local.py "$@"
