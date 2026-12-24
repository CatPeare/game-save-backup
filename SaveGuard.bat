@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\pythonw.exe" (
    call "%~dp0Kurulum.bat" --auto
    if errorlevel 1 (
        echo Kurulum basarisiz oldu. Lutfen Kurulum.bat dosyasini calistirip hatayi inceleyin.
        pause
        exit /b 1
    )
)

start "" ".venv\Scripts\pythonw.exe" "run_gui.py"
endlocal
