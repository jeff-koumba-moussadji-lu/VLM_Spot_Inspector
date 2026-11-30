@echo off
rem Step 1, once per robot: how this computer reaches the Core I/O
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ps\CONFIGURE.ps1" 
echo.
pause
