"""Windows Named Pipe biometric verification server for FaceGuardCredentialProvider.dll."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import threading
from typing import Any, Callable

from .config import BASE_DIR
from .platform_utils import OS

PIPE_NAME = r"\\.\pipe\FaceGuardLogonPipe"
CREDENTIAL_PROVIDER_CLSID = "{9D7B4A2E-8C1F-4E3A-B5D9-2F6E1A8C3042}"
DLL_BUILD_PATH = BASE_DIR / "native_credential_provider" / "build" / "FaceGuardCredentialProvider.dll"

if OS == "Windows":
    import winreg

    _PIPE_ACCESS_DUPLEX = 0x00000003
    _PIPE_TYPE_BYTE = 0x00000000
    _PIPE_READMODE_BYTE = 0x00000000
    _PIPE_WAIT = 0x00000000
    _INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
    _ERROR_PIPE_CONNECTED = 535

    class _SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", wintypes.LPVOID),
            ("bInheritHandle", wintypes.BOOL),
        ]


def get_credential_provider_status() -> dict[str, bool | str]:
    """Inspect build, System32 installation, and HKLM registration state of the C++ DLL."""
    dll_built = DLL_BUILD_PATH.is_file()
    if OS != "Windows":
        return {
            "dll_built": dll_built,
            "dll_installed": False,
            "hklm_registered": False,
            "clsid": CREDENTIAL_PROVIDER_CLSID,
        }

    sys32_dll = Path(r"C:\Windows\System32\FaceGuardCredentialProvider.dll")
    dll_installed = sys32_dll.is_file()
    hklm_registered = False
    try:
        key_path = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\Authentication\Credential Providers\{CREDENTIAL_PROVIDER_CLSID}"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path, 0, winreg.KEY_READ):
            hklm_registered = True
    except OSError:
        hklm_registered = False

    return {
        "dll_built": dll_built,
        "dll_installed": dll_installed,
        "hklm_registered": hklm_registered,
        "clsid": CREDENTIAL_PROVIDER_CLSID,
    }


def is_pipe_available(pipe_name: str = PIPE_NAME, timeout_ms: int = 50) -> bool:
    """Return True if another server instance (e.g., SYSTEM LogonService) is hosting the pipe."""
    if OS != "Windows":
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        if kernel32.WaitNamedPipeW(pipe_name, timeout_ms):
            return True
        err = kernel32.GetLastError()
        # ERROR_SEM_TIMEOUT (121) / ERROR_PIPE_BUSY (231): pipe exists with active instances.
        return err in (121, 231)
    except Exception:
        return False


def _get_current_windows_sid() -> str:
    if OS != "Windows":
        return ""
    try:
        advapi32 = ctypes.windll.advapi32
        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        advapi32.OpenProcessToken.restype = wintypes.BOOL
        advapi32.ConvertSidToStringSidW.argtypes = [wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR)]
        advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
        k32.LocalFree.argtypes = [wintypes.LPVOID]

        htok = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(k32.GetCurrentProcess(), 0x0008, ctypes.byref(htok)):
            return ""
        try:
            needed = wintypes.DWORD(0)
            advapi32.GetTokenInformation(htok, 1, None, 0, ctypes.byref(needed))
            if needed.value == 0:
                return ""
            buf = ctypes.create_string_buffer(needed.value)
            if not advapi32.GetTokenInformation(htok, 1, buf, needed, ctypes.byref(needed)):
                return ""
            psid = ctypes.c_void_p.from_buffer_copy(buf.raw[: ctypes.sizeof(ctypes.c_void_p)])
            sid_ptr = wintypes.LPWSTR()
            if advapi32.ConvertSidToStringSidW(psid, ctypes.byref(sid_ptr)) and sid_ptr.value:
                sid = str(sid_ptr.value)
                k32.LocalFree(sid_ptr)
                return sid
        finally:
            k32.CloseHandle(htok)
    except Exception:
        pass
    return ""


def get_windows_vault_status() -> dict[str, Any]:
    """Inspect Windows account SID, DPAPI vault presence, and PasswordLess lock-screen policy."""
    if OS != "Windows":
        return {
            "sid": "",
            "windows_user": "",
            "vault_linked": None,
            "vault_restricted": False,
            "passwordless_only": False,
        }

    sid = _get_current_windows_sid()
    win_user = os.environ.get("USERNAME", "")
    passwordless_only = False
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\PasswordLess\Device",
            0,
            winreg.KEY_READ,
        ) as key:
            val, _ = winreg.QueryValueEx(key, "DevicePasswordLessBuildVersion")
            passwordless_only = int(val) == 2
    except OSError:
        passwordless_only = False

    vault_linked: bool | None = False
    vault_restricted = False
    vault_dir = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "FaceGuard"
    if sid:
        vault_file = vault_dir / f"vault_{sid}.dat"
        try:
            vault_linked = vault_file.is_file()
        except PermissionError:
            # Restricted SYSTEM & Administrators ACL when desktop runs non-elevated
            vault_linked = None
            vault_restricted = True
        except OSError:
            vault_linked = False

    return {
        "sid": sid,
        "windows_user": win_user,
        "vault_linked": vault_linked,
        "vault_restricted": vault_restricted,
        "passwordless_only": passwordless_only,
    }


def launch_windows_vault_linker() -> tuple[bool, str]:
    """Launch the elevated Windows account linker (link_windows_account.bat via UAC)."""
    if OS != "Windows":
        return False, "Windows only"
    bat_path = BASE_DIR / "native_credential_provider" / "link_windows_account.bat"
    if not bat_path.is_file():
        return False, f"Missing {bat_path.name}"
    try:
        rc = ctypes.windll.shell32.ShellExecuteW(
            None,
            "runas",
            "cmd.exe",
            f'/c "{bat_path}"',
            str(bat_path.parent),
            1,
        )
        if rc <= 32:
            return False, "Elevation declined or failed"
        return True, "Account linker opened (complete the Windows prompt)"
    except Exception as exc:
        return False, str(exc)


class LogonPipeServer:
    """
    Serves biometric verification requests from LogonUI (FaceGuardCredentialProvider.dll)
    over \\.\\pipe\\FaceGuardLogonPipe.
    """

    def __init__(
        self,
        verify_callback: Callable[[str], str | None],
        pipe_name: str = PIPE_NAME,
    ) -> None:
        self.verify_callback = verify_callback
        self.pipe_name = pipe_name
        self._stop_event = threading.Event()
        self._threads: list[threading.Thread] = []
        self._num_workers = 2
        self.is_running = False

    def start(self) -> bool:
        if OS != "Windows":
            return False
        if self.is_running:
            return True
        self._stop_event.clear()
        self._threads = []
        for _ in range(self._num_workers):
            t = threading.Thread(target=self._serve_loop, daemon=True)
            t.start()
            self._threads.append(t)
        self.is_running = True
        return True

    def stop(self) -> None:
        if not self.is_running:
            return
        self._stop_event.set()
        self.is_running = False
        if OS == "Windows":
            k32 = ctypes.windll.kernel32
            k32.CreateFileW.restype = wintypes.HANDLE
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            # Wake each blocking ConnectNamedPipe worker cleanly
            for _ in range(len(self._threads) + 2):
                if not any(t.is_alive() for t in self._threads):
                    break
                try:
                    k32.WaitNamedPipeW(self.pipe_name, 100)
                    h = k32.CreateFileW(self.pipe_name, 0xC0000000, 0, None, 3, 0, None)
                    if h != _INVALID_HANDLE_VALUE and h:
                        k32.CloseHandle(h)
                except Exception:
                    pass
                for t in self._threads:
                    if t.is_alive():
                        t.join(timeout=0.15)
        for t in self._threads:
            if t.is_alive():
                t.join(timeout=1.0)
        self._threads.clear()

    def _create_pipe_instance(self):
        k32 = ctypes.windll.kernel32
        advapi32 = ctypes.windll.advapi32

        p_sd = wintypes.LPVOID()
        sa_ptr = None
        sa = _SECURITY_ATTRIBUTES()

        # Allow SYSTEM (LogonUI), Builtin Administrators, and Interactive User
        sddl = "D:(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;IU)"
        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.LPVOID),
            ctypes.POINTER(wintypes.DWORD),
        ]
        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL

        if advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(p_sd), None):
            sa.nLength = ctypes.sizeof(_SECURITY_ATTRIBUTES)
            sa.lpSecurityDescriptor = p_sd
            sa.bInheritHandle = False
            sa_ptr = ctypes.byref(sa)

        try:
            k32.CreateNamedPipeW.argtypes = [
                wintypes.LPCWSTR,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.LPVOID,
            ]
            k32.CreateNamedPipeW.restype = wintypes.HANDLE
            hpipe = k32.CreateNamedPipeW(
                self.pipe_name,
                _PIPE_ACCESS_DUPLEX,
                _PIPE_TYPE_BYTE | _PIPE_READMODE_BYTE | _PIPE_WAIT,
                4,
                1024,
                1024,
                0,
                sa_ptr,
            )
            return hpipe
        finally:
            if p_sd.value:
                k32.LocalFree(p_sd)

    def _serve_loop(self) -> None:
        k32 = ctypes.windll.kernel32
        while not self._stop_event.is_set():
            hpipe = self._create_pipe_instance()
            if hpipe == _INVALID_HANDLE_VALUE or not hpipe:
                self._stop_event.wait(0.5)
                continue

            try:
                connected = bool(k32.ConnectNamedPipe(hpipe, None))
                if not connected and k32.GetLastError() == _ERROR_PIPE_CONNECTED:
                    connected = True

                if self._stop_event.is_set():
                    break

                if connected:
                    self._handle_client(k32, hpipe)
            except Exception:
                pass
            finally:
                try:
                    k32.DisconnectNamedPipe(hpipe)
                except Exception:
                    pass
                try:
                    k32.CloseHandle(hpipe)
                except Exception:
                    pass

    def _handle_client(self, k32, hpipe) -> None:
        buf = ctypes.create_string_buffer(512)
        bytes_read = wintypes.DWORD(0)
        ok = k32.ReadFile(hpipe, buf, 511, ctypes.byref(bytes_read), None)
        if not ok or bytes_read.value == 0:
            return

        raw = buf.raw[: bytes_read.value].decode("utf-8", errors="ignore").strip()
        username = ""
        if raw.startswith("VERIFY:"):
            username = raw[len("VERIFY:") :].strip()

        matched = None
        if raw.startswith("VERIFY:"):
            matched = self.verify_callback(username)

        if matched:
            resp = f"AUTHORIZED:{matched}\n".encode("utf-8")
        else:
            resp = b"DENIED\n"

        written = wintypes.DWORD(0)
        k32.WriteFile(hpipe, resp, len(resp), ctypes.byref(written), None)
        k32.FlushFileBuffers(hpipe)
