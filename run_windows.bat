@echo off
cd /d "%~dp0"
if not exist .venv (
  echo Creating Python virtual environment...
  py -3.13 -m venv .venv || py -m venv .venv || python -m venv .venv
  call .venv\Scripts\activate
  echo Installing required packages...
  python -m pip install --upgrade pip
  pip install -r requirements.txt
) else (
  call .venv\Scripts\activate
  python -c "import flask, webview, qrcode, PIL, requests" >nul 2>&1
  if errorlevel 1 (
    echo Installing missing packages...
    pip install -r requirements.txt
  )
)

echo.
echo Starting UDAAN HUB Desktop App & Real-Time iOS Server...
python app.py
if errorlevel 1 (
  echo.
  echo UDAAN HUB exited with an error.
  pause
)
