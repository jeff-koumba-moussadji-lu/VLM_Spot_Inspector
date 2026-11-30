@echo off
rem START on the Core I/O
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ps\COREIO_CMD.ps1" start %*
echo.
pause
