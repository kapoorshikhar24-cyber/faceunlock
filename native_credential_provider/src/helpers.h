#pragma once

#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <credentialprovider.h>
#include <ntsecapi.h>
#include <strsafe.h>
#include <string>

HRESULT FieldDescriptorCoAllocCopy(
    const CREDENTIAL_PROVIDER_FIELD_DESCRIPTOR& src,
    CREDENTIAL_PROVIDER_FIELD_DESCRIPTOR** ppDst);

HRESULT UnicodeStringInitWithString(
    PCWSTR pwz,
    UNICODE_STRING* pus);

HRESULT RetrieveNegotiateAuthPackage(
    ULONG* pulAuthPackage);

HRESULT PackKerberosInteractiveUnlockLogon(
    PCWSTR pwzDomain,
    PCWSTR pwzUsername,
    PCWSTR pwzPassword,
    CREDENTIAL_PROVIDER_USAGE_SCENARIO cpus,
    CREDENTIAL_PROVIDER_CREDENTIAL_SERIALIZATION* pcpcs);

bool HasSealedPasswordForSid(PCWSTR pwzSid);
bool SaveSealedPasswordForSid(PCWSTR pwzSid, PCWSTR pwzPassword);
bool LoadSealedPasswordForSid(PCWSTR pwzSid, std::wstring& outPassword);
void ClearSealedPasswordForSid(PCWSTR pwzSid);

bool QueryFaceGuardPipe(PCWSTR pwzUsername, std::wstring& outMatchedUser, DWORD timeoutMs = 4500);
void CpLogDebug(const wchar_t* fmt, ...);
