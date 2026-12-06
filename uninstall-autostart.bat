@echo off
REM Remove the ASIN Scraper autostart + wake tasks created by
REM install-autostart.bat. The scraper itself is untouched —
REM you can still start it by hand with run.bat, and the nightly
REM schedule keeps working while the app is open.
REM
REM The tasks were created with administrator permission, so
REM removing them needs it too; this script asks once.
setlocal

net session >nul 2>&1
if errorlevel 1 (
  if /i "%~1"=="elevated" (
    echo ERROR: administrator permission is still missing.
    echo Delete the two tasks by hand in Task Scheduler:
    echo   "ASIN Scraper AutoStart" and "ASIN Scraper Wake".
    pause
    exit /b 1
  )
  echo Removing the tasks needs administrator permission.
  echo A Windows permission prompt will appear - click Yes.
  echo.
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -ArgumentList 'elevated' -Verb RunAs"
  if errorlevel 1 (
    echo The permission prompt was declined or could not start.
    echo Delete the two tasks by hand in Task Scheduler:
    echo   "ASIN Scraper AutoStart" and "ASIN Scraper Wake".
    pause
    exit /b 1
  )
  exit /b 0
)

echo Removing ASIN Scraper scheduled tasks...
schtasks /Query /TN "ASIN Scraper AutoStart" >nul 2>&1
if errorlevel 1 (
  echo [..] "ASIN Scraper AutoStart" was not found ^(already removed?^).
) else (
  schtasks /Delete /TN "ASIN Scraper AutoStart" /F
  if errorlevel 1 (
    echo [FAIL] Could not remove "ASIN Scraper AutoStart".
  ) else (
    echo [OK] "ASIN Scraper AutoStart" removed.
  )
)
schtasks /Query /TN "ASIN Scraper Wake" >nul 2>&1
if errorlevel 1 (
  echo [..] "ASIN Scraper Wake" was not found ^(already removed?^).
) else (
  schtasks /Delete /TN "ASIN Scraper Wake" /F
  if errorlevel 1 (
    echo [FAIL] Could not remove "ASIN Scraper Wake".
  ) else (
    echo [OK] "ASIN Scraper Wake" removed.
  )
)
echo.
echo Done. The PC will no longer start the scraper at logon or
echo wake for the nightly run.
pause
