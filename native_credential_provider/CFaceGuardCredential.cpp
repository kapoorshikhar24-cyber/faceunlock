#include "CFaceGuardCredential.h"
#include "CFaceGuardProvider.h"
#include "helpers.h"

#include <propkey.h>
#include <shlwapi.h>
#include <cmath>
#include <new>

#pragma comment(lib, "Gdi32.lib")

namespace
{
    HBITMAP CreateFaceGuardTileBitmap()
    {
        const int size = 72;
        BITMAPINFO bmi = {};
        bmi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
        bmi.bmiHeader.biWidth = size;
        bmi.bmiHeader.biHeight = -size; // top-down
        bmi.bmiHeader.biPlanes = 1;
        bmi.bmiHeader.biBitCount = 32;
        bmi.bmiHeader.biCompression = BI_RGB;

        void* pBits = nullptr;
        HBITMAP hbmp = CreateDIBSection(nullptr, &bmi, DIB_RGB_COLORS, &pBits, nullptr, 0);
        if (!hbmp || !pBits) return nullptr;

        auto* px = static_cast<DWORD*>(pBits);
        const double cx = (size - 1) * 0.5;
        const double cy = (size - 1) * 0.5;
        for (int y = 0; y < size; ++y)
        {
            for (int x = 0; x < size; ++x)
            {
                double dx = x - cx;
                double dy = y - cy;
                double dist = std::sqrt(dx * dx + dy * dy);
                DWORD argb = 0x00000000;
                if (dist <= 34.0)
                {
                    if (dist >= 30.0)
                    {
                        argb = 0xFF10B981; // Emerald outer ring
                    }
                    else
                    {
                        argb = 0xFF0F172A; // Deep slate interior
                        // Simple biometric face silhouette: head circle + shoulders arc
                        double hdx = x - cx;
                        double hdy = y - (cy - 6.0);
                        double hdist = std::sqrt(hdx * hdx + hdy * hdy);
                        double sdx = (x - cx) / 1.35;
                        double sdy = y - (cy + 20.0);
                        double sdist = std::sqrt(sdx * sdx + sdy * sdy);
                        if ((hdist >= 7.0 && hdist <= 10.5) || (sdist >= 11.0 && sdist <= 14.5 && y <= cy + 20.0))
                        {
                            argb = 0xFFE2E8F0;
                        }
                    }
                }
                px[y * size + x] = argb;
            }
        }
        return hbmp;
    }
}

extern void DllAddRef();
extern void DllRelease();

CFaceGuardCredential::CFaceGuardCredential()
    : _cRef(1),
      _cpus(CPUS_INVALID),
      _pCredEvents(nullptr),
      _pProvider(nullptr),
      _hStopEvent(nullptr),
      _hVerifyThread(nullptr),
      _biometricVerified(false),
      _usedSealedVaultForLastLogon(false)
{
    DllAddRef();
    InitializeCriticalSection(&_csThread);
    ZeroMemory(_rgFieldDescs, sizeof(_rgFieldDescs));
}

CFaceGuardCredential::~CFaceGuardCredential()
{
    StopFaceVerificationThread();
    DeleteCriticalSection(&_csThread);
    if (_pCredEvents)
    {
        _pCredEvents->Release();
        _pCredEvents = nullptr;
    }
    if (_pProvider)
    {
        _pProvider->Release();
        _pProvider = nullptr;
    }
    for (DWORD i = 0; i < FID_COUNT; ++i)
    {
        CoTaskMemFree(_rgFieldDescs[i].pszLabel);
    }
    if (!_fieldStrings[FID_PASSWORD].empty())
    {
        SecureZeroMemory(&_fieldStrings[FID_PASSWORD][0],
                         _fieldStrings[FID_PASSWORD].size() * sizeof(wchar_t));
    }
    DllRelease();
}

