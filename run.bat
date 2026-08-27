@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Preparing SolarScanner for the first use...
    where py >nul 2>nul
    if not errorlevel 1 (
        py -3 -m venv .venv
    ) else (
        where python >nul 2>nul
        if not errorlevel 1 (
            python -m venv .venv
        ) else (
            echo.
            echo Python was not found on this computer.
            echo Install Python 3.12 from python.org, enable "Add Python to PATH",
            echo and then double-click run.bat again.
            goto :error
        )
    )
    if errorlevel 1 goto :error

    echo Installing SolarScanner dependencies. This can take a few minutes...
    ".venv\Scripts\python.exe" -m pip install --upgrade pip
    if errorlevel 1 goto :error
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 goto :error
)

".venv\Scripts\python.exe" Main.py
if errorlevel 1 goto :error
exit /b 0

:error
echo.
echo SolarScanner could not start. Keep this window open and send a photo
echo of the complete error message.
pause
exit /b 1
