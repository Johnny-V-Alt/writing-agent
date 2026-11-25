@echo off
setlocal
title Novel Agent - 127.0.0.1:8899
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
  echo Python was not found. Install Python 3.11 or newer and try again.
  pause
  exit /b 1
)
python -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"
if errorlevel 1 (
  echo Python 3.11 or newer is required.
  pause
  exit /b 1
)
echo Novel Agent: http://127.0.0.1:8899/
echo Data directory: %~dp0data
python -X utf8 -B "%~dp0tools\v31_open_existing.py"
if not errorlevel 1 exit /b 0
echo Keep this window open. Press Ctrl+C here to stop.
echo If the service is already running, open the address above instead.
python -X utf8 -B "%~dp0run.py" --host 127.0.0.1 --port 8899 --data "%~dp0data" --open
set "novel_exit=%errorlevel%"
echo.
echo Server stopped. Exit code: %novel_exit%
pause
exit /b %novel_exit%
