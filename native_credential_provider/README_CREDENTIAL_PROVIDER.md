# FaceGuard Native Windows Credential Provider (C++ COM DLL)

Implements Microsoft's V2 Credential Provider interfaces (`ICredentialProvider`, `ICredentialProviderSetUserArray`, `ICredentialProviderCredential2`) with V2 logo/label tile descriptors (`CPFG_CREDENTIAL_PROVIDER_LOGO`, `CPFG_CREDENTIAL_PROVIDER_LABEL`) under `native_credential_provider/src/`.

## Layout
- `src/` — C++ COM Credential Provider (`Dll.cpp`, `CFaceGuardProvider.*`, `CFaceGuardCredential.*`, `helpers.*`, `guid.h`) and desktop vault linker (`FaceGuardVaultLink.cpp`)
- `build_cp.bat` — Compiles x64 `FaceGuardCredentialProvider.dll` and `FaceGuardVaultLink.exe` into `build/`
- `install_cp.bat` — Copies DLL to `System32`, secures `%ProgramData%\FaceGuard`, registers CLSID in `HKLM`, registers `FaceGuardLogonService` (`SYSTEM`), and prompts to link the Windows password
- `link_windows_account.bat` — Standalone elevated launcher for `FaceGuardVaultLink.exe`
- `uninstall_cp.bat` — Stops `FaceGuardLogonService` and removes registry keys, `System32` DLL, and DPAPI vault

## How It Works
1. `FaceGuardCredentialProvider.dll` enumerates users via `GetUserSid`, queries `PKEY_Identity_QualifiedUserName` (supporting local, domain, and Microsoft accounts), and starts background verification over `\\.\pipe\FaceGuardLogonPipe`.
2. When verified (`AUTHORIZED:<Name>`), it unseals the DPAPI (`CryptProtectData` with `CRYPTPROTECT_LOCAL_MACHINE`) password from `%ProgramData%\FaceGuard\vault_<sid>.dat`, packs credentials via `CredPackAuthenticationBufferW` (with `KERB_INTERACTIVE_UNLOCK_LOGON` fallback), and triggers `CredentialsChanged` (`pbAutoLogonWithDefault = TRUE`).
3. On Windows 11, if *"For improved security, only allow Windows Hello sign-in for Microsoft accounts on this device"* (`DevicePasswordLessBuildVersion = 2`) is enabled, password-based tiles may be hidden on the lock screen until that toggle is turned off in **Settings → Accounts → Sign-in options**.
