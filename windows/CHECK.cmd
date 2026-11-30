@echo off
rem Step 2: what is present and missing on the Core I/O (changes nothing)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ps\CHECK.ps1" 
echo.
pause
