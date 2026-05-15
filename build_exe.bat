@echo off
setlocal EnableDelayedExpansion
title EcoWatch Builder

echo.
echo  ============================================
echo   EcoWatch -- Standalone EXE Builder
echo  ============================================
echo.

:: ── Check we are in the right folder ─────────────────────────────────
if not exist "ecowatch.py" (
    echo  [ERROR] ecowatch.py not found in this folder.
    echo  Make sure build_exe.bat is in the SAME folder as ecowatch.py
    echo  Current folder: %CD%
    goto :fail
)

:: ── Check Python ──────────────────────────────────────────────────────
echo  [1/5] Checking Python...
python --version >nul 2>&1
if errorlevel 1 (
    echo  [ERROR] Python not found on PATH.
    echo  Download from https://python.org
    echo  IMPORTANT: Check "Add Python to PATH" during install.
    goto :fail
)
for /f "tokens=*" %%v in ('python --version 2^>^&1') do echo         %%v found.

:: ── Upgrade pip silently ──────────────────────────────────────────────
echo  [2/5] Upgrading pip...
python -m pip install --upgrade pip --quiet 2>nul

:: ── Install required packages ─────────────────────────────────────────
echo  [3/5] Installing dependencies...

echo         psutil (required)...
python -m pip install psutil --quiet
if errorlevel 1 ( echo  [ERROR] Failed to install psutil. & goto :fail )

echo         pyinstaller (required)...
python -m pip install pyinstaller --quiet
if errorlevel 1 ( echo  [ERROR] Failed to install pyinstaller. & goto :fail )

echo         wmi (optional - Windows battery)...
python -m pip install wmi --quiet 2>nul

echo         pynvml (optional - NVIDIA GPU direct API)...
python -m pip install pynvml --quiet 2>nul
python -c "import pynvml; pynvml.nvmlInit(); print('         pynvml: NVIDIA GPU found')" 2>nul || echo         pynvml: no NVIDIA GPU or driver ^(nvidia-smi will be tried at runtime^)

:: ── Generate icon ─────────────────────────────────────────────────────
echo  [4/5] Generating icon...
python generate_icon.py
if errorlevel 1 (
    echo  [WARN] Icon generation failed. Building without custom icon.
    set ICON_ARG=
) else (
    set ICON_ARG=--icon=ecowatch_icon.ico
)

:: ── Clean old build ───────────────────────────────────────────────────
if exist build  rmdir /s /q build  2>nul
if exist dist   rmdir /s /q dist   2>nul

:: ── Build EXE ─────────────────────────────────────────────────────────
echo  [5/5] Building EcoWatch.exe...
echo         (this takes 30-90 seconds, please wait)
echo.

python -m PyInstaller ^
    --onefile ^
    --windowed ^
    --name EcoWatch ^
    --hidden-import psutil ^
    --hidden-import wmi ^
    --hidden-import pynvml ^
    --hidden-import tkinter ^
    --hidden-import tkinter.ttk ^
    --hidden-import tkinter.messagebox ^
    --exclude-module matplotlib ^
    --exclude-module numpy ^
    --exclude-module PIL ^
    --exclude-module clr ^
    --exclude-module pythonnet ^
    --noconfirm ^
    !ICON_ARG! ^
    ecowatch.py

if errorlevel 1 (
    echo.
    echo  [ERROR] PyInstaller build failed.
    echo  Check the output above for details.
    goto :fail
)

:: ── Verify output ─────────────────────────────────────────────────────
if not exist "dist\EcoWatch.exe" (
    echo  [ERROR] dist\EcoWatch.exe was not created.
    goto :fail
)

for %%f in ("dist\EcoWatch.exe") do set BYTES=%%~zf
set /a MB=!BYTES! / 1048576

echo.
echo  ============================================
echo   BUILD SUCCESSFUL
echo  ============================================
echo   File : dist\EcoWatch.exe
echo   Size : ~!MB! MB
echo  ============================================
echo.
echo  GPU support auto-detects at runtime:
echo    NVIDIA: nvidia-smi ships with your driver (no install needed)
echo    NVIDIA: pynvml now bundled for direct API access
echo    AMD   : ROCm drivers include rocm-smi
echo    LHM   : Run LHM + enable Options^>Remote Web Server (port 8085)
echo.
set /p RUN="  Launch EcoWatch.exe now? (y/n): "
if /i "!RUN!"=="y" (
    start "" "dist\EcoWatch.exe"
)
goto :done

:fail
echo.
echo  Build did not complete. Press any key to exit.
pause >nul
exit /b 1

:done
echo  Done. Press any key to exit.
pause >nul
exit /b 0
