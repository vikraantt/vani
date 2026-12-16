@echo off
rem वाणी - A SEO Call Assistant: opens the always-on-top sidebar (hidden from screen share).
rem Closing the sidebar window stops everything.
cd /d "%~dp0"
start "" ".venv\Scripts\pythonw.exe" -m app.overlay
