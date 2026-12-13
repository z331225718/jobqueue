@echo off
setlocal
where uv >nul 2>&1
if %ERRORLEVEL%==0 (
    uv run --project "%~dp0.." python "%~dp0bsub.py" submit %*
    exit /b %ERRORLEVEL%
)
python "%~dp0bsub.py" submit %*
