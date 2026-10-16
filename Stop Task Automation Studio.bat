@echo off
REM Stop the Local Task Automation Studio server started by the launcher.
REM Stops only the recorded server PID; never touches other processes.
setlocal
cd /d "%~dp0"
".venv\Scripts\python.exe" scripts\stop_app.py
if errorlevel 1 (
    echo.
    pause
)
