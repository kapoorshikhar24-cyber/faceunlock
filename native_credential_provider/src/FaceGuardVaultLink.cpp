#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <initguid.h>
#include <sddl.h>
#include <wincred.h>
#define SECURITY_WIN32
#include <security.h>
#include <cstdio>
#include <string>

#include "guid.h"
#include "helpers.h"

#pragma comment(lib, "Advapi32.lib")
#pragma comment(lib, "Credui.lib")
#pragma comment(lib, "Secur32.lib")
#pragma comment(lib, "Ole32.lib")

namespace
{
    std::wstring GetCurrentUserSidString()
    {
        std::wstring result;
        HANDLE hToken = nullptr;
        if (!OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &hToken))
        {
            return result;
        }
        DWORD cbNeeded = 0;
        GetTokenInformation(hToken, TokenUser, nullptr, 0, &cbNeeded);
        if (cbNeeded > 0)
        {
            auto* pUser = static_cast<TOKEN_USER*>(LocalAlloc(LPTR, cbNeeded));
            if (pUser)
            {
                if (GetTokenInformation(hToken, TokenUser, pUser, cbNeeded, &cbNeeded))
                {
                    LPWSTR pSidStr = nullptr;
                    if (ConvertSidToStringSidW(pUser->User.Sid, &pSidStr) && pSidStr)
                    {
                        result = pSidStr;
                        LocalFree(pSidStr);
                    }
                }
                LocalFree(pUser);
            }
        }
        CloseHandle(hToken);
        return result;
    }

    std::wstring GetLoggedOnSamUser()
    {
        wchar_t buf[256] = {};
        ULONG cch = ARRAYSIZE(buf);
        if (GetUserNameExW(NameSamCompatible, buf, &cch))
        {
            return buf;
        }
        return L"";
    }

    bool IsPasswordlessEnabled()
    {
        HKEY hKey = nullptr;
        if (RegOpenKeyExW(
                HKEY_LOCAL_MACHINE,
                L"SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion\\PasswordLess\\Device",
                0,
                KEY_READ,
                &hKey) != ERROR_SUCCESS)
        {
            return false;
        }
        DWORD val = 0;
        DWORD cb = sizeof(val);
        LSTATUS st = RegQueryValueExW(
            hKey, L"DevicePasswordLessBuildVersion", nullptr, nullptr,
            reinterpret_cast<LPBYTE>(&val), &cb);
        RegCloseKey(hKey);
        return st == ERROR_SUCCESS && val == 2;
    }
}

