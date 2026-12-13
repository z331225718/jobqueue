@echo off
setlocal
cd /d "%~dp0"
echo ==========================================================
echo   JobQueue Local Compute Worker (Zero-Residue Mode)
echo ==========================================================
python worker\worker.py --server http://127.0.0.1:8000 %*
pause
