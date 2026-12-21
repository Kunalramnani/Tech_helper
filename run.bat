@echo off
cd /d "%~dp0"
if not exist .venv python -m venv .venv
call .venv\Scripts\activate
pip install -q -r requirements.txt
if not exist providers.json copy providers.example.json providers.json
uvicorn app.main:app --host 127.0.0.1 --port 8000
pause
