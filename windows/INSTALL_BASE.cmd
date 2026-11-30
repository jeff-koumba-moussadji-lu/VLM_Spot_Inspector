@echo off
rem Step 3, once per robot: Docker image + model files. Usage: INSTALL_BASE.cmd <base folder>
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ps\INSTALL_BASE.ps1" %*
echo.
pause
