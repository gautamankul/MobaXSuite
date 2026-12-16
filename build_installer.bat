@echo off
REM Builds installer\MobaXSuite-Setup.exe (installs to Program Files, adds Start Menu + desktop shortcut).
REM Requires Inno Setup 6:  winget install JRSoftware.InnoSetup
setlocal
cd /d "%~dp0"

set PY=.venv\Scripts\python.exe
if not exist "%PY%" (
    echo Missing .venv - create it first: python -m venv .venv
    exit /b 1
)

"%PY%" -m pip install -e ".[gui]" pyinstaller pillow || exit /b 1

REM Convert the PNG to a multi-size .ico (needed by Inno Setup)
"%PY%" -c "from PIL import Image; Image.open('icons/android/playstore-icon.png').convert('RGBA').save('icons/MobaXSuite.ico', sizes=[(16,16),(24,24),(32,32),(48,48),(64,64),(128,128),(256,256)])" || exit /b 1

REM Folder build (fast startup, what the installer ships)
"%PY%" -m PyInstaller --noconfirm --clean --onedir --windowed ^
    --name MobaXSuite-gui --icon icons\MobaXSuite.ico ^
    --collect-submodules paramiko ^
    run_gui.py || exit /b 1

set ISCC=
where iscc >nul 2>nul && set ISCC=iscc
if not defined ISCC if exist "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe" set "ISCC=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
if not defined ISCC if exist "%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe" set "ISCC=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
if not defined ISCC (
    echo Inno Setup not found. Install it: winget install JRSoftware.InnoSetup
    exit /b 1
)

"%ISCC%" installer.iss || exit /b 1
echo.
echo Done: installer\MobaXSuite-Setup.exe
endlocal
