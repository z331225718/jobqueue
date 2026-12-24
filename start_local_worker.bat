@echo off
setlocal
cd /d "%~dp0"
echo ==========================================================
echo   JobQueue Local Compute Worker (Zero-Residue Mode)
echo ==========================================================
python worker\worker.py %*
set "JQ_EXIT_CODE=%ERRORLEVEL%"
pause
exit /b %JQ_EXIT_CODE%
