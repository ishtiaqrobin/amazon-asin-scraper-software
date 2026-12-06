<<<<<<< HEAD
@echo off
REM Start the Amazon ASIN Scraper Software (standalone) on http://127.0.0.1:7504
REM First run creates the virtual environment, installs dependencies and
REM downloads Playwright Chromium. Later runs reuse them and start fast.
REM Usage: run.bat            (normal start, skips installs when already done)
REM        run.bat --setup    (force a full dependency + Chromium reinstall)
REM        run.bat --autostart (Task Scheduler mode: minimized, no browser
REM                            tab, no pause — used by install-autostart.bat)
setlocal
cd /d %~dp0

REM --- Autostart mode: minimize self once, skip the browser tab --------------
set "AUTOSTART=0"
if /i "%~1"=="--autostart" (
  set "AUTOSTART=1"
  set "ASIN_SCRAPER_NO_BROWSER=1"
  if not "%ASIN_SCRAPER_MINIMIZED%"=="1" (
    set "ASIN_SCRAPER_MINIMIZED=1"
    start /min cmd /c "%~f0" --autostart
    exit /b 0
  )
)

REM --- Optional forced setup -------------------------------------------------
set "FORCE_SETUP=0"
if /i "%~1"=="--setup" set "FORCE_SETUP=1"

REM --- Port (the app reads ASIN_SCRAPER_PORT; default 7504) ------------------
if not defined ASIN_SCRAPER_PORT set "ASIN_SCRAPER_PORT=7504"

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
  set "FORCE_SETUP=1"
)

REM --- Dependencies (skipped when already installed) -----------------------
REM Only run pip install when forced, or when flask/playwright cannot be
REM imported from the venv. Otherwise the "Requirement already satisfied"
REM noise on every start is skipped.
if "%FORCE_SETUP%"=="1" goto do_install
venv\Scripts\python.exe -c "import flask, playwright" >nul 2>nul
if %errorlevel% equ 0 (
  echo Dependencies OK - skipping install.
  goto deps_done
)
:do_install
echo Installing dependencies...
venv\Scripts\python.exe -m pip install -r requirements.txt
if %errorlevel% neq 0 (
  echo ERROR: could not install dependencies. Check your internet connection and try again.
  pause
  exit /b 1
)
:deps_done

REM --- Playwright Chromium (skipped when already downloaded) ----------------
REM The browser lives in %LOCALAPPDATA%\ms-playwright\chromium-*. If such a
REM folder exists, there is nothing to download.
set "CHROMIUM_FOUND=0"
for /d %%D in ("%LOCALAPPDATA%\ms-playwright\chromium-*") do set "CHROMIUM_FOUND=1"
if "%FORCE_SETUP%"=="1" set "CHROMIUM_FOUND=0"
if "%CHROMIUM_FOUND%"=="1" (
  echo Playwright Chromium found - skipping download.
) else (
  echo Ensuring Playwright Chromium is installed...
  venv\Scripts\python.exe -m playwright install chromium
  if %errorlevel% neq 0 (
    echo ERROR: could not install Playwright Chromium. Check your internet connection and try again.
    pause
    exit /b 1
  )
)

REM --- Browser tab -----------------------------------------------------------
REM The app itself opens the tab (Chrome first, then the default browser),
REM the same way Amazon Tube Pro does it -- no separate waiter is needed here.
REM Set ASIN_SCRAPER_NO_BROWSER=1 to stop the app opening the tab.

echo Starting Amazon ASIN Scraper Software at http://127.0.0.1:%ASIN_SCRAPER_PORT%
echo Keep this window open while you use the app. Press Ctrl+C to stop it.
venv\Scripts\python.exe app.py
if "%AUTOSTART%"=="1" exit /b 0
pause
=======
@echo off
REM Start the Amazon ASIN Scraper Software (standalone) on http://127.0.0.1:7504
REM First run creates the virtual environment, installs dependencies and
REM downloads Playwright Chromium. Later runs reuse them and start fast.
REM Usage: run.bat            (normal start, skips installs when already done)
REM        run.bat --setup    (force a full dependency + Chromium reinstall)
REM        run.bat --autostart (Task Scheduler mode: minimized, no browser
REM                            tab, no pause — used by install-autostart.bat)
setlocal
cd /d %~dp0

REM --- Autostart mode: minimize self once, skip the browser tab --------------
set "AUTOSTART=0"
if /i "%~1"=="--autostart" (
  set "AUTOSTART=1"
  set "ASIN_SCRAPER_NO_BROWSER=1"
  if not "%ASIN_SCRAPER_MINIMIZED%"=="1" (
    set "ASIN_SCRAPER_MINIMIZED=1"
    start /min cmd /c "%~f0" --autostart
    exit /b 0
  )
)

REM --- Optional forced setup -------------------------------------------------
set "FORCE_SETUP=0"
if /i "%~1"=="--setup" set "FORCE_SETUP=1"

REM --- Port (the app reads ASIN_SCRAPER_PORT; default 7504) ------------------
if not defined ASIN_SCRAPER_PORT set "ASIN_SCRAPER_PORT=7504"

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
  set "FORCE_SETUP=1"
)

REM --- Dependencies (skipped when already installed) -----------------------
REM Only run pip install when forced, or when flask/playwright cannot be
REM imported from the venv. Otherwise the "Requirement already satisfied"
REM noise on every start is skipped.
if "%FORCE_SETUP%"=="1" goto do_install
venv\Scripts\python.exe -c "import flask, playwright" >nul 2>nul
if %errorlevel% equ 0 (
  echo Dependencies OK - skipping install.
  goto deps_done
)
:do_install
echo Installing dependencies...
venv\Scripts\python.exe -m pip install -r requirements.txt
if %errorlevel% neq 0 (
  echo ERROR: could not install dependencies. Check your internet connection and try again.
  pause
  exit /b 1
)
:deps_done

REM --- Playwright Chromium (skipped when already downloaded) ----------------
REM The browser lives in %LOCALAPPDATA%\ms-playwright\chromium-*. If such a
REM folder exists, there is nothing to download.
set "CHROMIUM_FOUND=0"
for /d %%D in ("%LOCALAPPDATA%\ms-playwright\chromium-*") do set "CHROMIUM_FOUND=1"
if "%FORCE_SETUP%"=="1" set "CHROMIUM_FOUND=0"
if "%CHROMIUM_FOUND%"=="1" (
  echo Playwright Chromium found - skipping download.
) else (
  echo Ensuring Playwright Chromium is installed...
  venv\Scripts\python.exe -m playwright install chromium
  if %errorlevel% neq 0 (
    echo ERROR: could not install Playwright Chromium. Check your internet connection and try again.
    pause
    exit /b 1
  )
)

REM --- Browser tab -----------------------------------------------------------
REM The app itself opens the tab (Chrome first, then the default browser),
REM the same way Amazon Tube Pro does it -- no separate waiter is needed here.
REM Set ASIN_SCRAPER_NO_BROWSER=1 to stop the app opening the tab.

echo Starting Amazon ASIN Scraper Software at http://127.0.0.1:%ASIN_SCRAPER_PORT%
echo Keep this window open while you use the app. Press Ctrl+C to stop it.
venv\Scripts\python.exe app.py
if "%AUTOSTART%"=="1" exit /b 0
pause
>>>>>>> a774b3dedc90ae2506af8c4dc70f82abfe2ae1ae
