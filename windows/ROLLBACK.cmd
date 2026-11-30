@echo off
rem Go back to the previously installed version
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ps\ROLLBACK.ps1" 
echo.
pause
