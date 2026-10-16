@echo off
REM Start Local Task Automation Studio (one-click launcher).
REM Uses the project virtualenv; reuses a healthy server if already running.
setlocal
cd /d "%~dp0"
".venv\Scripts\python.exe" scripts\start_app.py
if errorlevel 1 (
    echo.
    echo Startup failed - see the message above.
    pause
)
