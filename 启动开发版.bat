@echo off
setlocal
cd /d "%~dp0"

rem Always run the editable source with this checkout's own virtual environment.
rem Settings, cache and the official launcher / released executable are untouched.
set "SUBTITLEFINDER_DEV_MODE=1"
set "SF_DEV_PYTHON=%~dp0.venv\Scripts\python.exe"
set "SF_DEV_ENTRY=%~dp0subtitle_finder.py"
if not exist "scripts\launch_dev.ps1" goto :missing_helper
start "" powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -STA -File "%~dp0scripts\launch_dev.ps1" -RootDirectory "%~dp0." -PythonPath "%SF_DEV_PYTHON%" -EntryScript "%SF_DEV_ENTRY%"
exit /b 0

:missing_helper
powershell.exe -NoProfile -WindowStyle Hidden -Command "Add-Type -AssemblyName System.Windows.Forms; [void][System.Windows.Forms.MessageBox]::Show('Launcher helper scripts\launch_dev.ps1 is missing. Cannot start SubtitleFinder development edition.', 'SubtitleFinder dev - startup failed', [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Error)"
exit /b 1
