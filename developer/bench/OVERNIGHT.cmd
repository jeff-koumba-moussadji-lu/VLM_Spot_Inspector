@echo off
rem Runs the four bench runs one after another, unattended: 2B dev, 2B test, then 4B dev, 4B test.
rem It starts and stops the model server itself. Close any START_MODEL_SERVER window first (it is closed for you anyway).
rem Safe to run again after a disconnect or reboot: photos already done are skipped.
rem   OVERNIGHT.cmd                      uses %USERPROFILE%\gauge\Orbit_Labeled_Dataset\originals
rem   OVERNIGHT.cmd D:\other\photos      another photo folder
setlocal
cd /d "%~dp0"
set "IMAGES=%~1"
if not defined IMAGES set "IMAGES=%USERPROFILE%\gauge\Orbit_Labeled_Dataset\originals"
if not exist "%IMAGES%" ( echo STOPPED: photo folder %IMAGES% not found. & exit /b 2 )
if not exist .venv\Scripts\python.exe ( echo STOPPED: run SETUP_BENCH.cmd first. & exit /b 2 )
if not exist runs mkdir runs
echo Started %date% %time%. Leave this window open.
call :one 2b
call :one 4b
taskkill /im llama-server.exe /f >nul 2>nul
echo.
echo ALL DONE %date% %time%. Send the whole bench\runs folder.
exit /b 0

:one
set "SIZE=%~1"
if /i "%SIZE%"=="2b" ( set "NAME=Qwen3-VL 2B" ) else ( set "NAME=Qwen3-VL 4B" )
taskkill /im llama-server.exe /f >nul 2>nul
echo %time%  starting the %SIZE% model ...
start "llama %SIZE%" /min cmd /c "call START_MODEL_SERVER.cmd %SIZE% > runs\server_%SIZE%.log 2>&1"
set /a WAIT=0
:wait
ping -n 3 127.0.0.1 >nul
curl -s -f --max-time 5 -o nul http://127.0.0.1:8080/health && goto ready
set /a WAIT+=1
if %WAIT% lss 90 goto wait
echo STOPPED: the %SIZE% model did not start within 5 minutes. See runs\server_%SIZE%.log
exit /b 3
:ready
call :run dev
call :run test
exit /b 0

:run
echo %time%  %SIZE% %1 running (progress: runs\%1_%SIZE%.log) ...
call RUN.cmd --images "%IMAGES%" --split %1 --out runs\%1_%SIZE%.jsonl --model-name "%NAME%" > runs\%1_%SIZE%.log 2>&1
echo %time%  %SIZE% %1 finished (exit code %errorlevel%)
exit /b 0
