@echo off
rem Before going to a robot: is this package complete? (kit files, the 10 GB base, site tables, tools)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ps\CHECK_PACKAGE.ps1" %*
echo.
pause
