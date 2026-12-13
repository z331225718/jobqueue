@echo off
setlocal
cd /d "%~dp0"
echo ==========================================================
echo   JobQueue Master Control Plane (0.0.0.0:8000)
echo ==========================================================
uv run uvicorn server.main:app --host 0.0.0.0 --port 8000
pause
