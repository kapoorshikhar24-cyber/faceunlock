@echo off
setlocal

net session >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Please right-click and "Run as administrator".
    exit /b 1
)

set "CLSID={9D7B4A2E-8C1F-4E3A-B5D9-2F6E1A8C3042}"
set "DLL_DST=%SystemRoot%\System32\FaceGuardCredentialProvider.dll"

echo [1/4] Stopping and removing FaceGuardLogonService task...
schtasks /End /TN "FaceGuardLogonService" >nul 2>&1
schtasks /Delete /F /TN "FaceGuardLogonService" >nul 2>&1

echo [2/4] Removing HKLM Credential Provider registry keys...
reg delete "HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Authentication\Credential Providers\%CLSID%" /f >nul 2>&1
reg delete "HKLM\SOFTWARE\Classes\CLSID\%CLSID%" /f >nul 2>&1

echo [3/4] Removing System32 DLL...
if exist "%DLL_DST%" (
    del /f /q "%DLL_DST%" >nul 2>&1
    if exist "%DLL_DST%" (
        echo [WARN] DLL is currently loaded by LogonUI; scheduling deletion on next reboot.
        reg add "HKLM\SYSTEM\CurrentControlSet\Control\Session Manager" /v PendingFileRenameOperations /t REG_MULTI_SZ /d "\??\%DLL_DST%\0" /f >nul 2>&1
    )
)

echo [4/4] Cleaning DPAPI vault (%ProgramData%\FaceGuard)...
if exist "%ProgramData%\FaceGuard" rmdir /s /q "%ProgramData%\FaceGuard" >nul 2>&1

echo [OK] FaceGuard Credential Provider uninstalled.
