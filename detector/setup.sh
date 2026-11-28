#!/bin/sh
# Make detector-venv, the detector's own Python environment, at the top of the repository.
# open_water_search.py runs the detector with detector-venv/bin/python when it exists.
set -e
cd "$(dirname "$0")/.."
python3 -m venv detector-venv
detector-venv/bin/python -m pip install --upgrade pip
detector-venv/bin/python -m pip install -r detector/requirements.txt
echo "Detector ready: detector-venv/bin/python"
