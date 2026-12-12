"""OS-specific workstation lock, multi-monitor enumeration, sleep control, startup, and chimes."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
import platform
import subprocess
import sys
import threading

OS = platform.system()

if OS == "Windows":
    import winreg
    import winsound

_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001
_ES_DISPLAY_REQUIRED = 0x00000002
_DESKTOP_SWITCHDESKTOP = 0x0100
_RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
_STARTUP_VAL_NAME = "FaceGuardBiometricLock"


@dataclass(frozen=True)
class MonitorRect:
    """Display monitor bounds in virtual desktop coordinates."""

    x: int
    y: int
    width: int
    height: int
    is_primary: bool = False


def get_monitor_rects() -> list[MonitorRect]:
    """Return bounds for all active displays (Windows multi-monitor aware)."""
    if OS != "Windows":
        return []

    monitors: list[MonitorRect] = []
    try:
        user32 = ctypes.windll.user32

        class MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD),
            ]

        MonitorEnumProc = ctypes.WINFUNCTYPE(
            wintypes.BOOL,
            wintypes.HMONITOR,
            wintypes.HDC,
            ctypes.POINTER(wintypes.RECT),
            wintypes.LPARAM,
        )

        def _cb(hmon, _hdc, _lprc, _lparam):
            info = MONITORINFO()
            info.cbSize = ctypes.sizeof(MONITORINFO)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                r = info.rcMonitor
                monitors.append(
                    MonitorRect(
                        x=int(r.left),
                        y=int(r.top),
                        width=max(1, int(r.right - r.left)),
                        height=max(1, int(r.bottom - r.top)),
                        is_primary=bool(info.dwFlags & 1),
                    )
                )
            return True

        user32.EnumDisplayMonitors(None, None, MonitorEnumProc(_cb), 0)
    except Exception:
        pass

    return monitors


def lock_workstation_native() -> bool:
    """Trigger the native OS workstation lock."""
    try:
        if OS == "Windows":
            return bool(ctypes.windll.user32.LockWorkStation())
        if OS == "Darwin":
            subprocess.run(
                [
                    "/System/Library/CoreServices/Menu Extras/User.menu/Contents/Resources/CGSession",
                    "-suspend",
                ],
                check=False,
            )
            return True
        if OS == "Linux":
            for cmd in (["loginctl", "lock-session"], ["xdg-screensaver", "lock"]):
                try:
                    subprocess.run(cmd, check=True)
                    return True
                except Exception:
                    continue
    except Exception as exc:
        print(f"[FaceGuard] Error locking workstation: {exc}")
    return False


def is_workstation_locked() -> bool:
    """Return True if the Windows session is currently on the lock/Winlogon desktop."""
    if OS != "Windows":
        return False
    try:
        user32 = ctypes.windll.user32
        hdesk = user32.OpenInputDesktop(0, False, _DESKTOP_SWITCHDESKTOP)
        if not hdesk:
            return True
        user32.CloseDesktop(hdesk)
        return False
    except Exception:
        return False


def prevent_sleep(active: bool) -> None:
    """Keep display/system awake while user is actively present (Windows only)."""
    if OS != "Windows":
        return
    try:
        flags = _ES_CONTINUOUS | _ES_SYSTEM_REQUIRED | _ES_DISPLAY_REQUIRED if active else _ES_CONTINUOUS
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
    except Exception:
        pass


def play_chime(sound_type: str = "unlock") -> None:
    """Play brief non-blocking audio feedback."""
    if OS != "Windows":
        return

    def _play() -> None:
        try:
            if sound_type == "unlock":
                winsound.Beep(1000, 70)
                winsound.Beep(1400, 110)
            elif sound_type == "lock":
                winsound.Beep(650, 90)
            elif sound_type == "intruder":
                winsound.Beep(450, 150)
                winsound.Beep(350, 200)
            elif sound_type == "error":
                winsound.Beep(350, 180)
        except Exception:
            pass

    threading.Thread(target=_play, daemon=True).start()


def is_windows_startup_enabled() -> bool:
    """Check whether FaceGuard is registered in HKCU Run for Windows login."""
    if OS != "Windows":
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            winreg.QueryValueEx(key, _STARTUP_VAL_NAME)
            return True
    except OSError:
        return False


def set_windows_startup(enabled: bool, entry_script: Path | None = None) -> bool:
    """Register or remove FaceGuard from Windows user startup (HKCU Run)."""
    if OS != "Windows":
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                if getattr(sys, "frozen", False):
                    cmd = f'"{sys.executable}"'
                else:
                    script = entry_script or (Path(__file__).resolve().parent.parent / "face_screen_lock_v3.py")
                    pythonw = Path(sys.executable).with_name("pythonw.exe")
                    exe = pythonw if pythonw.exists() else Path(sys.executable)
                    cmd = f'"{exe}" "{script}"'
                winreg.SetValueEx(key, _STARTUP_VAL_NAME, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, _STARTUP_VAL_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError as exc:
        print(f"[FaceGuard] Startup registration error: {exc}")
        return False
