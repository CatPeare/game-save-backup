@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul

for %%I in ("%~dp0..") do set "ROOT_DIR=%%~fI"
cd /d "%ROOT_DIR%"

set "AUTO_MODE=0"
if /I "%~1"=="--auto" set "AUTO_MODE=1"

echo ============================================================
echo   SaveGuard - One-Click Automatic Setup
echo ============================================================
echo.

call :FIND_PYTHON
if defined PY_EXE goto :HAVE_PYTHON

echo [1/3] Python 3.10+ not found on this PC.
where winget >nul 2>&1
if errorlevel 1 (
    echo.
    echo ERROR: winget is not available. Please install Python 3.12 manually:
    echo   https://www.python.org/downloads/windows/
    echo (Check "Add python.exe to PATH" during installation.)
    start "" "https://www.python.org/downloads/windows/"
    if "%AUTO_MODE%"=="0" pause
    exit /b 1
)

echo [1/3] Installing Python 3.12 automatically via winget (please wait)...
winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
if errorlevel 1 (
    echo User-scope install failed, retrying standard winget install...
    winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
    if errorlevel 1 (
        echo.
        echo ERROR: Python installation failed.
        echo Please install Python from https://www.python.org/downloads/windows/ and retry.
        if "%AUTO_MODE%"=="0" pause
        exit /b 1
    )
)

call :FIND_PYTHON
if not defined PY_EXE (
    echo.
    echo Python was installed, but PATH has not refreshed in this window yet.
    echo Please close this window and double-click SaveGuard.bat once more.
    if "%AUTO_MODE%"=="0" pause
    exit /b 1
)

:HAVE_PYTHON
echo [1/3] Python found: !PY_EXE!

if not exist ".venv\Scripts\python.exe" (
    echo [2/3] Creating virtual environment ^(.venv^)...
    "!PY_EXE!" -m venv ".venv"
    if errorlevel 1 (
        echo ERROR: Failed to create .venv!
        if "%AUTO_MODE%"=="0" pause
        exit /b 1
    )
) else (
    echo [2/3] Existing .venv found.
)

echo [3/3] Installing required packages ^(app\requirements.txt^)...
".venv\Scripts\python.exe" -m pip install --upgrade pip --quiet
".venv\Scripts\python.exe" -m pip install -r "app\requirements.txt" --quiet
if errorlevel 1 (
    echo ERROR: Failed to install packages. Check your internet connection.
    if "%AUTO_MODE%"=="0" pause
    exit /b 1
)

echo.
echo ============================================================
echo   Setup completed successfully!
echo ============================================================

if "%AUTO_MODE%"=="1" exit /b 0

echo.
set "MAKE_SHORTCUT=Y"
set /p "MAKE_SHORTCUT=Create a SaveGuard shortcut on Desktop? (Y/N) [Y]: "
if /I "!MAKE_SHORTCUT!"=="Y" (
    set "SG_DIR=%ROOT_DIR%"
    powershell -NoProfile -ExecutionPolicy Bypass -Command "$d = $env:SG_DIR; $ws = New-Object -ComObject WScript.Shell; $sc = $ws.CreateShortcut((Join-Path ([Environment]::GetFolderPath('Desktop')) 'SaveGuard.lnk')); $sc.TargetPath = (Join-Path $d 'SaveGuard.bat'); $sc.WorkingDirectory = $d; $sc.IconLocation = 'shell32.dll,46'; $sc.Description = 'SaveGuard - Game Save Backup Manager'; $sc.Save()"
    echo Desktop shortcut created.
)

echo.
echo Launching SaveGuard...
start "" ".venv\Scripts\pythonw.exe" "app\run_gui.py"
timeout /t 2 >nul
exit /b 0

:FIND_PYTHON
set "PY_EXE="
for %%P in (
    "%LOCALAPPDATA%\Programs\Python\Python314\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
    "C:\Program Files\Python314\python.exe"
    "C:\Program Files\Python313\python.exe"
    "C:\Program Files\Python312\python.exe"
    "C:\Program Files\Python311\python.exe"
) do (
    if not defined PY_EXE if exist %%~P (
        %%~P -c "import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)" >nul 2>&1
        if not errorlevel 1 set "PY_EXE=%%~P"
    )
)
if defined PY_EXE exit /b 0

for /f "delims=" %%I in ('py -3 -c "import sys; print(sys.executable) if sys.version_info >= (3,10) else sys.exit(1)" 2^>nul') do (
    if not defined PY_EXE set "PY_EXE=%%I"
)
if defined PY_EXE exit /b 0

for /f "delims=" %%I in ('python -c "import sys; print(sys.executable) if sys.version_info >= (3,10) else sys.exit(1)" 2^>nul') do (
    if not defined PY_EXE set "PY_EXE=%%I"
)
exit /b 0
