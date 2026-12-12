@echo off
setlocal
cd /d "%~dp0"

net session >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Please right-click and "Run as administrator".
    pause
    exit /b 1
)

if not exist "%~dp0build\FaceGuardVaultLink.exe" (
    call "%~dp0build_cp.bat" || (
        pause
        exit /b 1
    )
)

"%~dp0build\FaceGuardVaultLink.exe"
pause
