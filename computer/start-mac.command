#!/bin/bash
cd "$(dirname "$0")"
echo "Installing/updating requirements (first run takes a minute)..."
python3 -m pip install -q -r requirements.txt 2>/dev/null || python3 -m pip install -q --user -r requirements.txt
python3 agent.py
