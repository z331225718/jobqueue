@echo off
setlocal
where uv >nul 2>&1
if errorlevel 1 goto use_python
uv run --project "%~dp0.." python "%~dp0bsub.py" submit %*
exit /b %ERRORLEVEL%
:use_python
python "%~dp0bsub.py" submit %*