int wmain(int argc, wchar_t* argv[])
{
    std::wstring sid = GetCurrentUserSidString();
    for (int i = 1; i + 1 < argc; ++i)
    {
        if (wcscmp(argv[i], L"--sid") == 0 && argv[i + 1][0] != L'\0')
        {
            sid = argv[i + 1];
        }
    }

    if (sid.empty())
    {
        wprintf(L"[ERROR] Could not resolve Windows user SID.\n");
        return 1;
    }

    std::wstring samUser = GetLoggedOnSamUser();
    wprintf(L"FaceGuard Windows Account Linker\n");
    wprintf(L"  Account : %s\n", samUser.empty() ? L"(current user)" : samUser.c_str());
    wprintf(L"  SID     : %s\n", sid.c_str());

    if (IsPasswordlessEnabled())
    {
        wprintf(L"\n[INFO] Note: Windows 11 'Only allow Windows Hello sign-in for Microsoft accounts'\n");
        wprintf(L"       is currently ON (DevicePasswordLessBuildVersion=2).\n");
        wprintf(L"       If Lock Screen still hides non-Hello providers after linking, turn that\n");
        wprintf(L"       toggle OFF in Settings -> Accounts -> Sign-in options.\n\n");
    }

    // Pre-populate username in CredUI buffer
    DWORD cbIn = 0;
    wchar_t emptyPass[] = L"";
    std::wstring initUser = samUser;
    PVOID pInBuf = nullptr;
    if (!initUser.empty() &&
        !CredPackAuthenticationBufferW(0, &initUser[0], emptyPass, nullptr, &cbIn) &&
        GetLastError() == ERROR_INSUFFICIENT_BUFFER && cbIn > 0)
    {
        pInBuf = LocalAlloc(LPTR, cbIn);
        if (pInBuf && !CredPackAuthenticationBufferW(0, &initUser[0], emptyPass, static_cast<PBYTE>(pInBuf), &cbIn))
        {
            LocalFree(pInBuf);
            pInBuf = nullptr;
            cbIn = 0;
        }
    }

    CREDUI_INFOW ui = {};
    ui.cbSize = sizeof(ui);
    ui.hwndParent = GetConsoleWindow();
    ui.pszCaptionText = L"FaceGuard - Link Windows Account";
    ui.pszMessageText =
        L"Enter your Windows or Microsoft Account password (not PIN) to enable "
        L"automatic FaceGuard unlock on the Windows Lock Screen.";

    ULONG authPkg = 0;
    PVOID pOutBuf = nullptr;
    ULONG cbOut = 0;
    BOOL save = FALSE;
    DWORD err = CredUIPromptForWindowsCredentialsW(
        &ui, 0, &authPkg, pInBuf, cbIn, &pOutBuf, &cbOut, &save,
        CREDUIWIN_GENERIC);

    if (pInBuf)
    {
        SecureZeroMemory(pInBuf, cbIn);
        LocalFree(pInBuf);
    }

    if (err == ERROR_CANCELLED)
    {
        wprintf(L"[INFO] Cancelled by user.\n");
        return 2;
    }
    if (err != ERROR_SUCCESS || !pOutBuf)
    {
        wprintf(L"[ERROR] Credential prompt failed (win32=%lu).\n", err);
        return 1;
    }

    wchar_t userBuf[256] = {};
    wchar_t domBuf[256] = {};
    wchar_t passBuf[256] = {};
    DWORD cchUser = ARRAYSIZE(userBuf);
    DWORD cchDom = ARRAYSIZE(domBuf);
    DWORD cchPass = ARRAYSIZE(passBuf);
    BOOL unpacked = CredUnPackAuthenticationBufferW(
        0, pOutBuf, cbOut, userBuf, &cchUser, domBuf, &cchDom, passBuf, &cchPass);
    SecureZeroMemory(pOutBuf, cbOut);
    CoTaskMemFree(pOutBuf);

    if (!unpacked || passBuf[0] == L'\0')
    {
        SecureZeroMemory(passBuf, sizeof(passBuf));
        wprintf(L"[ERROR] Empty password or failed to unpack credential.\n");
        return 1;
    }

    // Verify password against local Windows LSA before sealing
    HANDLE hLogon = nullptr;
    PCWSTR logonUser = userBuf[0] ? userBuf : samUser.c_str();
    PCWSTR logonDom = (wcschr(logonUser, L'\\') || wcschr(logonUser, L'@')) ? nullptr : (domBuf[0] ? domBuf : L".");
    BOOL verified = LogonUserW(
        logonUser, logonDom, passBuf,
        LOGON32_LOGON_INTERACTIVE, LOGON32_PROVIDER_DEFAULT, &hLogon);
    DWORD logonErr = verified ? ERROR_SUCCESS : GetLastError();
    if (hLogon)
    {
        CloseHandle(hLogon);
    }

    if (!verified)
    {
        wprintf(L"[WARN] Windows rejected that password (win32=%lu).\n", logonErr);
        wprintf(L"       Make sure you entered your Windows/Microsoft Account password (not PIN),\n");
        wprintf(L"       and have signed in with your password at least once if using a Microsoft Account.\n");
        SecureZeroMemory(passBuf, sizeof(passBuf));
        return 1;
    }

    bool saved = SaveSealedPasswordForSid(sid.c_str(), passBuf);
    SecureZeroMemory(passBuf, sizeof(passBuf));
    if (!saved)
    {
        wprintf(L"[ERROR] Failed to write DPAPI vault in C:\\ProgramData\\FaceGuard (run as Administrator).\n");
        return 1;
    }

    wprintf(L"[OK] Windows credential verified and sealed into C:\\ProgramData\\FaceGuard!\n");
    wprintf(L"     Press Win+L to test automatic FaceGuard unlock.\n");
    return 0;
}
