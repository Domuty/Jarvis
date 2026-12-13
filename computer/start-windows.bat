@echo off
cd /d "%~dp0"
echo Installing/updating requirements (first run takes a minute)...
python -m pip install -q -r requirements.txt
python agent.py
pause
