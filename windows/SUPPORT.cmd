@echo off
rem Write a support file (check, status, results, logs)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ps\SUPPORT.ps1" 
echo.
pause
