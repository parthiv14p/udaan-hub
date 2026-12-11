@echo off
cd /d "%~dp0"
if not exist .venv (
  echo Please run run_windows.bat once first to create .venv.
  pause
  exit /b 1
)
call .venv\Scripts\activate

set "CLOUD_URL="
if exist cloud_url.txt (
  set /p CLOUD_URL=<cloud_url.txt
)

if "%CLOUD_URL%"=="" (
  set /p CLOUD_URL=Enter your 24/7 Cloud UDAAN HUB URL ^(e.g. https://udaan-hub.onrender.com^): 
  if not "%CLOUD_URL%"=="" (
    echo %CLOUD_URL%>cloud_url.txt
  )
)

if "%CLOUD_URL%"=="" (
  echo No URL entered. Exiting.
  pause
  exit /b 1
)

echo Launching UDAAN HUB Desktop App connected to %CLOUD_URL% ...
python app.py --remote "%CLOUD_URL%"
if errorlevel 1 pause
