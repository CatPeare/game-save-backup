@echo off
setlocal
chcp 65001 >nul

for %%I in ("%~dp0..") do set "ROOT_DIR=%%~fI"
cd /d "%ROOT_DIR%"

echo ============================================================
echo   SaveGuard - Standalone Portable .EXE Builder
echo ============================================================
echo.

if not exist ".venv\Scripts\python.exe" (
    call "%~dp0Setup.bat" --auto
    if errorlevel 1 exit /b 1
)

echo [1/2] Checking / installing PyInstaller...
".venv\Scripts\python.exe" -m pip install pyinstaller --quiet
if errorlevel 1 (
    echo ERROR: Could not install PyInstaller.
    pause
    exit /b 1
)

echo [2/2] Building dist\SaveGuard.exe (may take 1-2 minutes)...
".venv\Scripts\python.exe" -m PyInstaller ^
    --noconsole ^
    --onefile ^
    --clean ^
    --name SaveGuard ^
    --paths "%ROOT_DIR%\app" ^
    --collect-all customtkinter ^
    "app\run_gui.py"

if errorlevel 1 (
    echo ERROR: EXE build failed.
    pause
    exit /b 1
)

echo.
echo ============================================================
echo   Done! Standalone app created at: dist\SaveGuard.exe
echo ============================================================
echo.
explorer "%ROOT_DIR%\dist"
pause
endlocal
