#include "CFaceGuardProvider.h"
#include "CFaceGuardCredential.h"
#include "guid.h"
#include "helpers.h"

#include <shlguid.h>
#include <new>

extern void DllAddRef();
extern void DllRelease();

static const CREDENTIAL_PROVIDER_FIELD_DESCRIPTOR s_rgFieldDescs[FID_COUNT] =
{
    { FID_TILEIMAGE,     CPFT_TILE_IMAGE,    const_cast<PWSTR>(L"FaceGuard Logo"),        CPFG_CREDENTIAL_PROVIDER_LOGO },
    { FID_LABEL,         CPFT_SMALL_TEXT,    const_cast<PWSTR>(L"Tooltip"),               CPFG_CREDENTIAL_PROVIDER_LABEL },
    { FID_LARGE_TEXT,    CPFT_LARGE_TEXT,    const_cast<PWSTR>(L"FaceGuard Face Unlock"), GUID_NULL },
    { FID_SMALL_TEXT,    CPFT_SMALL_TEXT,    const_cast<PWSTR>(L"Status"),                GUID_NULL },
    { FID_PASSWORD,      CPFT_PASSWORD_TEXT, const_cast<PWSTR>(L"Windows Password"),      GUID_NULL },
    { FID_SUBMIT_BUTTON, CPFT_SUBMIT_BUTTON, const_cast<PWSTR>(L"Submit"),                GUID_NULL },
};

CFaceGuardProvider::CFaceGuardProvider()
    : _cRef(1),
      _cpus(CPUS_INVALID),
      _pEvents(nullptr),
      _upAdviseContext(0),
      _pUserArray(nullptr),
      _enumerated(false)
{
    DllAddRef();
}

CFaceGuardProvider::~CFaceGuardProvider()
{
    ReleaseCredentials();
    if (_pEvents)
    {
        _pEvents->Release();
        _pEvents = nullptr;
    }
    if (_pUserArray)
    {
        _pUserArray->Release();
        _pUserArray = nullptr;
    }
    DllRelease();
}

void CFaceGuardProvider::ReleaseCredentials()
{
    for (auto* cred : _credentials)
    {
        if (cred)
        {
            cred->StopBackgroundVerification();
            cred->Release();
        }
    }
    _credentials.clear();
    _enumerated = false;
}

void CFaceGuardProvider::NotifyCredentialsChanged()
{
    if (_pEvents)
    {
        CpLogDebug(L"Provider::NotifyCredentialsChanged firing CredentialsChanged");
        _pEvents->CredentialsChanged(_upAdviseContext);
    }
}

IFACEMETHODIMP_(ULONG) CFaceGuardProvider::AddRef()
{
    return InterlockedIncrement(&_cRef);
}

IFACEMETHODIMP_(ULONG) CFaceGuardProvider::Release()
{
    LONG cRef = InterlockedDecrement(&_cRef);
    if (!cRef)
    {
        delete this;
    }
    return cRef;
}

IFACEMETHODIMP CFaceGuardProvider::QueryInterface(REFIID riid, void** ppv)
{
    if (!ppv) return E_INVALIDARG;
    *ppv = nullptr;
    if (riid == IID_IUnknown || riid == IID_ICredentialProvider)
    {
        *ppv = static_cast<ICredentialProvider*>(this);
        AddRef();
        return S_OK;
    }
    if (riid == IID_ICredentialProviderSetUserArray)
    {
        *ppv = static_cast<ICredentialProviderSetUserArray*>(this);
        AddRef();
        return S_OK;
    }
    return E_NOINTERFACE;
}

IFACEMETHODIMP CFaceGuardProvider::SetUsageScenario(CREDENTIAL_PROVIDER_USAGE_SCENARIO cpus, DWORD)
{
    CpLogDebug(L"Provider::SetUsageScenario cpus=%d", static_cast<int>(cpus));
    switch (cpus)
    {
    case CPUS_LOGON:
    case CPUS_UNLOCK_WORKSTATION:
        _cpus = cpus;
        return S_OK;
    default:
        return E_NOTIMPL;
    }
}

IFACEMETHODIMP CFaceGuardProvider::SetSerialization(const CREDENTIAL_PROVIDER_CREDENTIAL_SERIALIZATION*)
{
    return E_NOTIMPL;
}

