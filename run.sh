#!/bin/bash
# Start the Amazon ASIN Scraper Software (standalone) on http://127.0.0.1:7504
# First run creates the virtual environment, installs dependencies and
# downloads Playwright Chromium. Later runs reuse them.
set -e
cd "$(dirname "$0")"

if [ ! -x venv/bin/python ]; then
  echo "Creating virtual environment..."
  python3 -m venv venv
  venv/bin/pip install --upgrade pip
fi

echo "Installing dependencies..."
venv/bin/pip install -r requirements.txt

echo "Ensuring Playwright Chromium is installed..."
venv/bin/python -m playwright install chromium

echo "Starting Amazon ASIN Scraper Software at http://127.0.0.1:7504"
exec venv/bin/python app.py
