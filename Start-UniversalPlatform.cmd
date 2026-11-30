@echo off
setlocal
cd /d "%~dp0"

where py >nul 2>nul
if errorlevel 1 goto missing_python

py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul
if errorlevel 1 goto old_python

if not exist ".venv\Scripts\python.exe" (
  echo Creating the local Python environment...
  py -3 -m venv .venv
  if errorlevel 1 goto failed
)

echo Installing or refreshing Universal Platform...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -e .
if errorlevel 1 goto failed

echo Starting Universal Platform. Keep this window open while using the app.
".venv\Scripts\python.exe" -m universal_platform.engineering.cad_generator_server --open-browser
if errorlevel 1 goto failed
exit /b 0

:missing_python
echo Python 3.11 or newer was not found. Install Python and enable the Windows Python Launcher (py).
goto failed

:old_python
echo Python 3.11 or newer is required.
goto failed

:failed
echo.
echo Universal Platform did not start. Review the error above.
pause
exit /b 1
