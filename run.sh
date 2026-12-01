#!/bin/bash
# Start the Amazon ASIN Scraper Software (standalone) on http://127.0.0.1:7504
# First run creates the virtual environment, installs dependencies and
# downloads Playwright Chromium. Later runs reuse them and start fast.
# Usage: ./run.sh          (normal start, skips installs when already done)
#        ./run.sh --setup  (force a full dependency + Chromium reinstall)
set -e
cd "$(dirname "$0")"

FORCE_SETUP=0
if [ "${1:-}" = "--setup" ]; then FORCE_SETUP=1; fi

PORT="${ASIN_SCRAPER_PORT:-7504}"

if [ ! -x venv/bin/python ]; then
  echo "Creating virtual environment..."
  python3 -m venv venv
  venv/bin/pip install --upgrade pip
  FORCE_SETUP=1
fi

# --- Dependencies (skipped when already installed) ---------------------------
# Only run pip install when forced, or when flask/playwright cannot be
# imported from the venv. Otherwise the "Requirement already satisfied"
# noise on every start is skipped.
if [ "$FORCE_SETUP" = "1" ]; then
  echo "Installing dependencies..."
  venv/bin/pip install -r requirements.txt
elif venv/bin/python -c "import flask, playwright" 2>/dev/null; then
  echo "Dependencies OK - skipping install."
else
  echo "Installing dependencies..."
  venv/bin/pip install -r requirements.txt
fi

# --- Playwright Chromium (skipped when already downloaded) -------------------
# The browser lives in ~/.cache/ms-playwright/chromium-*. If such a folder
# exists, there is nothing to download.
if [ "$FORCE_SETUP" = "1" ]; then
  echo "Ensuring Playwright Chromium is installed..."
  venv/bin/python -m playwright install chromium
elif ls -d ~/.cache/ms-playwright/chromium-* >/dev/null 2>&1; then
  echo "Playwright Chromium found - skipping download."
else
  echo "Ensuring Playwright Chromium is installed..."
  venv/bin/python -m playwright install chromium
fi

# --- Open the app tab in the default browser once the server is ready --------
# A background subshell polls the URL and opens it as soon as it answers,
# then exits on its own. The terminal below keeps the server in the foreground.
(
  for i in $(seq 1 60); do
    if curl -fs -o /dev/null "http://127.0.0.1:$PORT/"; then
      if command -v xdg-open >/dev/null 2>&1; then
        xdg-open "http://127.0.0.1:$PORT/"
      elif command -v open >/dev/null 2>&1; then
        open "http://127.0.0.1:$PORT/"
      fi
      break
    fi
    sleep 1
  done
) &

echo "Starting Amazon ASIN Scraper Software at http://127.0.0.1:$PORT"
exec venv/bin/python app.py
