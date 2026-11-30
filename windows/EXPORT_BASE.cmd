@echo off
rem Once, by the person preparing the rollout: copy the base from a robot that has it
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ps\EXPORT_BASE.ps1" %*
echo.
pause
