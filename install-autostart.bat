<<<<<<< HEAD
@echo off
REM Install Windows autostart + wake tasks for the ASIN Scraper
REM Auto Collect nightly scheduler (Phase B).
REM
REM Creates two Task Scheduler tasks:
REM   1. "ASIN Scraper AutoStart" - starts the scraper minimized
REM      at every logon (run.bat --autostart).
REM   2. "ASIN Scraper Wake"      - runs run.bat --autostart daily
REM      at the wake time (default 21:25, five minutes before the
REM      21:30 nightly run) with "Wake the computer to run this
REM      task", so a sleeping PC wakes up for the run. If the app
REM      is already running, the extra copy exits by itself.
REM
REM On many PCs, creating these tasks needs administrator
REM permission ("Access is denied" otherwise), so this script
REM asks Windows for elevation once (click Yes on the prompt).
REM The tasks still belong to your user account and run
REM minimized with limited rights.
REM
REM These tasks are OPTIONAL helpers, not a requirement: without
REM them, keep the app open at the run time, or let the catch-up
REM run collect the queue the next time the app starts.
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

REM --- 1. Logon autostart task ------------------------------------
set "AUTOSTART_OK=0"
schtasks /Create /TN "ASIN Scraper AutoStart" /TR "\"%APP_DIR%run.bat\" --autostart" /SC ONLOGON /RL LIMITED /F
if not errorlevel 1 set "AUTOSTART_OK=1"
if "%AUTOSTART_OK%"=="1" (
  echo [OK] "ASIN Scraper AutoStart" created ^(starts at logon^).
) else (
  echo [FAIL] Could not create the AutoStart task.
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
  powershell -NoProfile -ExecutionPolicy Bypass -Command "$t = Get-ScheduledTask -TaskName 'ASIN Scraper Wake' -ErrorAction Stop; $t.Settings.WakeToRun = $true; $t.Settings.StartWhenAvailable = $true; $t.Settings.MultipleInstances = 'IgnoreNew'; $t.Settings.DisallowStartIfOnBatteries = $false; $t.Settings.StopIfGoingOnBatteries = $false; $t.Settings.ExecutionTimeLimit = 'PT0S'; Set-ScheduledTask -InputObject $t | Out-Null; Write-Host '[OK] Wake task: WakeToRun + StartWhenAvailable set, battery limits cleared.'"
  if errorlevel 1 (
    echo [WARN] Could not set WakeToRun automatically.
    echo        Open Task Scheduler, double-click "ASIN Scraper Wake",
    echo        Conditions tab, and tick "Wake the computer to run
    echo        this task" yourself. Also untick the two AC-power
    echo        boxes there.
  )
  echo.
)
if "%AUTOSTART_OK%"=="1" (
  powershell -NoProfile -ExecutionPolicy Bypass -Command "$t = Get-ScheduledTask -TaskName 'ASIN Scraper AutoStart' -ErrorAction Stop; $t.Settings.DisallowStartIfOnBatteries = $false; $t.Settings.StopIfGoingOnBatteries = $false; $t.Settings.ExecutionTimeLimit = 'PT0S'; Set-ScheduledTask -InputObject $t | Out-Null; Write-Host '[OK] AutoStart task: battery limits cleared.'"
  if errorlevel 1 (
    echo [WARN] Could not clear the AutoStart battery limits.
    echo        Open Task Scheduler, double-click "ASIN Scraper
    echo        AutoStart", Conditions tab, and untick the two
    echo        AC-power boxes yourself.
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
echo The tasks could not be created automatically. They are
echo OPTIONAL: without them, keep the app open at the run time,
echo or the catch-up run collects the queue at the next app
echo start. To create them by hand in Task Scheduler:
echo.
echo 1. "ASIN Scraper AutoStart"
echo    Trigger: At log on.
echo    Action: Start a program "%APP_DIR%run.bat"
echo            Arguments: --autostart
echo.
echo 2. "ASIN Scraper Wake"
echo    Trigger: Daily at %WAKE_TIME%.
echo    Action: Start a program "%APP_DIR%run.bat"
echo            Arguments: --autostart
echo    Conditions tab: tick "Wake the computer to run this
echo    task". Settings tab: tick "Run task as soon as possible
echo    after a scheduled start is missed".
echo ------------------------------------------------------------
echo.
pause
exit /b 1
=======
@echo off
REM Install Windows autostart + wake tasks for the ASIN Scraper
REM Auto Collect nightly scheduler (Phase B).
REM
REM Creates two Task Scheduler tasks:
REM   1. "ASIN Scraper AutoStart" - starts the scraper minimized
REM      at every logon (run.bat --autostart).
REM   2. "ASIN Scraper Wake"      - runs run.bat --autostart daily
REM      at the wake time (default 21:25, five minutes before the
REM      21:30 nightly run) with "Wake the computer to run this
REM      task", so a sleeping PC wakes up for the run. If the app
REM      is already running, the extra copy exits by itself.
REM
REM On many PCs, creating these tasks needs administrator
REM permission ("Access is denied" otherwise), so this script
REM asks Windows for elevation once (click Yes on the prompt).
REM The tasks still belong to your user account and run
REM minimized with limited rights.
REM
REM These tasks are OPTIONAL helpers, not a requirement: without
REM them, keep the app open at the run time, or let the catch-up
REM run collect the queue the next time the app starts.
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

REM --- 1. Logon autostart task ------------------------------------
set "AUTOSTART_OK=0"
schtasks /Create /TN "ASIN Scraper AutoStart" /TR "\"%APP_DIR%run.bat\" --autostart" /SC ONLOGON /RL LIMITED /F
if not errorlevel 1 set "AUTOSTART_OK=1"
if "%AUTOSTART_OK%"=="1" (
  echo [OK] "ASIN Scraper AutoStart" created ^(starts at logon^).
) else (
  echo [FAIL] Could not create the AutoStart task.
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
  powershell -NoProfile -ExecutionPolicy Bypass -Command "$t = Get-ScheduledTask -TaskName 'ASIN Scraper Wake' -ErrorAction Stop; $t.Settings.WakeToRun = $true; $t.Settings.StartWhenAvailable = $true; $t.Settings.MultipleInstances = 'IgnoreNew'; $t.Settings.DisallowStartIfOnBatteries = $false; $t.Settings.StopIfGoingOnBatteries = $false; $t.Settings.ExecutionTimeLimit = 'PT0S'; Set-ScheduledTask -InputObject $t | Out-Null; Write-Host '[OK] Wake task: WakeToRun + StartWhenAvailable set, battery limits cleared.'"
  if errorlevel 1 (
    echo [WARN] Could not set WakeToRun automatically.
    echo        Open Task Scheduler, double-click "ASIN Scraper Wake",
    echo        Conditions tab, and tick "Wake the computer to run
    echo        this task" yourself. Also untick the two AC-power
    echo        boxes there.
  )
  echo.
)
if "%AUTOSTART_OK%"=="1" (
  powershell -NoProfile -ExecutionPolicy Bypass -Command "$t = Get-ScheduledTask -TaskName 'ASIN Scraper AutoStart' -ErrorAction Stop; $t.Settings.DisallowStartIfOnBatteries = $false; $t.Settings.StopIfGoingOnBatteries = $false; $t.Settings.ExecutionTimeLimit = 'PT0S'; Set-ScheduledTask -InputObject $t | Out-Null; Write-Host '[OK] AutoStart task: battery limits cleared.'"
  if errorlevel 1 (
    echo [WARN] Could not clear the AutoStart battery limits.
    echo        Open Task Scheduler, double-click "ASIN Scraper
    echo        AutoStart", Conditions tab, and untick the two
    echo        AC-power boxes yourself.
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
echo The tasks could not be created automatically. They are
echo OPTIONAL: without them, keep the app open at the run time,
echo or the catch-up run collects the queue at the next app
echo start. To create them by hand in Task Scheduler:
echo.
echo 1. "ASIN Scraper AutoStart"
echo    Trigger: At log on.
echo    Action: Start a program "%APP_DIR%run.bat"
echo            Arguments: --autostart
echo.
echo 2. "ASIN Scraper Wake"
echo    Trigger: Daily at %WAKE_TIME%.
echo    Action: Start a program "%APP_DIR%run.bat"
echo            Arguments: --autostart
echo    Conditions tab: tick "Wake the computer to run this
echo    task". Settings tab: tick "Run task as soon as possible
echo    after a scheduled start is missed".
echo ------------------------------------------------------------
echo.
pause
exit /b 1
>>>>>>> a774b3dedc90ae2506af8c4dc70f82abfe2ae1ae
