@echo off
REM Install Windows autostart + wake tasks for the ASIN Scraper
REM Auto Collect nightly scheduler (Phase B).
REM
REM Creates ONE Task Scheduler task and removes the old logon
REM task if present:
REM   "ASIN Scraper Wake" - runs run.bat --autostart daily at
REM      the wake time (default 21:25, five minutes before the
REM      21:30 nightly run) with "Wake the computer to run this
REM      task", so a sleeping PC wakes up for the run. If the app
REM      is already running, the extra copy exits by itself.
REM The scraper starts by itself once a day only: no logon
REM autostart, and a missed wake does not fire when the laptop
REM is switched on later (StartWhenAvailable off). Leftover
REM queue is collected with a manual "Run Auto Collect Now".
REM
REM On many PCs, creating these tasks needs administrator
REM permission ("Access is denied" otherwise), so this script
REM asks Windows for elevation once (click Yes on the prompt).
REM The tasks still belong to your user account and run
REM minimized with limited rights.
REM
REM This task is an OPTIONAL helper, not a requirement: without
REM it, keep the app open at the run time. A missed night never
REM auto-runs later.
REM
REM Usage: install-autostart.bat [wake-time HH:MM]
REM        install-autostart.bat            (wake 21:25)
REM        install-autostart.bat 22:55      (wake 22:55, for a
REM                                         23:00 run time)
REM Re-running replaces the task (idempotent). Remove it
REM again with uninstall-autostart.bat.
setlocal
cd /d %~dp0
set "APP_DIR=%~dp0"
set "WAKE_TIME=%~1"
if "%WAKE_TIME%"=="" set "WAKE_TIME=21:25"

REM --- Elevation ---------------------------------------------------
REM schtasks /Create fails with "Access is denied" without admin
REM rights on many systems. Relaunch elevated once, then create
REM the tasks in the elevated copy.
net session >nul 2>&1
if errorlevel 1 (
  if /i "%~2"=="elevated" (
    echo ERROR: administrator permission is still missing.
    goto manual_steps
  )
  echo Creating the tasks needs administrator permission on this PC.
  echo A Windows permission prompt will appear - click Yes.
  echo.
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -ArgumentList '%WAKE_TIME% elevated' -Verb RunAs"
  if errorlevel 1 (
    echo The permission prompt was declined or could not start.
    goto manual_steps
  )
  exit /b 0
)

echo ============================================================
echo  ASIN Scraper - Auto Collect autostart installer
echo  App folder : %APP_DIR%
echo  Wake time  : %WAKE_TIME% (set the UI run time 5 min later)
echo ============================================================
echo.

REM --- 1. Remove the old logon autostart task ----------------------
REM The scraper starts by itself ONCE a day (the Wake task
REM below). It must not auto-start at every logon or when the
REM laptop is switched on later; leftover queue is a manual
REM "Run Auto Collect Now" (user decision 2026-12-08).
set "AUTOSTART_OK=1"
schtasks /Query /TN "ASIN Scraper AutoStart" >nul 2>&1
if not errorlevel 1 (
  schtasks /Delete /TN "ASIN Scraper AutoStart" /F >nul 2>&1
  if not errorlevel 1 (
    echo [OK] Old "ASIN Scraper AutoStart" logon task removed.
  ) else (
    echo [WARN] Could not remove the old logon task. Delete
    echo        "ASIN Scraper AutoStart" in Task Scheduler yourself.
  )
) else (
  echo [OK] No logon autostart task present.
)
echo.

REM --- 2. Daily wake task ------------------------------------------
set "WAKE_OK=0"
schtasks /Create /TN "ASIN Scraper Wake" /TR "\"%APP_DIR%run.bat\" --autostart" /SC DAILY /ST %WAKE_TIME% /RL LIMITED /F
if not errorlevel 1 set "WAKE_OK=1"
if "%WAKE_OK%"=="1" (
  echo [OK] "ASIN Scraper Wake" created ^(daily %WAKE_TIME%^).
) else (
  echo [FAIL] Could not create the Wake task. Check the wake time
  echo        format ^(HH:MM, 24-hour^) and try again.
)
echo.

REM --- 3. Wake / battery / time-limit settings (PowerShell) -------
REM schtasks cannot set "Wake the computer to run this task";
REM PowerShell can. It also clears the schtasks defaults that
REM would stop the tasks on battery power or kill the app
REM after the default 3-day execution limit.
if "%WAKE_OK%"=="1" (
  powershell -NoProfile -ExecutionPolicy Bypass -Command "$t = Get-ScheduledTask -TaskName 'ASIN Scraper Wake' -ErrorAction Stop; $t.Settings.WakeToRun = $true; $t.Settings.StartWhenAvailable = $false; $t.Settings.MultipleInstances = 'IgnoreNew'; $t.Settings.DisallowStartIfOnBatteries = $false; $t.Settings.StopIfGoingOnBatteries = $false; $t.Settings.ExecutionTimeLimit = 'PT0S'; Set-ScheduledTask -InputObject $t | Out-Null; Write-Host '[OK] Wake task: WakeToRun set (no start-when-available: a missed wake does not fire on later power-on), battery limits cleared.'"
  if errorlevel 1 (
    echo [WARN] Could not set WakeToRun automatically.
    echo        Open Task Scheduler, double-click "ASIN Scraper Wake",
    echo        Conditions tab, and tick "Wake the computer to run
    echo        this task" yourself. Also untick the two AC-power
    echo        boxes there.
  )
  echo.
)

if "%AUTOSTART_OK%"=="0" goto manual_steps
if "%WAKE_OK%"=="0" goto manual_steps

echo Done. Two things left to verify (see README, "Auto Collect
echo scheduler" section):
echo   1. Windows power setting "Allow wake timers" = Enable.
echo   2. Test: set the UI run time a few minutes ahead, put the
echo      PC to sleep, and watch it wake and run.
echo.
echo Note: wake timers wake a SLEEPING PC. A fully shut-down PC
echo stays off (some BIOSes have an RTC power-on option); the
echo catch-up run then collects the queue at the next app start.
echo.
pause
exit /b 0

:manual_steps
echo.
echo ------------------------------------------------------------
echo The Wake task could not be created automatically. It is
echo OPTIONAL: without it, keep the app open at the run time.
echo A missed night never auto-runs later; leftover queue is a
echo manual "Run Auto Collect Now". To create the task by hand
echo in Task Scheduler:
echo.
echo 1. "ASIN Scraper Wake"
echo    Trigger: Daily at %WAKE_TIME%.
echo    Action: Start a program "%APP_DIR%run.bat"
echo            Arguments: --autostart
echo    Conditions tab: tick "Wake the computer to run this
echo    task". Settings tab: leave "Run task as soon as possible
echo    after a scheduled start is missed" UNTICKED, so a missed
echo    wake does not fire when the laptop is switched on later.
echo ------------------------------------------------------------
echo.
pause
exit /b 1
