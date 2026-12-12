#pragma once

#include <guiddef.h>

// {9D7B4A2E-8C1F-4E3A-B5D9-2F6E1A8C3042}
DEFINE_GUID(CLSID_FaceGuardCredentialProvider,
    0x9d7b4a2e, 0x8c1f, 0x4e3a, 0xb5, 0xd9, 0x2f, 0x6e, 0x1a, 0x8c, 0x30, 0x42);

#define FACEGUARD_CLSID_STR L"{9D7B4A2E-8C1F-4E3A-B5D9-2F6E1A8C3042}"
#define FACEGUARD_PIPE_NAME L"\\\\.\\pipe\\FaceGuardLogonPipe"

enum FACEGUARD_FIELD_ID
{
    FID_TILEIMAGE = 0,
    FID_LABEL = 1,
    FID_LARGE_TEXT = 2,
    FID_SMALL_TEXT = 3,
    FID_PASSWORD = 4,
    FID_SUBMIT_BUTTON = 5,
    FID_COUNT = 6
};
