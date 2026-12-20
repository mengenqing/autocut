@echo off
setlocal
title AutoCut Workbench
cd /d "%~dp0"

where ffmpeg >nul 2>nul || (
    echo [AutoCut] Warning: ffmpeg not found in PATH.
    echo [AutoCut] Rendering will fail until ffmpeg is installed.
    echo [AutoCut] Install it with:  winget install Gyan.FFmpeg
    echo [AutoCut] Then close this window and run start.bat again.
    echo.
)

if exist ".venv\Scripts\python.exe" goto run

echo [AutoCut] First run: creating Python environment, please wait a few minutes...
where uv >nul 2>nul
if %errorlevel%==0 (
    uv venv .venv --python 3.12
    uv pip install --python .venv\Scripts\python.exe -r requirements.txt
)
if exist ".venv\Scripts\python.exe" goto run

py -3.12 -m venv .venv
if exist ".venv\Scripts\python.exe" (
    .venv\Scripts\python.exe -m pip install -r requirements.txt
)

if not exist ".venv\Scripts\python.exe" (
    echo [AutoCut] Failed to create the Python environment.
    echo [AutoCut] Please install Python 3.12 from python.org or install uv, then run again.
    pause
    exit /b 1
)

:run
echo [AutoCut] Stopping any previous AutoCut instance...
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*app.main*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" >nul 2>nul
timeout /t 1 /nobreak >nul

echo [AutoCut] Starting... The browser will open http://127.0.0.1:7860
echo [AutoCut] Keep this window open while using AutoCut. Close it to stop.
.venv\Scripts\python.exe -m app.main
pause
