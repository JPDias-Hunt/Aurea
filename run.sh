#!/usr/bin/env sh
# Linux / macOS / Android (Termux) launcher.  Usage: ./run.sh [port]
set -e
cd "$(dirname "$0")"
[ -d .venv ] || python3 -m venv .venv
. .venv/bin/activate
pip install -q -r requirements.txt
exec uvicorn server.main:app --host 0.0.0.0 --port "${1:-8000}" --workers 1
