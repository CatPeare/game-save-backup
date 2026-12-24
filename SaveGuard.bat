@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\pythonw.exe" (
    call "%~dp0scripts\Setup.bat" --auto
    if errorlevel 1 (
        echo Setup failed. Please run scripts\Setup.bat to inspect the error.
        pause
        exit /b 1
    )
)

start "" ".venv\Scripts\pythonw.exe" "app\run_gui.py"
endlocal