HRESULT CFaceGuardCredential::Initialize(
    CREDENTIAL_PROVIDER_USAGE_SCENARIO cpus,
    const CREDENTIAL_PROVIDER_FIELD_DESCRIPTOR* rgcpfd,
    ICredentialProviderUser* pUser,
    CFaceGuardProvider* pProvider)
{
    _cpus = cpus;
    _pProvider = pProvider;
    if (_pProvider)
    {
        _pProvider->AddRef();
    }

    for (DWORD i = 0; i < FID_COUNT; ++i)
    {
        _rgFieldDescs[i].dwFieldID = rgcpfd[i].dwFieldID;
        _rgFieldDescs[i].cpft = rgcpfd[i].cpft;
        _rgFieldDescs[i].guidFieldType = rgcpfd[i].guidFieldType;
        if (rgcpfd[i].pszLabel)
        {
            SHStrDupW(rgcpfd[i].pszLabel, &_rgFieldDescs[i].pszLabel);
        }
    }

    if (pUser)
    {
        PWSTR pszSid = nullptr;
        if (SUCCEEDED(pUser->GetSid(&pszSid)) && pszSid)
        {
            _userSid = pszSid;
            CoTaskMemFree(pszSid);
        }

        PWSTR pszQual = nullptr;
        if (SUCCEEDED(pUser->GetStringValue(PKEY_Identity_QualifiedUserName, &pszQual)) && pszQual)
        {
            _qualifiedUserName = pszQual;
            CoTaskMemFree(pszQual);
        }

        PWSTR pszName = nullptr;
        if (SUCCEEDED(pUser->GetStringValue(PKEY_Identity_UserName, &pszName)) && pszName)
        {
            std::wstring full(pszName);
            CoTaskMemFree(pszName);
            size_t slash = full.find(L'\\');
            if (slash != std::wstring::npos)
            {
                _domainName = full.substr(0, slash);
                _userName = full.substr(slash + 1);
            }
            else
            {
                _userName = full;
            }
        }
        else if (!_qualifiedUserName.empty())
        {
            size_t slash = _qualifiedUserName.find(L'\\');
            if (slash != std::wstring::npos)
            {
                _domainName = _qualifiedUserName.substr(0, slash);
                _userName = _qualifiedUserName.substr(slash + 1);
            }
            else
            {
                _userName = _qualifiedUserName;
            }
        }
    }

    if (_domainName.empty())
    {
        wchar_t comp[MAX_COMPUTERNAME_LENGTH + 1] = {};
        DWORD cch = ARRAYSIZE(comp);
        if (GetComputerNameW(comp, &cch))
        {
            _domainName = comp;
        }
    }

    bool hasVault = HasVault();
    CpLogDebug(
        L"Cred::Initialize sid=%s user=%s qual=%s vault=%d",
        _userSid.c_str(), _userName.c_str(), _qualifiedUserName.c_str(), hasVault ? 1 : 0);

    _fieldStrings[FID_TILEIMAGE] = L"";
    _fieldStrings[FID_LABEL] = L"FaceGuard Biometric Unlock";
    _fieldStrings[FID_LARGE_TEXT] = L"FaceGuard Biometric Unlock";
    _fieldStrings[FID_SMALL_TEXT] = hasVault
        ? L"Look at camera to unlock with FaceGuard..."
        : L"Sign in once with password to link FaceGuard";
    _fieldStrings[FID_PASSWORD] = L"";
    _fieldStrings[FID_SUBMIT_BUTTON] = L"Unlock";
    return S_OK;
}

bool CFaceGuardCredential::HasVault() const
{
    return HasSealedPasswordForSid(_userSid.c_str());
}

void CFaceGuardCredential::StartBackgroundVerification()
{
    if (HasVault() && !_biometricVerified)
    {
        StartFaceVerificationThread();
    }
}

void CFaceGuardCredential::StopBackgroundVerification()
{
    StopFaceVerificationThread();
}

IFACEMETHODIMP_(ULONG) CFaceGuardCredential::AddRef()
{
    return InterlockedIncrement(&_cRef);
}

IFACEMETHODIMP_(ULONG) CFaceGuardCredential::Release()
{
    LONG cRef = InterlockedDecrement(&_cRef);
    if (!cRef)
    {
        delete this;
    }
    return cRef;
}

IFACEMETHODIMP CFaceGuardCredential::QueryInterface(REFIID riid, void** ppv)
{
    if (!ppv) return E_INVALIDARG;
    *ppv = nullptr;
    if (riid == IID_IUnknown || riid == IID_ICredentialProviderCredential ||
        riid == IID_ICredentialProviderCredential2)
    {
        *ppv = static_cast<ICredentialProviderCredential2*>(this);
        AddRef();
        return S_OK;
    }
    return E_NOINTERFACE;
}

