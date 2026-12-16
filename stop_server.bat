@echo off
setlocal
cd /d "%~dp0"
if not exist ".streamer\venv\Scripts\python.exe" goto :missing
".streamer\venv\Scripts\python.exe" "server.py" --stop
if errorlevel 1 pause
exit /b
:missing
echo The movie server environment was not found.
pause
