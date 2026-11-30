@echo off
rem SAVE_ROBOT_ACCOUNT on the Core I/O
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ps\COREIO_CMD.ps1" save-account %*
echo.
pause
