@echo off
setlocal
cd /d "%~dp0"

net session >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Please right-click and "Run as administrator".
    if /i not "%~1"=="--nopause" pause
    exit /b 1
)

for %%I in ("%~dp0..") do set "REPO_ROOT=%%~fI"
set "DLL_SRC=%~dp0build\FaceGuardCredentialProvider.dll"
set "DLL_DST=%SystemRoot%\System32\FaceGuardCredentialProvider.dll"
set "CLSID={9D7B4A2E-8C1F-4E3A-B5D9-2F6E1A8C3042}"

if not exist "%DLL_SRC%" (
    echo [INFO] DLL not found, building first...
    call "%~dp0build_cp.bat" || (
        if /i not "%~1"=="--nopause" pause
        exit /b 1
    )
)

echo [1/4] Installing DLL to System32...
copy /y "%DLL_SRC%" "%DLL_DST%" || (
    if /i not "%~1"=="--nopause" pause
    exit /b 1
)

echo [2/4] Securing DPAPI credential vault folder (%ProgramData%\FaceGuard)...
if not exist "%ProgramData%\FaceGuard" mkdir "%ProgramData%\FaceGuard"
icacls "%ProgramData%\FaceGuard" /inheritance:r /grant:r "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F" >nul || (
    echo [ERROR] Failed to apply ACL on %ProgramData%\FaceGuard
    if /i not "%~1"=="--nopause" pause
    exit /b 1
)

echo [3/4] Registering Credential Provider CLSID in HKLM...
reg add "HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Authentication\Credential Providers\%CLSID%" /ve /t REG_SZ /d "FaceGuardCredentialProvider" /f || exit /b 1
reg add "HKLM\SOFTWARE\Classes\CLSID\%CLSID%" /ve /t REG_SZ /d "FaceGuardCredentialProvider" /f || exit /b 1
reg add "HKLM\SOFTWARE\Classes\CLSID\%CLSID%\InprocServer32" /ve /t REG_SZ /d "FaceGuardCredentialProvider.dll" /f || exit /b 1
reg add "HKLM\SOFTWARE\Classes\CLSID\%CLSID%\InprocServer32" /v ThreadingModel /t REG_SZ /d "Apartment" /f || exit /b 1

echo [4/4] Registering SYSTEM logon service task (FaceGuardLogonService)...
set "PY_EXE=%REPO_ROOT%\.venv\Scripts\pythonw.exe"
if not exist "%PY_EXE%" set "PY_EXE=%REPO_ROOT%\.venv\Scripts\python.exe"
set "ENTRY_SCRIPT=%REPO_ROOT%\face_screen_lock_v3.py"

powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$action = New-ScheduledTaskAction -Execute '%PY_EXE%' -Argument '\"%ENTRY_SCRIPT%\" --logon-service' -WorkingDirectory '%REPO_ROOT%';" ^
  "$trigger = New-ScheduledTaskTrigger -AtStartup;" ^
  "$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest;" ^
  "$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Seconds 0) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1);" ^
  "Register-ScheduledTask -TaskName 'FaceGuardLogonService' -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null;" ^
  "Stop-ScheduledTask -TaskName 'FaceGuardLogonService' -ErrorAction SilentlyContinue;" ^
  "Start-Sleep -Milliseconds 500;" ^
  "Start-ScheduledTask -TaskName 'FaceGuardLogonService'"

if errorlevel 1 (
    echo [WARN] Could not register/start FaceGuardLogonService scheduled task.
) else (
    echo [OK] FaceGuardLogonService task registered and started as SYSTEM.
)

if exist "%~dp0build\FaceGuardVaultLink.exe" (
    dir /b "%ProgramData%\FaceGuard\vault_*.dat" >nul 2>&1
    if errorlevel 1 (
        echo.
        echo [5/5] Linking Windows password into DPAPI vault ^(for automatic Win+L unlock^)...
        "%~dp0build\FaceGuardVaultLink.exe"
    )
)

echo.
echo [OK] FaceGuard Credential Provider installed!
echo      1. Press Win+L to test the Windows Lock Screen.
echo      2. If prompted or Sign-in options hides FaceGuard on Windows 11 Microsoft Account:
echo         Open Settings ^> Accounts ^> Sign-in options and turn OFF
echo         "For improved security, only allow Windows Hello sign-in for Microsoft accounts on this device",
echo         or re-run link_windows_account.bat as Administrator anytime.
echo      3. To remove anytime, run uninstall_cp.bat as Administrator.
if /i not "%~1"=="--nopause" pause
