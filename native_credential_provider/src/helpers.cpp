#include "helpers.h"
#include "guid.h"

#define SECURITY_WIN32
#include <security.h>
#include <shlwapi.h>
#include <wincred.h>
#include <dpapi.h>
#include <cstdarg>
#include <vector>

#pragma comment(lib, "Secur32.lib")
#pragma comment(lib, "Credui.lib")
#pragma comment(lib, "Crypt32.lib")
#pragma comment(lib, "Shlwapi.lib")

namespace
{
    std::wstring BuildVaultPath(PCWSTR pwzSid)
    {
        wchar_t progData[MAX_PATH] = {};
        DWORD len = GetEnvironmentVariableW(L"ProgramData", progData, ARRAYSIZE(progData));
        std::wstring base = (len > 0 && len < ARRAYSIZE(progData)) ? progData : L"C:\\ProgramData";
        std::wstring dir = base + L"\\FaceGuard";
        CreateDirectoryW(dir.c_str(), nullptr);

        std::wstring cleanSid;
        if (pwzSid != nullptr)
        {
            for (const wchar_t* p = pwzSid; *p != L'\0'; ++p)
            {
                if ((*p >= L'0' && *p <= L'9') || (*p >= L'A' && *p <= L'Z') ||
                    (*p >= L'a' && *p <= L'z') || *p == L'-' || *p == L'_')
                {
                    cleanSid.push_back(*p);
                }
            }
        }
        if (cleanSid.empty())
        {
            cleanSid = L"default";
        }
        return dir + L"\\vault_" + cleanSid + L".dat";
    }

    std::wstring GetFaceGuardDir()
    {
        wchar_t progData[MAX_PATH] = {};
        DWORD len = GetEnvironmentVariableW(L"ProgramData", progData, ARRAYSIZE(progData));
        std::wstring base = (len > 0 && len < ARRAYSIZE(progData)) ? progData : L"C:\\ProgramData";
        return base + L"\\FaceGuard";
    }
}

void CpLogDebug(const wchar_t* fmt, ...)
{
    std::wstring dir = GetFaceGuardDir();
    DWORD attrs = GetFileAttributesW(dir.c_str());
    if (attrs == INVALID_FILE_ATTRIBUTES || !(attrs & FILE_ATTRIBUTE_DIRECTORY))
    {
        return;
    }

    SYSTEMTIME st = {};
    GetLocalTime(&st);

    wchar_t msg[512] = {};
    va_list args;
    va_start(args, fmt);
    StringCchVPrintfW(msg, ARRAYSIZE(msg), fmt, args);
    va_end(args);

    wchar_t line[600] = {};
    StringCchPrintfW(
        line, ARRAYSIZE(line),
        L"[%04u-%02u-%02u %02u:%02u:%02u.%03u pid=%lu] %s\r\n",
        st.wYear, st.wMonth, st.wDay,
        st.wHour, st.wMinute, st.wSecond, st.wMilliseconds,
        GetCurrentProcessId(),
        msg);

    std::wstring logPath = dir + L"\\cp_debug.log";
    HANDLE hFile = CreateFileW(
        logPath.c_str(),
        FILE_APPEND_DATA,
        FILE_SHARE_READ | FILE_SHARE_WRITE,
        nullptr,
        OPEN_ALWAYS,
        FILE_ATTRIBUTE_NORMAL,
        nullptr);
    if (hFile == INVALID_HANDLE_VALUE)
    {
        return;
    }

    int utf8Len = WideCharToMultiByte(CP_UTF8, 0, line, -1, nullptr, 0, nullptr, nullptr);
    if (utf8Len > 1)
    {
        std::string utf8(utf8Len - 1, '\0');
        WideCharToMultiByte(CP_UTF8, 0, line, -1, &utf8[0], utf8Len, nullptr, nullptr);
        DWORD written = 0;
        WriteFile(hFile, utf8.data(), static_cast<DWORD>(utf8.size()), &written, nullptr);
    }
    CloseHandle(hFile);
}

