@echo off
setlocal
cd /d "%~dp0"

echo =============================================
echo SolarScanner - Windows setup
echo =============================================
echo.

where py >nul 2>nul
if not errorlevel 1 goto :start_app

where python >nul 2>nul
if not errorlevel 1 goto :start_app

where winget >nul 2>nul
if errorlevel 1 goto :manual_python

echo Python is not installed. Windows will now install the official
echo Python 3.12 package for the current user.
echo.
winget install --exact --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
if errorlevel 1 goto :manual_python

if exist "%LocalAppData%\Programs\Python\Python312\python.exe" (
    "%LocalAppData%\Programs\Python\Python312\python.exe" -m venv .venv
    if errorlevel 1 goto :error
)

:start_app
call run.bat
exit /b %errorlevel%

:manual_python
echo.
echo Automatic Python installation was not available.
echo Install Python 3.12 only from https://www.python.org/downloads/windows/
echo Enable "Add Python to PATH", then run INSTALL_WINDOWS.bat again.
pause
exit /b 1

:error
echo.
echo SolarScanner setup failed. Send a photo of this complete window.
pause
exit /b 1
