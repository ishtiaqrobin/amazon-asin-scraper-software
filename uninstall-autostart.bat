@echo off
REM Remove the ASIN Scraper autostart + wake tasks created by
REM install-autostart.bat. The scraper itself is untouched —
REM you can still start it by hand with run.bat, and the nightly
REM schedule keeps working while the app is open.
setlocal

echo Removing ASIN Scraper scheduled tasks...
schtasks /Delete /TN "ASIN Scraper AutoStart" /F
if %errorlevel% equ 0 (
  echo [OK] "ASIN Scraper AutoStart" removed.
) else (
  echo [..] "ASIN Scraper AutoStart" was not found ^(already removed?^).
)
schtasks /Delete /TN "ASIN Scraper Wake" /F
if %errorlevel% equ 0 (
  echo [OK] "ASIN Scraper Wake" removed.
) else (
  echo [..] "ASIN Scraper Wake" was not found ^(already removed?^).
)
echo.
echo Done. The PC will no longer start the scraper at logon or
echo wake for the nightly run.
pause