HRESULT FieldDescriptorCoAllocCopy(
    const CREDENTIAL_PROVIDER_FIELD_DESCRIPTOR& src,
    CREDENTIAL_PROVIDER_FIELD_DESCRIPTOR** ppDst)
{
    *ppDst = nullptr;
    auto* pDst = static_cast<CREDENTIAL_PROVIDER_FIELD_DESCRIPTOR*>(
        CoTaskMemAlloc(sizeof(CREDENTIAL_PROVIDER_FIELD_DESCRIPTOR)));
    if (!pDst)
    {
        return E_OUTOFMEMORY;
    }

    pDst->dwFieldID = src.dwFieldID;
    pDst->cpft = src.cpft;
    pDst->guidFieldType = src.guidFieldType;
    pDst->pszLabel = nullptr;

    if (src.pszLabel)
    {
        HRESULT hr = SHStrDupW(src.pszLabel, &pDst->pszLabel);
        if (FAILED(hr))
        {
            CoTaskMemFree(pDst);
            return hr;
        }
    }

    *ppDst = pDst;
    return S_OK;
}

HRESULT UnicodeStringInitWithString(PCWSTR pwz, UNICODE_STRING* pus)
{
    if (!pwz || !pus)
    {
        return E_INVALIDARG;
    }
    size_t cch = 0;
    HRESULT hr = StringCchLengthW(pwz, 0x7FFF, &cch);
    if (FAILED(hr))
    {
        return hr;
    }
    USHORT cb = static_cast<USHORT>(cch * sizeof(WCHAR));
    pus->Length = cb;
    pus->MaximumLength = cb + sizeof(WCHAR);
    pus->Buffer = const_cast<PWSTR>(pwz);
    return S_OK;
}

HRESULT RetrieveNegotiateAuthPackage(ULONG* pulAuthPackage)
{
    HANDLE hLsa = nullptr;
    NTSTATUS status = LsaConnectUntrusted(&hLsa);
    if (status != 0)
    {
        return HRESULT_FROM_NT(status);
    }

    LSA_STRING packageName = {};
    CHAR nameBuf[] = NEGOSSP_NAME_A;
    packageName.Buffer = nameBuf;
    packageName.Length = static_cast<USHORT>(lstrlenA(nameBuf));
    packageName.MaximumLength = packageName.Length + 1;

    ULONG authPkg = 0;
    status = LsaLookupAuthenticationPackage(hLsa, &packageName, &authPkg);
    LsaDeregisterLogonProcess(hLsa);

    if (status != 0)
    {
        return HRESULT_FROM_NT(status);
    }
    *pulAuthPackage = authPkg;
    return S_OK;
}

static void CopyUnicodeStringIntoBuffer(
    const UNICODE_STRING& src,
    BYTE* basePtr,
    DWORD& offset,
    UNICODE_STRING& dst)
{
    dst.Length = src.Length;
    dst.MaximumLength = src.MaximumLength;
    dst.Buffer = reinterpret_cast<PWSTR>(basePtr + offset);
    if (src.Buffer && src.Length > 0)
    {
        CopyMemory(basePtr + offset, src.Buffer, src.Length);
    }
    offset += src.MaximumLength;
}

