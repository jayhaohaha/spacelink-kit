@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0\.."

echo ============================================================
echo   Spacelink Kit - Windows Installer ^& Launcher
echo ============================================================

where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python 3.10+ not found. Please install Python from https://www.python.org/downloads/
    echo         and check "Add python.exe to PATH".
    pause
    exit /b 1
)

python spacelink.py setup-host
if errorlevel 1 (
    pause
    exit /b 1
)

echo [OK] Starting Spacelink Voice Daemon...
echo      First run downloads faster-whisper-small (~486 MB) automatically.
echo      Keep this window open; press Ctrl+C to stop.
echo.
"host\.venv\Scripts\python.exe" "host\voice_daemon.py" %*
pause
