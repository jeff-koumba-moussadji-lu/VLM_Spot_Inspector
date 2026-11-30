@echo off
rem Step 4: install or upgrade the reader
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ps\INSTALL.ps1" 
echo.
pause
