@echo off
title Vani - A SEO Call Assistant (browser version)
cd /d "%~dp0"
echo Starting Vani - A SEO Call Assistant in the browser... (keep this window open; close it to stop)
echo For calls, use "Start Vani Sidebar" instead: it stays on top and is hidden from screen share.
start "" /min cmd /c "timeout /t 5 >nul & start http://127.0.0.1:8765"
".venv\Scripts\python.exe" -m uvicorn app.server:app --host 127.0.0.1 --port 8765
pause
