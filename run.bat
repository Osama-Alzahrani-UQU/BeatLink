@echo off
setlocal EnableExtensions
cd /d "%~dp0"

set "PYC=.venv\Scripts\python.exe"
set "PYW=.venv\Scripts\pythonw.exe"

if not exist "%PYC%" (
    echo [BeatLink] Creating the virtual environment...
    where py >nul 2>nul
    if errorlevel 1 (
        echo [BeatLink] Python launcher not found.
        echo [BeatLink] Install Python 3.12 from python.org and tick "Add python.exe to PATH".
        pause
        exit /b 1
    )
    py -3.12 -m venv .venv 2>nul || py -3 -m venv .venv
    if not exist "%PYC%" (
        echo [BeatLink] Failed to create the virtual environment.
        pause
        exit /b 1
    )
    "%PYC%" -m pip install --upgrade pip >nul 2>&1
    "%PYC%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [BeatLink] Dependency installation failed.
        pause
        exit /b 1
    )
)

"%PYC%" -c "import webview, soundcard, numpy, proctap, scipy" >nul 2>&1
if errorlevel 1 (
    echo [BeatLink] Installing missing dependencies...
    "%PYC%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [BeatLink] Dependency installation failed.
        pause
        exit /b 1
    )
)

if not exist "ui\index.html" (
    echo [BeatLink] ui\index.html is missing.
    pause
    exit /b 1
)

start "" "%PYW%" "app.py"
exit /b 0
