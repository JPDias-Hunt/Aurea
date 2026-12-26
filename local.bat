@echo off
rem Run Ledger on this computer only (Windows). Sets itself up on first run.
cd /d "%~dp0"
if not exist .venv ( py -3 -m venv .venv )
call .venv\Scripts\activate.bat
pip install -q -r requirements.txt
python local.py %*