IFACEMETHODIMP CFaceGuardCredential::Advise(ICredentialProviderCredentialEvents* pcpce)
{
    CpLogDebug(L"Cred::Advise pcpce=%p hasVault=%d verified=%d", pcpce, HasVault() ? 1 : 0, _biometricVerified ? 1 : 0);
    EnterCriticalSection(&_csThread);
    if (_pCredEvents)
    {
        _pCredEvents->Release();
        _pCredEvents = nullptr;
    }
    _pCredEvents = pcpce;
    if (_pCredEvents)
    {
        _pCredEvents->AddRef();
    }
    LeaveCriticalSection(&_csThread);

    if (pcpce && HasVault() && !_biometricVerified)
    {
        StartFaceVerificationThread();
    }
    return S_OK;
}

IFACEMETHODIMP CFaceGuardCredential::UnAdvise()
{
    EnterCriticalSection(&_csThread);
    if (_pCredEvents)
    {
        _pCredEvents->Release();
        _pCredEvents = nullptr;
    }
    LeaveCriticalSection(&_csThread);
    return S_OK;
}

IFACEMETHODIMP CFaceGuardCredential::SetSelected(BOOL* pbAutoLogon)
{
    if (!pbAutoLogon) return E_INVALIDARG;
    *pbAutoLogon = _biometricVerified ? TRUE : FALSE;
    CpLogDebug(L"Cred::SetSelected autoLogon=%d", *pbAutoLogon);
    return S_OK;
}

IFACEMETHODIMP CFaceGuardCredential::SetDeselected()
{
    return S_OK;
}

IFACEMETHODIMP CFaceGuardCredential::GetFieldState(
    DWORD dwFieldID,
    CREDENTIAL_PROVIDER_FIELD_STATE* pcpfs,
    CREDENTIAL_PROVIDER_FIELD_INTERACTIVE_STATE* pcpfis)
{
    if (!pcpfs || !pcpfis || dwFieldID >= FID_COUNT) return E_INVALIDARG;
    *pcpfis = CPFIS_NONE;
    switch (dwFieldID)
    {
    case FID_TILEIMAGE:
        *pcpfs = CPFS_DISPLAY_IN_BOTH;
        return S_OK;
    case FID_LABEL:
        *pcpfs = CPFS_DISPLAY_IN_DESELECTED_TILE;
        return S_OK;
    case FID_LARGE_TEXT:
    case FID_SMALL_TEXT:
        *pcpfs = CPFS_DISPLAY_IN_SELECTED_TILE;
        return S_OK;
    case FID_PASSWORD:
        *pcpfs = CPFS_DISPLAY_IN_SELECTED_TILE;
        *pcpfis = CPFIS_FOCUSED;
        return S_OK;
    case FID_SUBMIT_BUTTON:
        *pcpfs = CPFS_DISPLAY_IN_SELECTED_TILE;
        return S_OK;
    default:
        return E_INVALIDARG;
    }
}

IFACEMETHODIMP CFaceGuardCredential::GetStringValue(DWORD dwFieldID, PWSTR* ppwsz)
{
    if (!ppwsz || dwFieldID >= FID_COUNT) return E_INVALIDARG;
    if (dwFieldID == FID_TILEIMAGE)
    {
        *ppwsz = nullptr;
        return E_NOTIMPL;
    }
    return SHStrDupW(_fieldStrings[dwFieldID].c_str(), ppwsz);
}

IFACEMETHODIMP CFaceGuardCredential::GetBitmapValue(DWORD dwFieldID, HBITMAP* phbmp)
{
    if (!phbmp) return E_INVALIDARG;
    *phbmp = nullptr;
    if (dwFieldID == FID_TILEIMAGE)
    {
        *phbmp = CreateFaceGuardTileBitmap();
        CpLogDebug(L"Cred::GetBitmapValue hbmp=%p", *phbmp);
        return (*phbmp != nullptr) ? S_OK : E_OUTOFMEMORY;
    }
    return E_NOTIMPL;
}

IFACEMETHODIMP CFaceGuardCredential::GetCheckboxValue(DWORD, BOOL*, PWSTR* ppwszLabel)
{
    if (ppwszLabel) *ppwszLabel = nullptr;
    return E_NOTIMPL;
}

IFACEMETHODIMP CFaceGuardCredential::GetSubmitButtonValue(DWORD dwFieldID, DWORD* pdwAdjacentTo)
{
    if (!pdwAdjacentTo || dwFieldID != FID_SUBMIT_BUTTON) return E_INVALIDARG;
    *pdwAdjacentTo = FID_PASSWORD;
    return S_OK;
}

IFACEMETHODIMP CFaceGuardCredential::GetComboBoxValueCount(DWORD, DWORD*, DWORD*)
{
    return E_NOTIMPL;
}

