@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

echo ============================================================
echo   SaveGuard - Tek Dosya Tasinabilir .EXE Olusturucu
echo ============================================================
echo.

if not exist ".venv\Scripts\python.exe" (
    call "%~dp0Kurulum.bat" --auto
    if errorlevel 1 exit /b 1
)

echo [1/2] PyInstaller kontrol ediliyor / kuruluyor...
".venv\Scripts\python.exe" -m pip install pyinstaller --quiet
if errorlevel 1 (
    echo HATA: PyInstaller kurulamadi.
    pause
    exit /b 1
)

echo [2/2] dist\SaveGuard.exe derleniyor (1-2 dakika surebilir)...
".venv\Scripts\python.exe" -m PyInstaller ^
    --noconsole ^
    --onefile ^
    --clean ^
    --name SaveGuard ^
    --collect-all customtkinter ^
    "run_gui.py"

if errorlevel 1 (
    echo HATA: EXE derleme basarisiz oldu.
    pause
    exit /b 1
)

echo.
echo ============================================================
echo   Hazir! Tek dosya uygulama: dist\SaveGuard.exe
echo   Bu .exe dosyasini Python olmayan herhangi bir Windows PC'de
echo   dogrudan calistirabilir veya GitHub Releases'a yukleyebilirsin.
echo ============================================================
echo.
explorer "%~dp0dist"
pause
endlocal
