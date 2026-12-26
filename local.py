#!/usr/bin/env python3
"""Run Ledger on this computer only: no server to set up, nothing exposed to the network.

    python local.py              start (or reopen) the app and open it in your browser
    python local.py --no-browser start without opening a browser
    python local.py --port 9000  use another port
    python local.py --data-dir D keep the database in folder D

Your data lives in a per-user folder (printed at startup), so moving or updating this project
folder never loses it. Press Ctrl+C in this window to stop.
"""
import argparse
import json
import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def default_data_dir() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "Ledger"
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "ledger"


def ledger_running(port: int) -> bool:
    """True if a Ledger instance already answers on this port."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1) as r:
            return "scheduler" in json.loads(r.read())
    except Exception as e:  # HTTPError 503 (degraded) still means it's Ledger
        body = getattr(e, "read", lambda: b"")()
        try:
            return "scheduler" in json.loads(body)
        except ValueError:
            return False


def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def open_when_ready(port: int) -> None:
    for _ in range(100):
        if ledger_running(port):
            webbrowser.open(f"http://localhost:{port}/")
            return
        time.sleep(0.1)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--data-dir", type=Path, default=None)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    if ledger_running(args.port):
        print(f"Ledger is already running: http://localhost:{args.port}/")
        if not args.no_browser:
            webbrowser.open(f"http://localhost:{args.port}/")
        return 0
    port = args.port
    while not port_free(port):  # something else owns it: take the next free port
        port += 1
        if port > args.port + 50:
            print("error: no free port found", file=sys.stderr)
            return 1

    data_dir = (args.data_dir or Path(os.environ.get("FM_DATA_DIR") or default_data_dir())).expanduser().resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    os.environ["FM_DATA_DIR"] = str(data_dir)           # must be set before the server package is imported
    os.environ.setdefault("FM_LOG_LEVEL", "WARNING")
    os.environ.setdefault("FM_ALLOW_REGISTRATION", "1")
    sys.path.insert(0, str(ROOT))

    try:
        import uvicorn
        from server.main import app
    except ModuleNotFoundError as e:
        print(f"error: missing package '{e.name}'. Install the requirements first:\n"
              f"    {sys.executable} -m pip install -r requirements.txt", file=sys.stderr)
        return 1

    print(f"Ledger  ->  http://localhost:{port}/\nData    ->  {data_dir}\nStop    ->  Ctrl+C")
    if not args.no_browser:
        threading.Thread(target=open_when_ready, args=(port,), daemon=True).start()
    # 127.0.0.1 only: other devices on your network cannot reach it.
    uvicorn.run(app, host="127.0.0.1", port=port, workers=1, log_level="warning", access_log=False)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nStopped.")
