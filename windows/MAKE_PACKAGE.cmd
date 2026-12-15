@echo off
rem Builds the full technicians' package: puts the base (Docker image + model files) inside, checks everything,
rem and with -Zip makes VLM_Spot_Inspector_<version>_FULL.zip next to this folder.
rem   MAKE_PACKAGE.cmd D:\VLM_Spot_Inspector_BASE -Zip
rem Double-clicked without a folder: it asks for one.
setlocal
set "BASE=%~1"
if "%BASE%"=="" set /p "BASE=Base folder (VLM_Spot_Inspector_BASE, about 10 GB): "
if "%BASE%"=="" goto :eof
set "OPT=%~2"
if "%~1"=="" set /p "OPT=Also make one zip file? Type -Zip or press Enter: "
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ps\MAKE_PACKAGE.ps1" "%BASE%" %OPT%
echo.
pause
