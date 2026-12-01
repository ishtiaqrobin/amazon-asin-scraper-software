@echo off
REM Start the Amazon ASIN Scraper Software (standalone) on http://127.0.0.1:7504
REM First run creates the virtual environment, installs dependencies and
REM downloads Playwright Chromium. Later runs reuse them.
setlocal
cd /d %~dp0

REM --- Find Python ---------------------------------------------------------
set "PY=python"
where python >nul 2>nul
if %errorlevel% neq 0 (
  where py >nul 2>nul
  if %errorlevel% equ 0 (
    set "PY=py -3"
  ) else (
    echo ERROR: Python 3.10 or newer was not found.
    echo Install Python from https://www.python.org/downloads/
    echo and tick "Add python.exe to PATH" during setup, then run this file again.
    pause
    exit /b 1
  )
)

REM --- Virtual environment -------------------------------------------------
if not exist venv\Scripts\python.exe (
  echo Creating virtual environment...
  %PY% -m venv venv
  venv\Scripts\python.exe -m pip install --upgrade pip
)

echo Installing dependencies...
venv\Scripts\python.exe -m pip install -r requirements.txt
if %errorlevel% neq 0 (
  echo ERROR: could not install dependencies. Check your internet connection and try again.
  pause
  exit /b 1
)

echo Ensuring Playwright Chromium is installed...
venv\Scripts\python.exe -m playwright install chromium
if %errorlevel% neq 0 (
  echo ERROR: could not install Playwright Chromium. Check your internet connection and try again.
  pause
  exit /b 1
)

echo Starting Amazon ASIN Scraper Software at http://127.0.0.1:7504
echo Keep this window open while you use the app. Press Ctrl+C to stop it.
venv\Scripts\python.exe app.py
pause