IFACEMETHODIMP CFaceGuardProvider::Advise(ICredentialProviderEvents* pcpe, UINT_PTR upAdviseContext)
{
    if (_pEvents)
    {
        _pEvents->Release();
        _pEvents = nullptr;
    }
    _pEvents = pcpe;
    _upAdviseContext = upAdviseContext;
    if (_pEvents)
    {
        _pEvents->AddRef();
        CpLogDebug(L"Provider::Advise enumerated=%d creds=%zu", _enumerated ? 1 : 0, _credentials.size());
        for (auto* cred : _credentials)
        {
            if (cred && cred->HasVault())
            {
                cred->StartBackgroundVerification();
            }
        }
    }
    return S_OK;
}

IFACEMETHODIMP CFaceGuardProvider::UnAdvise()
{
    CpLogDebug(L"Provider::UnAdvise");
    for (auto* cred : _credentials)
    {
        if (cred) cred->StopBackgroundVerification();
    }
    if (_pEvents)
    {
        _pEvents->Release();
        _pEvents = nullptr;
    }
    _upAdviseContext = 0;
    return S_OK;
}

IFACEMETHODIMP CFaceGuardProvider::GetFieldDescriptorCount(DWORD* pdwCount)
{
    if (!pdwCount) return E_INVALIDARG;
    *pdwCount = FID_COUNT;
    return S_OK;
}

IFACEMETHODIMP CFaceGuardProvider::GetFieldDescriptorAt(
    DWORD dwIndex,
    CREDENTIAL_PROVIDER_FIELD_DESCRIPTOR** ppcpfd)
{
    if (!ppcpfd || dwIndex >= FID_COUNT) return E_INVALIDARG;
    return FieldDescriptorCoAllocCopy(s_rgFieldDescs[dwIndex], ppcpfd);
}

IFACEMETHODIMP CFaceGuardProvider::SetUserArray(ICredentialProviderUserArray* users)
{
    ReleaseCredentials();
    if (_pUserArray)
    {
        _pUserArray->Release();
        _pUserArray = nullptr;
    }
    _pUserArray = users;
    if (_pUserArray)
    {
        _pUserArray->AddRef();
    }
    return S_OK;
}

void CFaceGuardProvider::EnumerateCredentials()
{
    if (_enumerated) return;
    _enumerated = true;

    if (!_pUserArray) return;
    DWORD count = 0;
    if (FAILED(_pUserArray->GetCount(&count))) return;

    for (DWORD i = 0; i < count; ++i)
    {
        ICredentialProviderUser* pUser = nullptr;
        if (SUCCEEDED(_pUserArray->GetAt(i, &pUser)) && pUser)
        {
            auto* pCred = new (std::nothrow) CFaceGuardCredential();
            if (pCred)
            {
                if (SUCCEEDED(pCred->Initialize(_cpus, s_rgFieldDescs, pUser, this)))
                {
                    if (_pEvents && pCred->HasVault())
                    {
                        pCred->StartBackgroundVerification();
                    }
                    _credentials.push_back(pCred);
                }
                else
                {
                    pCred->Release();
                }
            }
            pUser->Release();
        }
    }
}

IFACEMETHODIMP CFaceGuardProvider::GetCredentialCount(
    DWORD* pdwCount,
    DWORD* pdwDefault,
    BOOL* pbAutoLogonWithDefault)
{
    if (!pdwCount || !pdwDefault || !pbAutoLogonWithDefault) return E_INVALIDARG;
    EnumerateCredentials();

    *pdwCount = static_cast<DWORD>(_credentials.size());
    *pdwDefault = CREDENTIAL_PROVIDER_NO_DEFAULT;
    *pbAutoLogonWithDefault = FALSE;

    for (DWORD i = 0; i < *pdwCount; ++i)
    {
        if (_credentials[i]->IsBiometricVerified())
        {
            *pdwDefault = i;
            *pbAutoLogonWithDefault = TRUE;
            break;
        }
    }
    CpLogDebug(
        L"Provider::GetCredentialCount count=%lu default=%lu autoLogon=%d",
        *pdwCount, *pdwDefault, *pbAutoLogonWithDefault);
    return S_OK;
}

IFACEMETHODIMP CFaceGuardProvider::GetCredentialAt(
    DWORD dwIndex,
    ICredentialProviderCredential** ppcpc)
{
    CpLogDebug(L"Provider::GetCredentialAt index=%lu", dwIndex);
    if (!ppcpc || dwIndex >= _credentials.size()) return E_INVALIDARG;
    return _credentials[dwIndex]->QueryInterface(IID_PPV_ARGS(ppcpc));
}
