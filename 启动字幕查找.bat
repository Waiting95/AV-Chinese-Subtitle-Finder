@echo off
cd /d "%~dp0"
if not exist "subtitle_finder.py" (
  echo subtitle_finder.py is missing. Put it beside this launcher.
  pause
  exit /b 1
)
python subtitle_finder.py
if errorlevel 1 (
  echo Startup failed. Check that Python 3 is installed.
  pause
)
