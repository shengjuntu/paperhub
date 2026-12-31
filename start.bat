@echo off
setlocal
set "PYTHONUTF8=1"
if exist "%~dp0.venv\Scripts\python.exe" (
  "%~dp0.venv\Scripts\python.exe" "%~dp0scripts\launch.py" %*
  goto :finish
)
if defined PAPERHUB_PYTHON (
  "%PAPERHUB_PYTHON%" "%~dp0scripts\launch.py" %*
  goto :finish
)
py -3.12 -V >nul 2>&1
if not errorlevel 1 (
  py -3.12 "%~dp0scripts\launch.py" %*
  goto :finish
)
py -3.11 -V >nul 2>&1
if not errorlevel 1 (
  py -3.11 "%~dp0scripts\launch.py" %*
  goto :finish
)
python "%~dp0scripts\launch.py" %*
:finish
set "rc=%errorlevel%"
if not "%rc%"=="0" if not defined CI pause
exit /b %rc%
