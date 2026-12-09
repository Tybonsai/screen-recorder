@echo off
rem Double-click to start Screen Recorder (no console window stays open).
cd /d "%~dp0"
where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "%~dp0screen_recorder.py"
) else (
    start "" python "%~dp0screen_recorder.py"
)
