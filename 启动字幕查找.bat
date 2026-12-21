@echo off
setlocal
cd /d "%~dp0"

rem Prefer the self-contained v2.0.1 release executable when it exists.
if exist "dist\SubtitleFinder.exe" (
  start "" "dist\SubtitleFinder.exe"
  exit /b 0
)

rem Source checkout fallback: Python 3.12 + PySide6-Essentials (see requirements.txt).
where py >nul 2>nul
if not errorlevel 1 (
  py -3 subtitle_finder.py
  goto :done
)
where python >nul 2>nul
if not errorlevel 1 (
  python subtitle_finder.py
  goto :done
)
echo SubtitleFinder.exe was not found and Python 3 is not installed.
echo Run dist\SubtitleFinder.exe or install Python 3.12 with requirements.txt.
pause
exit /b 1

:done
if errorlevel 1 (
  echo Startup failed. See the message above, or run dist\SubtitleFinder.exe.
  pause
)
