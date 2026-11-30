@echo off
rem RESULTS on the Core I/O
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ps\COREIO_CMD.ps1" results %*
echo.
pause
