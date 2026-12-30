#!/bin/sh
set -eu
sudo apt-get update
sudo apt-get install -y --no-install-recommends libatomic1
python -m pip install -r requirements.txt
python -m playwright install --with-deps chromium
python scripts/check_browser.py
