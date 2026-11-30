@echo off
rem UNINSTALL on the Core I/O
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ps\COREIO_CMD.ps1" uninstall %*
echo.
pause
