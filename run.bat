@echo off
rem Windows launcher.  Usage: run.bat [port]
cd /d "%~dp0"
if not exist .venv ( py -3 -m venv .venv )
call .venv\Scripts\activate.bat
pip install -q -r requirements.txt
set PORT=%1
if "%PORT%"=="" set PORT=8000
uvicorn server.main:app --host 0.0.0.0 --port %PORT% --workers 1
