@echo off
REM Install Windows autostart + wake tasks for the ASIN Scraper
REM Auto Collect nightly scheduler (Phase B).
REM
REM Creates two per-user Task Scheduler tasks (no admin needed):
REM   1. "ASIN Scraper AutoStart" - starts the scraper minimized
REM      at every logon (run.bat --autostart).
REM   2. "ASIN Scraper Wake"      - runs run.bat --autostart daily
REM      at the wake time (default 21:25, five minutes before the
REM      21:30 nightly run) with "Wake the computer to run this
REM      task", so a sleeping PC wakes up for the run. If the app
REM      is already running, the extra copy exits by itself.
REM
REM Usage: install-autostart.bat [wake-time HH:MM]
REM        install-autostart.bat            (wake 21:25)
REM        install-autostart.bat 22:55      (wake 22:55, for a
REM                                         23:00 run time)
REM Re-running replaces both tasks (idempotent). Remove them
REM again with uninstall-autostart.bat.
setlocal
cd /d %~dp0
set "APP_DIR=%~dp0"
set "WAKE_TIME=%~1"
if "%WAKE_TIME%"=="" set "WAKE_TIME=21:25"

echo ============================================================
echo  ASIN Scraper - Auto Collect autostart installer
echo  App folder : %APP_DIR%
echo  Wake time  : %WAKE_TIME% (set the UI run time 5 min later)
echo ============================================================
echo.

REM --- 1. Logon autostart task ------------------------------------
schtasks /Create /TN "ASIN Scraper AutoStart" /TR "\"%APP_DIR%run.bat\" --autostart" /SC ONLOGON /RL LIMITED /F
if %errorlevel% neq 0 (
  echo ERROR: could not create the AutoStart task.
  echo Try again, or create it by hand in Task Scheduler:
  echo   Trigger: At log on.  Action: "%APP_DIR%run.bat" --autostart
  pause
  exit /b 1
)
echo [OK] "ASIN Scraper AutoStart" created (starts at logon).

REM --- 2. Daily wake task ------------------------------------------
schtasks /Create /TN "ASIN Scraper Wake" /TR "\"%APP_DIR%run.bat\" --autostart" /SC DAILY /ST %WAKE_TIME% /RL LIMITED /F
if %errorlevel% neq 0 (
  echo ERROR: could not create the Wake task.
  echo Check the wake time format ^(HH:MM, 24-hour^) and try again.
  pause
  exit /b 1
)
echo [OK] "ASIN Scraper Wake" created (daily %WAKE_TIME%).

REM --- 3. Wake + run-when-available settings (PowerShell) ----------
REM schtasks cannot set "Wake the computer to run this task";
REM PowerShell can, for your own tasks, without admin.
powershell -NoProfile -ExecutionPolicy Bypass -Command "$t = Get-ScheduledTask -TaskName 'ASIN Scraper Wake' -ErrorAction Stop; $t.Settings.WakeToRun = $true; $t.Settings.StartWhenAvailable = $true; $t.Settings.MultipleInstances = 'IgnoreNew'; Set-ScheduledTask -InputObject $t | Out-Null; Write-Host '[OK] Wake task: WakeToRun + StartWhenAvailable set.'"
if %errorlevel% neq 0 (
  echo [WARN] Could not set WakeToRun automatically.
  echo        Open Task Scheduler, double-click "ASIN Scraper Wake",
  echo        Conditions tab, and tick "Wake the computer to run
  echo        this task" yourself.
)

echo.
echo Done. Two things left to verify (see README, "Auto Collect
echo scheduler" section):
echo   1. Windows power setting "Allow wake timers" = Enable.
echo   2. Test: set the UI run time a few minutes ahead, put the
echo      PC to sleep, and watch it wake and run.
echo.
echo Note: wake timers wake a SLEEPING PC. A fully shut-down PC
echo stays off (some BIOSes have an RTC power-on option).
echo.
pause
