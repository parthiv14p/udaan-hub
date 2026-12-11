@echo off
cd /d "%~dp0"
if not exist .venv (
  echo Please run run_windows.bat first to set up .venv.
  pause
  exit /b 1
)
call .venv\Scripts\activate
echo Starting UDAAN HUB in Headless Server Mode (Desktop + iOS LAN)...
python app.py --server
if errorlevel 1 pause
