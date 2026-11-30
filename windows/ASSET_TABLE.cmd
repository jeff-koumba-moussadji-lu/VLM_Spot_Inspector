@echo off
rem Optional: put a site's assets.csv on the Core I/O. Usage: ASSET_TABLE.cmd <csv>
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ps\ASSET_TABLE.ps1" %*
echo.
pause
