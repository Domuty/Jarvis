@echo off
cd /d "%~dp0"
echo Installing/updating requirements (first run takes a minute)...
python -m pip install -q -r requirements.txt
python -m pip install -q dxcam >nul 2>&1
python agent.py
pause