HRESULT PackKerberosInteractiveUnlockLogon(
    PCWSTR pwzDomain,
    PCWSTR pwzUsername,
    PCWSTR pwzPassword,
    CREDENTIAL_PROVIDER_USAGE_SCENARIO cpus,
    CREDENTIAL_PROVIDER_CREDENTIAL_SERIALIZATION* pcpcs)
{
    if (!pwzUsername || !pwzPassword || !pcpcs)
    {
        return E_INVALIDARG;
    }

    ZeroMemory(pcpcs, sizeof(*pcpcs));
    pcpcs->clsidCredentialProvider = CLSID_FaceGuardCredentialProvider;

    HRESULT hr = RetrieveNegotiateAuthPackage(&pcpcs->ulAuthenticationPackage);
    if (FAILED(hr))
    {
        return hr;
    }

    // Build qualified username for CredPackAuthenticationBufferW (handles local, domain, and MSA).
    std::wstring qualifiedUser(pwzUsername);
    if (qualifiedUser.find(L'\\') == std::wstring::npos &&
        qualifiedUser.find(L'@') == std::wstring::npos &&
        pwzDomain && pwzDomain[0] != L'\0')
    {
        qualifiedUser = std::wstring(pwzDomain) + L"\\" + qualifiedUser;
    }

    DWORD cbPacked = 0;
    std::wstring userCopy = qualifiedUser;
    std::wstring passCopy(pwzPassword);
    if (!CredPackAuthenticationBufferW(0, &userCopy[0], &passCopy[0], nullptr, &cbPacked) &&
        GetLastError() == ERROR_INSUFFICIENT_BUFFER && cbPacked > 0)
    {
        BYTE* pPacked = static_cast<BYTE*>(CoTaskMemAlloc(cbPacked));
        if (!pPacked)
        {
            SecureZeroMemory(&passCopy[0], passCopy.size() * sizeof(wchar_t));
            return E_OUTOFMEMORY;
        }
        ZeroMemory(pPacked, cbPacked);
        if (CredPackAuthenticationBufferW(0, &userCopy[0], &passCopy[0], pPacked, &cbPacked))
        {
            SecureZeroMemory(&passCopy[0], passCopy.size() * sizeof(wchar_t));
            pcpcs->cbSerialization = cbPacked;
            pcpcs->rgbSerialization = pPacked;
            return S_OK;
        }
        CoTaskMemFree(pPacked);
    }
    SecureZeroMemory(&passCopy[0], passCopy.size() * sizeof(wchar_t));

    // Fallback to explicit KERB_INTERACTIVE_UNLOCK_LOGON structure if CredPack fails.
    std::wstring shortUser(pwzUsername);
    std::wstring domainPart(pwzDomain ? pwzDomain : L"");
    size_t slashPos = shortUser.find(L'\\');
    if (slashPos != std::wstring::npos)
    {
        if (domainPart.empty())
        {
            domainPart = shortUser.substr(0, slashPos);
        }
        shortUser = shortUser.substr(slashPos + 1);
    }

    UNICODE_STRING domStr = {}, userStr = {}, passStr = {};
    hr = UnicodeStringInitWithString(domainPart.c_str(), &domStr);
    if (FAILED(hr)) return hr;
    hr = UnicodeStringInitWithString(shortUser.c_str(), &userStr);
    if (FAILED(hr)) return hr;
    hr = UnicodeStringInitWithString(pwzPassword, &passStr);
    if (FAILED(hr)) return hr;

    DWORD cbTotal = sizeof(KERB_INTERACTIVE_UNLOCK_LOGON) +
                    domStr.MaximumLength + userStr.MaximumLength + passStr.MaximumLength;

    BYTE* pBuf = static_cast<BYTE*>(CoTaskMemAlloc(cbTotal));
    if (!pBuf)
    {
        return E_OUTOFMEMORY;
    }
    ZeroMemory(pBuf, cbTotal);

    auto* pLogon = reinterpret_cast<KERB_INTERACTIVE_UNLOCK_LOGON*>(pBuf);
    pLogon->Logon.MessageType = (cpus == CPUS_UNLOCK_WORKSTATION)
        ? KerbWorkstationUnlockLogon
        : KerbInteractiveLogon;

    DWORD offset = sizeof(KERB_INTERACTIVE_UNLOCK_LOGON);
    CopyUnicodeStringIntoBuffer(domStr, pBuf, offset, pLogon->Logon.LogonDomainName);
    CopyUnicodeStringIntoBuffer(userStr, pBuf, offset, pLogon->Logon.UserName);
    CopyUnicodeStringIntoBuffer(passStr, pBuf, offset, pLogon->Logon.Password);

    pcpcs->cbSerialization = cbTotal;
    pcpcs->rgbSerialization = pBuf;
    return S_OK;
}

bool HasSealedPasswordForSid(PCWSTR pwzSid)
{
    std::wstring path = BuildVaultPath(pwzSid);
    DWORD attrs = GetFileAttributesW(path.c_str());
    return attrs != INVALID_FILE_ATTRIBUTES && !(attrs & FILE_ATTRIBUTE_DIRECTORY);
}

bool SaveSealedPasswordForSid(PCWSTR pwzSid, PCWSTR pwzPassword)
{
    if (!pwzSid || !pwzPassword || pwzPassword[0] == L'\0')
    {
        return false;
    }

    size_t cch = wcslen(pwzPassword);
    DATA_BLOB inBlob = {};
    inBlob.pbData = reinterpret_cast<BYTE*>(const_cast<PWSTR>(pwzPassword));
    inBlob.cbData = static_cast<DWORD>((cch + 1) * sizeof(WCHAR));

    DATA_BLOB outBlob = {};
    if (!CryptProtectData(&inBlob, L"FaceGuardVault", nullptr, nullptr, nullptr,
                          CRYPTPROTECT_LOCAL_MACHINE | CRYPTPROTECT_UI_FORBIDDEN, &outBlob))
    {
        return false;
    }

    std::wstring path = BuildVaultPath(pwzSid);
    HANDLE hFile = CreateFileW(path.c_str(), GENERIC_WRITE, 0, nullptr, CREATE_ALWAYS,
                               FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_SYSTEM, nullptr);
    bool ok = false;
    if (hFile != INVALID_HANDLE_VALUE)
    {
        DWORD written = 0;
        ok = WriteFile(hFile, outBlob.pbData, outBlob.cbData, &written, nullptr) &&
             written == outBlob.cbData;
        CloseHandle(hFile);
    }
    LocalFree(outBlob.pbData);
    return ok;
}

