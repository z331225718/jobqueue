@echo off
setlocal
cd /d "%~dp0"
echo ==========================================================
echo   JobQueue Master Control Plane
echo ==========================================================
uv run python -m server.launch
set "JQ_EXIT_CODE=%ERRORLEVEL%"
pause
exit /b %JQ_EXIT_CODE%
