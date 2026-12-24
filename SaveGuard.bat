@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\pythonw.exe" (
    call "%~dp0Setup.bat" --auto
    if errorlevel 1 (
        echo Setup failed. Please run Setup.bat to inspect the error.
        pause
        exit /b 1
    )
)

start "" ".venv\Scripts\pythonw.exe" "run_gui.py"
endlocal
