@echo off
cd /d "%~dp0"
echo Starting Tutorial Shorts Repurposer...
start "" http://127.0.0.1:8000
".venv\Scripts\python.exe" -m uvicorn app:app --host 127.0.0.1 --port 8000
pause
