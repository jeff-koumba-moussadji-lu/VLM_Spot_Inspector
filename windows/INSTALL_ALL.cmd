@echo off
rem INSTALL_ALL: one command, the Core I/O password is typed once
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ps\INSTALL_ALL.ps1" %*
echo.
pause
