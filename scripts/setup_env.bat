@echo off
call "%~dp0..\start.bat" --setup-only %*
exit /b %errorlevel%
