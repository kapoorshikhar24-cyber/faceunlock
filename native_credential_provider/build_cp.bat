@echo off
setlocal
cd /d "%~dp0"

set "VCVARS=C:\Program Files (x86)\Microsoft Visual Studio\18\BuildTools\VC\Auxiliary\Build\vcvars64.bat"
if not exist "%VCVARS%" (
    for /f "delims=" %%F in ('dir /b /s "C:\Program Files*\Microsoft Visual Studio\vcvars64.bat" 2^>nul') do set "VCVARS=%%F"
)

if not exist "%VCVARS%" (
    echo [ERROR] Could not locate vcvars64.bat. Install Visual Studio C++ Build Tools.
    exit /b 1
)

call "%VCVARS%" || exit /b 1
if not exist build mkdir build

cl /nologo /std:c++17 /O2 /EHsc /W4 /DUNICODE /D_UNICODE /LD ^
    /I"src" ^
    /Fo"build\\" ^
    /Fe"build\FaceGuardCredentialProvider.dll" ^
    src\Dll.cpp src\CFaceGuardProvider.cpp src\CFaceGuardCredential.cpp src\helpers.cpp ^
    /link /DEF:src\FaceGuardCredentialProvider.def ^
    ole32.lib uuid.lib advapi32.lib secur32.lib credui.lib crypt32.lib shlwapi.lib gdi32.lib user32.lib

if errorlevel 1 (
    echo [ERROR] Compilation failed.
    exit /b 1
)

if not exist build\vault mkdir build\vault
cl /nologo /std:c++17 /O2 /EHsc /W4 /DUNICODE /D_UNICODE ^
    /I"src" ^
    /Fo"build\vault\\" ^
    /Fe"build\FaceGuardVaultLink.exe" ^
    src\FaceGuardVaultLink.cpp src\helpers.cpp ^
    /link ^
    ole32.lib uuid.lib advapi32.lib secur32.lib credui.lib crypt32.lib shlwapi.lib user32.lib

if errorlevel 1 (
    echo [ERROR] Vault linker compilation failed.
    exit /b 1
)

echo [OK] Built: %~dp0build\FaceGuardCredentialProvider.dll
echo [OK] Built: %~dp0build\FaceGuardVaultLink.exe