bool LoadSealedPasswordForSid(PCWSTR pwzSid, std::wstring& outPassword)
{
    outPassword.clear();
    std::wstring path = BuildVaultPath(pwzSid);
    HANDLE hFile = CreateFileW(path.c_str(), GENERIC_READ, FILE_SHARE_READ, nullptr,
                               OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (hFile == INVALID_HANDLE_VALUE)
    {
        return false;
    }

    DWORD size = GetFileSize(hFile, nullptr);
    if (size == INVALID_FILE_SIZE || size == 0 || size > 65536)
    {
        CloseHandle(hFile);
        return false;
    }

    std::vector<BYTE> cipher(size);
    DWORD readBytes = 0;
    BOOL readOk = ReadFile(hFile, cipher.data(), size, &readBytes, nullptr);
    CloseHandle(hFile);
    if (!readOk || readBytes != size)
    {
        return false;
    }

    DATA_BLOB inBlob = { size, cipher.data() };
    DATA_BLOB outBlob = {};
    if (!CryptUnprotectData(&inBlob, nullptr, nullptr, nullptr, nullptr,
                            CRYPTPROTECT_UI_FORBIDDEN, &outBlob))
    {
        return false;
    }

    if (outBlob.cbData >= sizeof(WCHAR))
    {
        outPassword.assign(reinterpret_cast<const WCHAR*>(outBlob.pbData));
    }
    SecureZeroMemory(outBlob.pbData, outBlob.cbData);
    LocalFree(outBlob.pbData);
    return !outPassword.empty();
}

void ClearSealedPasswordForSid(PCWSTR pwzSid)
{
    std::wstring path = BuildVaultPath(pwzSid);
    DeleteFileW(path.c_str());
}

bool QueryFaceGuardPipe(PCWSTR pwzUsername, std::wstring& outMatchedUser, DWORD timeoutMs)
{
    outMatchedUser.clear();
    if (!WaitNamedPipeW(FACEGUARD_PIPE_NAME, timeoutMs))
    {
        return false;
    }

    HANDLE hPipe = CreateFileW(
        FACEGUARD_PIPE_NAME,
        GENERIC_READ | GENERIC_WRITE,
        0,
        nullptr,
        OPEN_EXISTING,
        0,
        nullptr);
    if (hPipe == INVALID_HANDLE_VALUE)
    {
        return false;
    }

    DWORD mode = PIPE_READMODE_BYTE;
    SetNamedPipeHandleState(hPipe, &mode, nullptr, nullptr);

    char userUtf8[256] = {};
    WideCharToMultiByte(CP_UTF8, 0, pwzUsername ? pwzUsername : L"", -1,
                        userUtf8, sizeof(userUtf8) - 1, nullptr, nullptr);

    std::string req = std::string("VERIFY:") + userUtf8 + "\n";
    DWORD written = 0;
    BOOL writeOk = WriteFile(hPipe, req.c_str(), static_cast<DWORD>(req.size()), &written, nullptr);

    char respBuf[512] = {};
    DWORD readBytes = 0;
    BOOL readOk = writeOk ? ReadFile(hPipe, respBuf, sizeof(respBuf) - 1, &readBytes, nullptr) : FALSE;
    CloseHandle(hPipe);

    if (!readOk || readBytes == 0)
    {
        return false;
    }

    std::string resp(respBuf, readBytes);
    const std::string prefix = "AUTHORIZED:";
    if (resp.rfind(prefix, 0) == 0)
    {
        std::string namePart = resp.substr(prefix.size());
        while (!namePart.empty() && (namePart.back() == '\n' || namePart.back() == '\r'))
        {
            namePart.pop_back();
        }
        int wlen = MultiByteToWideChar(CP_UTF8, 0, namePart.c_str(), -1, nullptr, 0);
        if (wlen > 0)
        {
            std::wstring wname(wlen - 1, L'\0');
            MultiByteToWideChar(CP_UTF8, 0, namePart.c_str(), -1, &wname[0], wlen);
            outMatchedUser = wname;
        }
        return true;
    }
    return false;
}
