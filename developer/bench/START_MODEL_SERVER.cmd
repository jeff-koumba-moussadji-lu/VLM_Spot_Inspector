@echo off
rem Start llama-server with the robot's model files and the robot's own options (app\mission_inspection\vlm.py).
rem   START_MODEL_SERVER.cmd 2b            (or 4b)
rem   START_MODEL_SERVER.cmd 4b D:\tools\llama\llama-server.exe     if llama-server is not in bench\llama
rem Leave this window open while the bench runs; close it (or Ctrl+C) to stop the model.
setlocal
cd /d "%~dp0"
set "SIZE=%~1"
if not defined SIZE set "SIZE=2b"
set "SERVER=%~2"
if not defined SERVER set "SERVER=%~dp0llama\llama-server.exe"
if /i "%SIZE%"=="2b" ( set "W=Qwen3VL-2B-Instruct-Q4_K_M.gguf" & set "P=mmproj-Qwen3VL-2B-Instruct-Q8_0.gguf" )
if /i "%SIZE%"=="4b" ( set "W=Qwen3VL-4B-Instruct-Q4_K_M.gguf" & set "P=mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf" )
if not defined W ( echo STOPPED: say 2b or 4b. & exit /b 2 )
if not exist "%SERVER%" ( echo STOPPED: %SERVER% not found. Unzip llama.cpp into bench\llama, or give its path. & exit /b 3 )
if not exist "models\%SIZE%\%W%" ( echo STOPPED: models\%SIZE%\%W% not found. Run ..\windows\GET_MODELS.cmd first. & exit /b 4 )
"%SERVER%" --model "models\%SIZE%\%W%" --mmproj "models\%SIZE%\%P%" --host 127.0.0.1 --port 8080 ^
  --parallel 1 --kv-unified --no-cont-batching --ctx-size 2048 --n-gpu-layers 99 --batch-size 128 --ubatch-size 64 ^
  --image-max-tokens 1024 --flash-attn auto --jinja
exit /b %errorlevel%
