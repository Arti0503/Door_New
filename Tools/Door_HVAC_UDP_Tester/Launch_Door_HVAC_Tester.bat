@echo off
cd /d "%~dp0"
start "" pythonw "%~dp0door_hvac_tester.py"
if errorlevel 1 (
    python "%~dp0door_hvac_tester.py"
    pause
)