IFACEMETHODIMP CFaceGuardCredential::GetComboBoxValueAt(DWORD, DWORD, PWSTR* ppwszItem)
{
    if (ppwszItem) *ppwszItem = nullptr;
    return E_NOTIMPL;
}

IFACEMETHODIMP CFaceGuardCredential::SetStringValue(DWORD dwFieldID, PCWSTR pwz)
{
    if (dwFieldID != FID_PASSWORD || !pwz) return E_INVALIDARG;
    if (!_fieldStrings[FID_PASSWORD].empty())
    {
        SecureZeroMemory(&_fieldStrings[FID_PASSWORD][0],
                         _fieldStrings[FID_PASSWORD].size() * sizeof(wchar_t));
    }
    _fieldStrings[FID_PASSWORD] = pwz;
    return S_OK;
}

IFACEMETHODIMP CFaceGuardCredential::SetCheckboxValue(DWORD, BOOL) { return E_NOTIMPL; }
IFACEMETHODIMP CFaceGuardCredential::SetComboBoxSelectedValue(DWORD, DWORD) { return E_NOTIMPL; }
IFACEMETHODIMP CFaceGuardCredential::CommandLinkClicked(DWORD) { return E_NOTIMPL; }

IFACEMETHODIMP CFaceGuardCredential::GetSerialization(
    CREDENTIAL_PROVIDER_GET_SERIALIZATION_RESPONSE* pcpgsr,
    CREDENTIAL_PROVIDER_CREDENTIAL_SERIALIZATION* pcpcs,
    PWSTR* ppwszOptionalStatusText,
    CREDENTIAL_PROVIDER_STATUS_ICON* pcpsiOptionalStatusIcon)
{
    if (!pcpgsr || !pcpcs) return E_INVALIDARG;
    *pcpgsr = CPGSR_NO_CREDENTIAL_NOT_FINISHED;
    if (ppwszOptionalStatusText) *ppwszOptionalStatusText = nullptr;
    if (pcpsiOptionalStatusIcon) *pcpsiOptionalStatusIcon = CPSI_NONE;

    std::wstring passwordToUse;
    if (_biometricVerified && HasSealedPasswordForSid(_userSid.c_str()))
    {
        if (LoadSealedPasswordForSid(_userSid.c_str(), passwordToUse))
        {
            _usedSealedVaultForLastLogon = true;
        }
    }

    if (passwordToUse.empty())
    {
        passwordToUse = _fieldStrings[FID_PASSWORD];
        _usedSealedVaultForLastLogon = false;
    }

    if (passwordToUse.empty())
    {
        if (ppwszOptionalStatusText)
        {
            SHStrDupW(L"Enter your Windows password or look at camera.", ppwszOptionalStatusText);
        }
        if (pcpsiOptionalStatusIcon) *pcpsiOptionalStatusIcon = CPSI_WARNING;
        return S_OK;
    }

    PCWSTR userForPack = _qualifiedUserName.empty() ? _userName.c_str() : _qualifiedUserName.c_str();
    HRESULT hr = PackKerberosInteractiveUnlockLogon(
        _domainName.c_str(),
        userForPack,
        passwordToUse.c_str(),
        _cpus,
        pcpcs);

    CpLogDebug(
        L"Cred::GetSerialization sid=%s user=%s usedVault=%d hr=0x%08X",
        _userSid.c_str(), userForPack, _usedSealedVaultForLastLogon ? 1 : 0, hr);

    if (SUCCEEDED(hr))
    {
        if (!_usedSealedVaultForLastLogon)
        {
            bool saved = SaveSealedPasswordForSid(_userSid.c_str(), passwordToUse.c_str());
            CpLogDebug(L"Cred::SaveSealedPassword sid=%s ok=%d", _userSid.c_str(), saved ? 1 : 0);
        }
        *pcpgsr = CPGSR_RETURN_CREDENTIAL_FINISHED;
    }

    SecureZeroMemory(&passwordToUse[0], passwordToUse.size() * sizeof(wchar_t));
    return hr;
}

