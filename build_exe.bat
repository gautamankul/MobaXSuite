@echo off
REM Builds dist\MobaXSuite-gui.exe (windowed) and dist\MobaXSuite.exe (console).
REM Run from the project root:  build_exe.bat
setlocal
cd /d "%~dp0"

set PY=.venv\Scripts\python.exe
if not exist "%PY%" (
    echo Missing .venv - create it first: python -m venv .venv
    exit /b 1
)

"%PY%" -m pip install -e ".[gui]" pyinstaller pillow || exit /b 1

REM Icon: convert the PNG once (PyInstaller also accepts PNG when Pillow is installed)
set ICON=icons\android\playstore-icon.png

"%PY%" -m PyInstaller --noconfirm --clean --onefile --windowed ^
    --name MobaXSuite-gui --icon "%ICON%" ^
    --collect-submodules paramiko ^
    run_gui.py || exit /b 1

"%PY%" -m PyInstaller --noconfirm --onefile --console ^
    --name MobaXSuite --icon "%ICON%" ^
    --collect-submodules paramiko ^
    run_cli.py || exit /b 1

echo.
echo Done:
echo   dist\MobaXSuite-gui.exe
echo   dist\MobaXSuite.exe
endlocal
