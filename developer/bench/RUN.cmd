@echo off
rem Run the bench on Windows. Same options as hybrid_bench.py, for example:
rem   RUN.cmd --images D:\reviewed_photos --split dev --out runs\dev_2b.jsonl --model-name "Qwen3-VL 2B" --limit 20
setlocal
if not exist "%~dp0.venv\Scripts\python.exe" ( echo STOPPED: run SETUP_BENCH.cmd first. & exit /b 2 )
"%~dp0.venv\Scripts\python.exe" "%~dp0win_bench.py" %*
exit /b %errorlevel%
