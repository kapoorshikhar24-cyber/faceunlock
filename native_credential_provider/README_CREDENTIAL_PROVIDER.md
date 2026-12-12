# FaceGuard Native Windows Credential Provider (C++ COM DLL)

Implements Microsoft's V2 Credential Provider interfaces (`ICredentialProvider`, `ICredentialProviderSetUserArray`, `ICredentialProviderCredential2`) so FaceGuard appears on the Windows 10/11 Logon and Lock (`Win+L`) screen.

## How It Works
1. **`FaceGuardCredentialProvider.dll`** (loaded by `LogonUI.exe` in `SYSTEM` context) attaches a FaceGuard tile to each local/domain user via `GetUserSid`.
2. On first sign-in on that tile, entering your Windows password passes `KERB_INTERACTIVE_UNLOCK_LOGON` to Windows LSA and seals the credential via **DPAPI (`CryptProtectData` with `CRYPTPROTECT_LOCAL_MACHINE`)** in an ACL-restricted vault (`%ProgramData%\FaceGuard`, accessible only to `SYSTEM` and `Administrators`).
3. On subsequent locks/boots, `CFaceGuardCredential` connects to the local Python biometric verification service over `\\.\pipe\FaceGuardLogonPipe`.
4. When your enrolled face is verified (and liveness passes if enabled), the pipe replies `AUTHORIZED:<Name>`, and `CFaceGuardCredential` unseals the DPAPI credential and submits the standard `KERB_INTERACTIVE_UNLOCK_LOGON` buffer to Windows LSA—never bypassing LSA or storing plaintext passwords.
5. If verification fails or the service is offline, the Windows password field on the same tile always remains available as fallback.

## Build & Install
- Build x64 DLL (already built via Visual Studio Build Tools):
  `native_credential_provider\build_cp.bat`
- Install into `System32` & `HKLM` (Right-click → **Run as administrator**):
  `native_credential_provider\install_cp.bat`
- Uninstall cleanly (Right-click → **Run as administrator**):
  `native_credential_provider\uninstall_cp.bat`
