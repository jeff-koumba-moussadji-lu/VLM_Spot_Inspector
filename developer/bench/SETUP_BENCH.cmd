@echo off
rem One-time setup of the bench on Windows, without admin rights: a private Python environment in bench\.venv
setlocal
cd /d "%~dp0"
set "PY="
for %%V in (3.12 3.11 3.10) do if not defined PY ( py -%%V -c "import sys" >nul 2>nul && set "PY=py -%%V" )
if not defined PY ( python -c "import sys; sys.exit(0 if (3,10) <= sys.version_info[:2] <= (3,12) else 1)" >nul 2>nul && set "PY=python" )
if not defined PY (
  echo STOPPED: Python 3.10, 3.11 or 3.12 was not found.
  echo Install Python 3.12 from python.org with "Install for all users" UNTICKED ^(needs no admin^), then run this again.
  exit /b 2
)
echo Using: %PY%
if not exist .venv\Scripts\python.exe ( %PY% -m venv .venv || ( echo STOPPED: could not create bench\.venv & exit /b 3 ) )
set "PIPSRC="
if exist "%~dp0wheels\numpy-*.whl" ( set "PIPSRC=--no-index --find-links "%~dp0wheels"" & echo Installing from the offline pack in bench\wheels )
.venv\Scripts\python -m pip install --disable-pip-version-check %PIPSRC% -r requirements.txt colorama pyreadline3 || (
  echo STOPPED: pip could not download the packages. If this PC has no internet access to pypi.org, tell Claude: a wheel pack can be sent.
  exit /b 4
)
.venv\Scripts\python -X utf8 -c "import cv2, numpy, rapidocr_onnxruntime, onnxruntime; print('BENCH READY  opencv', cv2.__version__, ' numpy', numpy.__version__)"
exit /b %errorlevel%
