"""HTML-based fullscreen biometric lock shield controller (Edge/Chrome kiosk with isolated profile)."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import webbrowser

from .config import COLORS
from .platform_utils import OS, get_monitor_rects


def find_chromium_browser() -> str | None:
    """Locate Microsoft Edge or Google Chrome executable for App / Kiosk HTML windows."""
    if OS == "Windows":
        candidates = [
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        ]
        for path in candidates:
            if os.path.exists(path):
                return path
        for name in ("msedge", "chrome"):
            found = shutil.which(name)
            if found:
                return found
    elif OS == "Darwin":
        for path in (
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        ):
            if os.path.exists(path):
                return path
    else:
        for name in ("microsoft-edge", "google-chrome", "chromium", "chromium-browser"):
            found = shutil.which(name)
            if found:
                return found
    return None


class BiometricLockShield:
    """
    Manages the HTML Biometric Lock Screen (`lock.html`) state and fullscreen kiosk window.
    No Python GUI toolkit (Tkinter/CustomTkinter) is used.
    """

    def __init__(self, base_url_provider=None) -> None:
        self._base_url_provider = base_url_provider
        self._lock = threading.RLock()
        self.is_locked = False
        self.is_intruder_lock = False
        self.status_text = "LOOK AT CAMERA TO UNLOCK"
        self.status_color = COLORS["accent"]
        self.verified = False
        self._procs: list[subprocess.Popen] = []
        self._kiosk_dir = Path(tempfile.gettempdir()) / "faceguard_kiosk_profile"

    def get_state(self) -> dict:
        with self._lock:
            return {
                "is_locked": self.is_locked,
                "is_intruder": self.is_intruder_lock,
                "status_text": self.status_text,
                "status_color": self.status_color,
                "verified": self.verified,
            }

    def show(self, is_intruder: bool = False, reason: str = "LOOK AT CAMERA TO UNLOCK") -> None:
        with self._lock:
            already_locked = self.is_locked
            self.is_locked = True
            self.is_intruder_lock = is_intruder
            self.verified = False
            self.status_text = "ANOTHER PERSON LOOKING AT SCREEN" if is_intruder else reason
            self.status_color = COLORS["critical"] if is_intruder else COLORS["accent"]

        if already_locked:
            return

        base_url = self._base_url_provider() if callable(self._base_url_provider) else None
        if not base_url:
            return

        lock_url = f"{base_url}/lock.html"
        browser = find_chromium_browser()
        if browser:
            try:
                monitors = get_monitor_rects()
                targets = monitors if monitors else [None]
                launched: list[subprocess.Popen] = []
                for idx, mon in enumerate(targets):
                    prof_dir = Path(f"{self._kiosk_dir}_{idx}")
                    prof_dir.mkdir(parents=True, exist_ok=True)
                    args = [
                        browser,
                        f"--user-data-dir={prof_dir}",
                        "--no-first-run",
                        "--no-default-browser-check",
                        "--kiosk",
                    ]
                    if "msedge" in browser.lower():
                        args.append("--edge-kiosk-type=fullscreen")
                    if mon is not None:
                        args.append(f"--window-position={mon.x},{mon.y}")
                        args.append(f"--window-size={mon.width},{mon.height}")
                    args.append(lock_url)
                    launched.append(
                        subprocess.Popen(
                            args,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                    )
                with self._lock:
                    self._procs.extend(launched)
                return
            except Exception as exc:
                print(f"[FaceGuard] Failed to launch HTML kiosk lock: {exc}")

        try:
            webbrowser.open(lock_url, new=1)
        except Exception:
            pass

    def update_scan_status(self, text: str, color: str, verified: bool = False) -> None:
        with self._lock:
            if not self.is_locked:
                return
            self.status_text = text
            self.status_color = color
            self.verified = verified

    def hide(self) -> None:
        with self._lock:
            self.is_locked = False
            self.is_intruder_lock = False
            self.verified = False
            procs = list(self._procs)
            self._procs.clear()

        for proc in procs:
            try:
                if OS == "Windows":
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
                else:
                    proc.terminate()
            except Exception:
                pass
