@echo off
setlocal
cd /d "%~dp0"
set "VENV=%~dp0.streamer\venv"
if not exist "%VENV%\Scripts\python.exe" (
  echo Creating Python 3.13 environment...
  py -3.13 -m venv "%VENV%"
  if errorlevel 1 goto :failed
)
"%VENV%\Scripts\python.exe" -c "import flask, waitress, imageio_ffmpeg, PIL, pillow_heif, pillow_jxl, rawpy" >nul 2>&1
if errorlevel 1 (
  echo Installing server dependencies...
  "%VENV%\Scripts\python.exe" -m pip install -r "%~dp0requirements.txt"
  if errorlevel 1 goto :failed
)
"%VENV%\Scripts\python.exe" "%~dp0server.py" --status >nul 2>&1
if not errorlevel 1 goto :already
"%VENV%\Scripts\python.exe" "%~dp0server.py"
if errorlevel 1 goto :failed
exit /b 0
:already
echo The movie server is already running at http://127.0.0.1:6789
pause
exit /b 0
:failed
echo.
echo Server startup failed. Check that Python 3.13 and the dependencies are installed.
pause
exit /b 1
