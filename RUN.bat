@echo off
SETLOCAL EnableDelayedExpansion

echo [1/4] Checking Virtual Environment...
if not exist ".venv" (
    echo Creating virtual environment...
    python -m venv .venv
)

echo [2/4] Activating VENV and Installing Dependencies...
call .venv\Scripts\activate
pip install -r requirements.txt

echo [3/4] Launching Browser...
start http://127.0.0.1:5000

echo [4/4] Starting StorageMap Server...
python app.py

pause