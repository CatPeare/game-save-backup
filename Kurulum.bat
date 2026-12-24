@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0"

set "AUTO_MODE=0"
if /I "%~1"=="--auto" set "AUTO_MODE=1"

echo ============================================================
echo   SaveGuard - Tek Tikla Otomatik Kurulum
echo ============================================================
echo.

call :FIND_PYTHON
if defined PY_EXE goto :HAVE_PYTHON

echo [1/3] Sistemde Python 3.10+ bulunamadi.
where winget >nul 2>&1
if errorlevel 1 (
    echo.
    echo HATA: winget bulunamadi. Lutfen Python 3.12'yi manuel kurun:
    echo   https://www.python.org/downloads/windows/
    echo (Kurulumda "Add python.exe to PATH" kutucugunu isaretleyin.)
    start "" "https://www.python.org/downloads/windows/"
    if "%AUTO_MODE%"=="0" pause
    exit /b 1
)

echo [1/3] winget ile Python 3.12 otomatik kuruluyor (lutfen bekleyin)...
winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
if errorlevel 1 (
    echo Kullanici kurulumu basarisiz oldu, standart winget kurulumu deneniyor...
    winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
    if errorlevel 1 (
        echo.
        echo HATA: Python kurulumu tamamlanamadi.
        echo Lutfen https://www.python.org/downloads/windows/ adresinden kurup tekrar deneyin.
        if "%AUTO_MODE%"=="0" pause
        exit /b 1
    )
)

call :FIND_PYTHON
if not defined PY_EXE (
    echo.
    echo Python kuruldu ancak bu pencerede PATH yenilenmedi.
    echo Lutfen bu pencereyi kapatip Kurulum.bat dosyasini bir kez daha acin.
    if "%AUTO_MODE%"=="0" pause
    exit /b 1
)

:HAVE_PYTHON
echo [1/3] Python bulundu: !PY_EXE!

if not exist ".venv\Scripts\python.exe" (
    echo [2/3] Sanal ortam ^(.venv^) olusturuluyor...
    "!PY_EXE!" -m venv ".venv"
    if errorlevel 1 (
        echo HATA: .venv olusturulamadi!
        if "%AUTO_MODE%"=="0" pause
        exit /b 1
    )
) else (
    echo [2/3] Mevcut .venv bulundu.
)

echo [3/3] Gerekli kutuphaneler kuruluyor ^(requirements.txt^)...
".venv\Scripts\python.exe" -m pip install --upgrade pip --quiet
".venv\Scripts\python.exe" -m pip install -r "requirements.txt" --quiet
if errorlevel 1 (
    echo HATA: Kutuphaneler kurulamadi. Internet baglantinizi kontrol edin.
    if "%AUTO_MODE%"=="0" pause
    exit /b 1
)

echo.
echo ============================================================
echo   Kurulum basariyla tamamlandi!
echo ============================================================

if "%AUTO_MODE%"=="1" exit /b 0

echo.
set "MAKE_SHORTCUT=E"
set /p "MAKE_SHORTCUT=Masaustune SaveGuard kisayolu olusturulsun mu? (E/H) [E]: "
if /I "!MAKE_SHORTCUT!"=="E" (
    set "SG_DIR=%~dp0"
    powershell -NoProfile -ExecutionPolicy Bypass -Command "$d = $env:SG_DIR; $ws = New-Object -ComObject WScript.Shell; $sc = $ws.CreateShortcut((Join-Path ([Environment]::GetFolderPath('Desktop')) 'SaveGuard.lnk')); $sc.TargetPath = (Join-Path $d 'SaveGuard.bat'); $sc.WorkingDirectory = $d.TrimEnd('\'); $sc.IconLocation = 'shell32.dll,46'; $sc.Description = 'SaveGuard - Oyun Save Yedekleyici'; $sc.Save()"
    echo Masaustu kisayolu olusturuldu.
)

echo.
echo SaveGuard aciliyor...
start "" ".venv\Scripts\pythonw.exe" "run_gui.py"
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