IFACEMETHODIMP CFaceGuardCredential::ReportResult(
    NTSTATUS ntsStatus,
    NTSTATUS,
    PWSTR* ppwszOptionalStatusText,
    CREDENTIAL_PROVIDER_STATUS_ICON* pcpsiOptionalStatusIcon)
{
    if (ppwszOptionalStatusText) *ppwszOptionalStatusText = nullptr;
    if (pcpsiOptionalStatusIcon) *pcpsiOptionalStatusIcon = CPSI_NONE;

    if (ntsStatus < 0)
    {
        CpLogDebug(L"Cred::ReportResult FAILED nts=0x%08X usedVault=%d", ntsStatus, _usedSealedVaultForLastLogon ? 1 : 0);
        _biometricVerified = false;
        if (_usedSealedVaultForLastLogon)
        {
            ClearSealedPasswordForSid(_userSid.c_str());
            if (ppwszOptionalStatusText)
            {
                SHStrDupW(L"Stored Windows credential changed. Enter password to re-link FaceGuard.",
                          ppwszOptionalStatusText);
            }
            if (pcpsiOptionalStatusIcon) *pcpsiOptionalStatusIcon = CPSI_WARNING;
        }
    }
    else
    {
        CpLogDebug(L"Cred::ReportResult SUCCESS nts=0x%08X", ntsStatus);
        _biometricVerified = false;
    }
    return S_OK;
}

IFACEMETHODIMP CFaceGuardCredential::GetUserSid(PWSTR* sid)
{
    if (!sid) return E_INVALIDARG;
    *sid = nullptr;
    if (_userSid.empty()) return S_FALSE;
    return SHStrDupW(_userSid.c_str(), sid);
}

void CFaceGuardCredential::StartFaceVerificationThread()
{
    EnterCriticalSection(&_csThread);
    if (_hVerifyThread || _biometricVerified)
    {
        LeaveCriticalSection(&_csThread);
        return;
    }
    _hStopEvent = CreateEventW(nullptr, TRUE, FALSE, nullptr);
    if (!_hStopEvent)
    {
        LeaveCriticalSection(&_csThread);
        return;
    }
    AddRef();
    _hVerifyThread = CreateThread(nullptr, 0, VerificationThreadProc, this, 0, nullptr);
    if (!_hVerifyThread)
    {
        CloseHandle(_hStopEvent);
        _hStopEvent = nullptr;
        Release();
        LeaveCriticalSection(&_csThread);
        return;
    }
    LeaveCriticalSection(&_csThread);
    CpLogDebug(L"Cred::StartFaceVerificationThread started for user=%s", _userName.c_str());
}

void CFaceGuardCredential::StopFaceVerificationThread()
{
    EnterCriticalSection(&_csThread);
    HANDLE hStop = _hStopEvent;
    HANDLE hThread = _hVerifyThread;
    _hStopEvent = nullptr;
    _hVerifyThread = nullptr;
    LeaveCriticalSection(&_csThread);

    if (hStop)
    {
        SetEvent(hStop);
    }
    if (hThread)
    {
        DWORD waitRes = WaitForSingleObject(hThread, 4000);
        CloseHandle(hThread);
        if (hStop && waitRes == WAIT_OBJECT_0)
        {
            CloseHandle(hStop);
            hStop = nullptr;
        }
    }
    else if (hStop)
    {
        CloseHandle(hStop);
    }
}

DWORD WINAPI CFaceGuardCredential::VerificationThreadProc(LPVOID lpParam)
{
    auto* pThis = static_cast<CFaceGuardCredential*>(lpParam);
    pThis->RunFaceVerification();
    pThis->Release();
    return 0;
}

void CFaceGuardCredential::RunFaceVerification()
{
    EnterCriticalSection(&_csThread);
    HANDLE hStop = _hStopEvent;
    LeaveCriticalSection(&_csThread);

    DWORD waitDelay = 100;
    while (hStop && WaitForSingleObject(hStop, waitDelay) == WAIT_TIMEOUT)
    {
        waitDelay = 300;
        std::wstring matchedUser;
        if (QueryFaceGuardPipe(_userName.c_str(), matchedUser, 3500))
        {
            _biometricVerified = true;
            std::wstring msg = matchedUser.empty()
                ? L"Face verified! Unlocking Windows..."
                : (L"Face verified (" + matchedUser + L")! Unlocking...");
            _fieldStrings[FID_SMALL_TEXT] = msg;

            CpLogDebug(L"Cred::RunFaceVerification AUTHORIZED matched=%s", matchedUser.c_str());

            EnterCriticalSection(&_csThread);
            ICredentialProviderCredentialEvents* pEvents = _pCredEvents;
            if (pEvents) pEvents->AddRef();
            LeaveCriticalSection(&_csThread);

            if (pEvents)
            {
                pEvents->SetFieldString(this, FID_SMALL_TEXT, msg.c_str());
                pEvents->Release();
            }
            if (_pProvider)
            {
                _pProvider->NotifyCredentialsChanged();
            }
            break;
        }
    }
}
