@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title Miraj Media Toolkit (Local)

echo ===============================================
echo   Miraj Media Toolkit (runs on your Windows)
echo ===============================================
echo.

rem --- 0) Stop any old copy still running on port 8765 -------------------
rem (After an update, the old server would keep serving the old UI.)
for /f "tokens=5" %%p in ('netstat -ano ^| findstr ":8765" ^| findstr "LISTENING"') do (
  echo [..] Stopping old app copy on port 8765...
  taskkill /PID %%p /F >nul 2>nul
)

rem --- 1) uv (manages its own Python 3.12 - system Python irrelevant) ----
set "UV="
if exist "uv.exe" set "UV=uv.exe"
if defined UV goto :uv_ready
where uv >nul 2>nul
if not errorlevel 1 set "UV=uv"
if defined UV goto :uv_ready
echo [..] Downloading uv (~15 MB, once only)...
echo      It will fetch Python 3.12 itself - no manual Python install.
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ProgressPreference='SilentlyContinue';" ^
  "try { Invoke-WebRequest -Uri 'https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip' -OutFile 'uv.zip';" ^
  "Expand-Archive -Force 'uv.zip' 'uv_tmp';" ^
  "Copy-Item (Get-ChildItem -Recurse 'uv_tmp' -Filter uv.exe | Select-Object -First 1).FullName 'uv.exe';" ^
  "Remove-Item -Recurse -Force 'uv_tmp','uv.zip' } catch { }"
if exist "uv.exe" set "UV=uv.exe"
if not defined UV (
  echo [X] uv download failed - check internet and retry.
  pause
  exit /b 1
)
echo [OK] uv ready

:uv_ready
rem --- 2) Virtual environment (Python 3.12) + packages -------------------
if not exist "venv\Scripts\python.exe" goto :setup
set "PYVER=0"
for /f %%v in ('"venv\Scripts\python.exe" -c "import sys; print(sys.version_info[0]*100+sys.version_info[1])" 2^>nul') do set "PYVER=%%v"
if %PYVER% GEQ 310 goto :update_ytdlp
echo [..] Old Python setup found - recreating with Python 3.12...
rmdir /s /q venv

:setup
echo [..] First-time setup: downloading Python 3.12 + packages,
echo      may take a few minutes...
"%UV%" venv --python 3.12 venv
if errorlevel 1 (
  echo [X] Python 3.12 setup failed - check internet and retry.
  pause
  exit /b 1
)
"%UV%" pip install --python venv\Scripts\python.exe -r requirements.txt
if errorlevel 1 (
  echo [X] Package install failed - check internet and retry.
  pause
  exit /b 1
)
goto :ffmpeg

:update_ytdlp
rem Keep yt-dlp fresh - YouTube/Facebook change often. Non-fatal offline.
echo [..] yt-dlp update check...
"%UV%" pip install --python venv\Scripts\python.exe -q --upgrade "yt-dlp[default]" >nul 2>nul
"%UV%" pip install --python venv\Scripts\python.exe -q -r requirements.txt >nul 2>nul

:ffmpeg
for /f "delims=" %%v in ('"venv\Scripts\python.exe" --version 2^>^&1') do echo [OK] %%v
rem --- 3) ffmpeg + ffprobe (merge, MP3, clip processing) -----------------
where ffmpeg >nul 2>nul
if not errorlevel 1 (
  echo [OK] ffmpeg: found on system
  goto :deno
)
if exist "ffmpeg.exe" if exist "ffprobe.exe" (
  "ffmpeg.exe" -version >nul 2>nul
  if errorlevel 1 goto :download_ffmpeg
  echo [OK] ffmpeg + ffprobe: found in this folder
  goto :deno
)
where winget >nul 2>nul
if errorlevel 1 goto :download_ffmpeg
echo [..] Installing ffmpeg with winget...
winget install --id Gyan.FFmpeg -e --accept-source-agreements --accept-package-agreements
where ffmpeg >nul 2>nul
if not errorlevel 1 goto :deno
if exist "%LOCALAPPDATA%\Microsoft\WinGet\Links\ffmpeg.exe" (
  copy /y "%LOCALAPPDATA%\Microsoft\WinGet\Links\ffmpeg.exe" "ffmpeg.exe" >nul
  if exist "%LOCALAPPDATA%\Microsoft\WinGet\Links\ffprobe.exe" copy /y "%LOCALAPPDATA%\Microsoft\WinGet\Links\ffprobe.exe" "ffprobe.exe" >nul
  echo [OK] ffmpeg ready
  goto :deno
)

:download_ffmpeg
echo [..] Downloading ffmpeg + ffprobe (~80 MB, once only)...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ProgressPreference='SilentlyContinue';" ^
  "Invoke-WebRequest -Uri 'https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip' -OutFile 'ffmpeg.zip';" ^
  "Expand-Archive -Force 'ffmpeg.zip' 'ffmpeg_tmp';" ^
  "Copy-Item (Get-ChildItem -Recurse 'ffmpeg_tmp' -Filter ffmpeg.exe | Select-Object -First 1).FullName 'ffmpeg.exe';" ^
  "Copy-Item (Get-ChildItem -Recurse 'ffmpeg_tmp' -Filter ffprobe.exe | Select-Object -First 1).FullName 'ffprobe.exe';" ^
  "Remove-Item -Recurse -Force 'ffmpeg_tmp','ffmpeg.zip'"
if exist "ffmpeg.exe" (
  echo [OK] ffmpeg ready
) else (
  echo [!] ffmpeg download failed - the app still starts; some
  echo     features (Best-quality merge / MP3 / clips) may not
  echo     work. Run this again later to retry.
)

:deno
rem --- 4) Deno (JS runtime yt-dlp needs for full YouTube extraction) -----
where deno >nul 2>nul
if not errorlevel 1 (
  echo [OK] Deno: found on system
  goto :run
)
if exist "deno.exe" (
  "deno.exe" --version >nul 2>nul
  if not errorlevel 1 (
    echo [OK] Deno: found in this folder
    goto :run
  )
  echo [!] deno.exe in this folder is corrupt - re-downloading...
)
echo [..] Downloading Deno (~40 MB, once only - needed for YouTube)...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ProgressPreference='SilentlyContinue';" ^
  "try { Invoke-WebRequest -Uri 'https://github.com/denoland/deno/releases/latest/download/deno-x86_64-pc-windows-msvc.zip' -OutFile 'deno.zip';" ^
  "Expand-Archive -Force 'deno.zip' '.';" ^
  "Remove-Item -Force 'deno.zip' } catch { }"
if exist "deno.exe" (
  echo [OK] Deno ready
) else (
  echo [!] Deno download failed - starting anyway, but some YouTube
  echo     formats may be missing. Run this again later to retry.
)

:run
rem --- 5) Start server + open browser ------------------------------------
echo.
echo [..] Starting... Browser will open: http://127.0.0.1:8765
echo      Keep this window open. Press Ctrl+C to stop.
echo.
start "" cmd /c "timeout /t 2 >nul & start http://127.0.0.1:8765"
"venv\Scripts\python.exe" app.py
pause
