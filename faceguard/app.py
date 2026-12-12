"""Headless FaceGuard v3 controller serving the HTML/CSS/JS dashboard, MJPEG stream, and tray."""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import webbrowser

if __package__ in (None, ""):
    _project_root = Path(__file__).resolve().parent.parent
    if str(_project_root) not in sys.path:
        sys.path.insert(0, str(_project_root))
    __package__ = "faceguard"

if __name__ == "__main__" and os.environ.get("_FACEGUARD_VENV_BOOTSTRAPPED") != "1":
    _project_root = Path(__file__).resolve().parent.parent
    _venv_dir = _project_root / ".venv"
    _venv_python = _venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if _venv_python.exists() and Path(sys.prefix).resolve() != _venv_dir.resolve():
        _env = dict(os.environ, _FACEGUARD_VENV_BOOTSTRAPPED="1")
        _res = subprocess.run([str(_venv_python), str(Path(__file__).resolve()), *sys.argv[1:]], env=_env)
        sys.exit(_res.returncode)

import cv2
import numpy as np
from PIL import Image, ImageDraw
import pystray
from pystray import MenuItem as item

from . import APP_NAME, VERSION
from .config import (
    COLORS,
    INTRUDER_DIR,
    LOGS_DIR,
    is_valid_pin,
    load_config,
    sanitize_config,
    save_config,
    set_pin_in_config,
    verify_pin_in_config,
)
from .engine import FaceEngine, assess_face_quality, normalize_face_crop
from .eye_tracker import classify_head_pose
from .logon_pipe import (
    LogonPipeServer,
    get_credential_provider_status,
    get_windows_vault_status,
    is_pipe_available,
    launch_windows_vault_linker,
)
from .platform_utils import (
    OS,
    is_windows_startup_enabled,
    is_workstation_locked,
    lock_workstation_native,
    play_chime,
    prevent_sleep,
    set_windows_startup,
)
from .profiles import ANGLE_STAGES, ProfileStore
from .shield import BiometricLockShield, find_chromium_browser
from .state import SecurityStateMachine
from .web_server import FaceGuardHTTPServer

_SECRET_KEYS = {"security_pin", "security_pin_hash", "security_pin_salt"}

_ANGLE_HINTS = {
    "center": "Look straight at the camera",
    "left": "Look LEFT (turn head slightly left)",
    "right": "Look RIGHT (turn head slightly right)",
    "up": "Look UP (tilt chin slightly up)",
    "down": "Look DOWN (tilt chin slightly down)",
}


class FaceGuardApp:
    """FaceGuard v3 service controller with HTML/CSS/JS UI and system tray integration."""

    def __init__(self, port: int = 8765) -> None:
        self.config = load_config()
        self.profile_store = ProfileStore()
        self.engine = FaceEngine(
            sensitivity=self.config.get("sensitivity", 0.5),
            match_threshold=self.config.get("match_threshold", 85.0),
            enhance_low_light=self.config.get("enhance_low_light", True),
            eye_tracking=self.config.get("eye_tracking", True),
        )
        if not self.profile_store.is_first_run() and not self.engine.is_trained:
            imgs, lbls = self.profile_store.collect_training_dataset()
            self.engine.retrain_from_dataset(imgs, lbls)
        self.state_machine = SecurityStateMachine(now=time.monotonic())

        self.monitoring = False
        self.stop_event = threading.Event()
        self.tray_icon: pystray.Icon | None = None
        self.httpd: FaceGuardHTTPServer | None = None
        self.base_url: str = ""
        self._preferred_port = port
        self._dashboard_proc: subprocess.Popen | None = None
        self._dashboard_profile_dir = Path(tempfile.gettempdir()) / "faceguard_dashboard_profile"

        self._state_lock = threading.RLock()
        self.status_text = "SYSTEM READY"
        self.status_color = COLORS["text_dim"]
        self._last_brightness = 0.0
        self._last_lighting_mode = "--"
        self._last_fps = 0.0
        self._last_match_score: float | None = None
        self._last_matched_user: str | None = None
        self._pipe_auth_streak = 0
        self._last_pipe_auth: tuple[float, ...] | None = None
        self.api_token: str = secrets.token_urlsafe(32)
        self._pin_fail_count: int = 0
        self._pin_lockout_until: float = 0.0
        self._last_eye_state: dict[str, Any] = {
            "detected": False,
            "gaze": "--",
            "ear": 0.0,
            "blinks": 0,
            "looking_at_screen": True,
        }

        self._latest_frame_lock = threading.Lock()
        self._latest_frame: np.ndarray | None = None
        self._preview_jpeg: bytes | None = None
        self._preview_seq = 0
        self._preview_cond = threading.Condition()
        self._last_preview_ts = 0.0
        self._last_intruder_log_ts = 0.0

        # Multi-angle user registration state handled inside the single detection loop
        self._enroll_lock = threading.Lock()
        self._enrolling = False
        self._enroll_training = False
        self._enroll_append = False
        self._enroll_name = "Owner"
        self._enroll_profile_id: str | None = None
        self._enroll_pin: str | None = None
        self._enroll_windows_account: str | None = None
        self._enroll_stages: list[str] = list(ANGLE_STAGES)
        self._enroll_stage_idx = 0
        self._enroll_per_stage = 7
        self._enroll_stage_samples: list[np.ndarray] = []
        self._enroll_all_samples: list[np.ndarray] = []
        self._enroll_completed_angles: list[str] = []
        self._enroll_avatar_bgr: np.ndarray | None = None
        self._enroll_started_at = 0.0
        self._enroll_stage_started_at = 0.0
        self._enroll_last_capture_at = 0.0
        self._enroll_detected_pose = "center"
        self._enroll_base_yaw = 0.0
        self._enroll_base_pitch = 0.05
        self._enroll_base_samples: list[tuple[float, float]] = []
        self._enroll_hint = _ANGLE_HINTS["center"]
        self._enroll_error = ""

        self.shield = BiometricLockShield(base_url_provider=lambda: self.base_url)
        self.logon_pipe = LogonPipeServer(verify_callback=self.verify_for_logon_pipe)

        self._profiles_mtime: float = self._get_profiles_mtime()
        self._is_logon_service: bool = False
        self._paused_for_os_lock: bool = False
        self._pipe_last_request_ts: float = 0.0
        self._pipe_verify_timeout: float = 2.8
        self._logon_cam_lock = threading.Lock()

        self._cached_cameras: list[int] = [int(self.config.get("camera_index", 0))]
        self._probe_cameras_async()

        self._det_thread = threading.Thread(target=self.detection_loop, daemon=True)
        self._det_thread.start()

    def start_server(self) -> str:
        """Start the local HTTP + MJPEG server for the HTML frontend."""
        if self.httpd is not None:
            return self.base_url
        try:
            self.httpd = FaceGuardHTTPServer(("127.0.0.1", self._preferred_port), self)
        except OSError:
            self.httpd = FaceGuardHTTPServer(("127.0.0.1", 0), self)
        actual_port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{actual_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        if not is_pipe_available():
            self.logon_pipe.start()
        return self.base_url

    def _close_dashboard_window(self) -> None:
        proc = self._dashboard_proc
        self._dashboard_proc = None
        if proc is not None:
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

    def open_dashboard(self) -> None:
        """Open the HTML dashboard in an isolated Edge/Chrome App Mode window."""
        url = self.start_server()
        browser = find_chromium_browser()
        opened = False
        if browser:
            try:
                self._close_dashboard_window()
                self._dashboard_profile_dir.mkdir(parents=True, exist_ok=True)
                self._dashboard_proc = subprocess.Popen(
                    [
                        browser,
                        f"--user-data-dir={self._dashboard_profile_dir}",
                        "--no-first-run",
                        "--no-default-browser-check",
                        f"--app={url}",
                        "--window-size=1120,740",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                opened = True
            except Exception:
                pass
        if not opened:
            webbrowser.open(url, new=1)

        if self.profile_store.is_first_run():
            if not self.monitoring:
                self.start_monitoring()
        elif self.config.get("face_unlock_on_open", True) and not self.state_machine.locked_state:
            time.sleep(0.25)
            self.trigger_face_unlock_on_open("WINDOW OPENED — LOOK AT CAMERA TO UNLOCK")

    def _set_status(self, text: str, color: str) -> None:
        with self._state_lock:
            self.status_text = text
            self.status_color = color

    def _public_config(self) -> dict[str, Any]:
        return {k: v for k, v in self.config.items() if k not in _SECRET_KEYS}

    def _enrollment_status_locked(self) -> dict[str, Any]:
        total_target = max(1, len(self._enroll_stages) * self._enroll_per_stage)
        total_done = len(self._enroll_all_samples)
        cur_stage = (
            self._enroll_stages[self._enroll_stage_idx]
            if self._enroll_stage_idx < len(self._enroll_stages)
            else "done"
        )
        return {
            "active": self._enrolling,
            "name": self._enroll_name,
            "stage_index": self._enroll_stage_idx,
            "current_stage": cur_stage,
            "stages": list(self._enroll_stages),
            "stage_samples": len(self._enroll_stage_samples),
            "stage_target": self._enroll_per_stage,
            "completed_angles": list(self._enroll_completed_angles),
            "detected_pose": self._enroll_detected_pose,
            "progress_pct": min(100, int((total_done / total_target) * 100)),
            "hint": self._enroll_hint,
            "error": self._enroll_error,
        }

    def get_status_payload(self) -> dict[str, Any]:
        with self._state_lock, self._enroll_lock:
            res_w, res_h = self.engine.actual_resolution
            return {
                "app": APP_NAME,
                "version": VERSION,
                "shutting_down": self.stop_event.is_set(),
                "first_run": self.profile_store.is_first_run(),
                "profiles_count": len(self.profile_store.list_profiles()),
                "matched_user": self._last_matched_user,
                "monitoring": self.monitoring,
                "enrolling": self._enrolling,
                "enrollment": self._enrollment_status_locked(),
                "is_trained": self.engine.is_trained,
                "locked": self.state_machine.locked_state,
                "shield_active": self.shield.is_locked,
                "lock_status": self.shield.get_state(),
                "status_text": self.status_text,
                "status_color": self.status_color,
                "resolution": f"{res_w}x{res_h}" if (res_w > 0 and res_h > 0) else "--",
                "fps": self._last_fps,
                "lighting_mode": self._last_lighting_mode,
                "brightness": self._last_brightness,
                "match_score": self._last_match_score,
                "recognition_backend": self.engine.recognition_backend,
                "eye_tracking": dict(self._last_eye_state),
                "credential_provider": {
                    **get_credential_provider_status(),
                    "pipe_active": self.logon_pipe.is_running,
                    "vault": get_windows_vault_status(),
                },
                "windows_startup": is_windows_startup_enabled(),
                "is_windows": OS == "Windows",
                "config": self._public_config(),
            }

    def get_preview_jpeg(self, last_seq: int) -> tuple[bytes | None, int]:
        with self._preview_cond:
            if self._preview_seq == last_seq or self._preview_jpeg is None:
                self._preview_cond.wait(timeout=0.2)
            if self._preview_seq == last_seq or self._preview_jpeg is None:
                return None, last_seq
            return self._preview_jpeg, self._preview_seq

    def _probe_cameras_async(self) -> None:
        def _worker() -> None:
            cams = self.engine.list_available_cameras(max_index=3)
            cur = int(self.config.get("camera_index", 0))
            if cur not in cams:
                cams = sorted(set(cams + [cur]))
            with self._state_lock:
                self._cached_cameras = cams

        threading.Thread(target=_worker, daemon=True).start()

    def get_available_cameras(self) -> list[int]:
        with self._state_lock:
            return list(self._cached_cameras)

    def get_recent_events(self, limit: int = 12) -> list[str]:
        log_path = LOGS_DIR / "security_events.log"
        if not log_path.exists():
            return []
        try:
            lines = log_path.read_text(encoding="utf-8").splitlines()
            return list(reversed(lines[-limit:]))
        except Exception:
            return []

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Update sanitized settings from the HTML UI and reconfigure engine live."""
        with self._state_lock:
            old_cam = self.config.get("camera_index")
            old_dim = (self.config.get("capture_width"), self.config.get("capture_height"))
            old_sens = self.config.get("sensitivity")

            safe_patch = {k: v for k, v in patch.items() if k not in _SECRET_KEYS}
            merged = sanitize_config({**self.config, **safe_patch})
            self.config = merged
            save_config(self.config)

            self.engine.match_threshold = float(self.config["match_threshold"])
            self.engine.enhance_low_light = bool(self.config["enhance_low_light"])
            self.engine.eye_tracking_enabled = bool(self.config["eye_tracking"])
            if self.config["sensitivity"] != old_sens:
                self.engine.reconfigure(self.config["sensitivity"])

            needs_restart = self.monitoring and (
                self.config.get("camera_index") != old_cam
                or (self.config.get("capture_width"), self.config.get("capture_height")) != old_dim
            )

        if needs_restart:
            self.stop_monitoring()
            self.start_monitoring()

        return self._public_config()

    def _get_profiles_mtime(self) -> float:
        try:
            return self.profile_store.index_path.stat().st_mtime
        except OSError:
            return 0.0

    def _reload_profiles_if_needed(self) -> None:
        mtime = self._get_profiles_mtime()
        if mtime != self._profiles_mtime:
            self.profile_store.load()
            imgs, lbls = self.profile_store.collect_training_dataset()
            self.engine.retrain_from_dataset(imgs, lbls)
            self._profiles_mtime = mtime

    def _log_logon_service(self, message: str) -> None:
        try:
            LOGS_DIR.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with open(LOGS_DIR / "logon_service.log", "a", encoding="utf-8") as f:
                f.write(f"[{stamp}] {message}\n")
        except Exception:
            pass

    def _start_camera_capture(self) -> tuple[bool, str]:
        with self._state_lock:
            cam_idx = int(self.config.get("camera_index", 0))
            cap_w = int(self.config.get("capture_width", 1280))
            cap_h = int(self.config.get("capture_height", 720))
            cap_fps = int(self.config.get("capture_fps", 30))

        if not self.engine.start(cam_idx, width=cap_w, height=cap_h, fps=cap_fps):
            err = (self.engine.last_error or "CAMERA UNAVAILABLE").upper()
            return False, err
        return True, "OK"

    def start_monitoring(self) -> tuple[bool, str]:
        with self._state_lock:
            if self.monitoring:
                return True, "Already monitoring"

        ok, msg = self._start_camera_capture()
        if not ok:
            play_chime("error")
            self._set_status(f"❌ {msg}", COLORS["critical"])
            return False, msg

        with self._state_lock:
            self._paused_for_os_lock = False
            self.monitoring = True
            self.state_machine.reset_for_monitoring(time.monotonic())
        self._set_status("🛡️ MONITORING ACTIVE", COLORS["accent"])
        return True, "Monitoring started"

    def stop_monitoring(self) -> None:
        with self._state_lock:
            self.monitoring = False
            self._paused_for_os_lock = False
            self._pipe_auth_streak = 0
            self._last_pipe_auth = None
        with self._enroll_lock:
            self._enrolling = False
            self._enroll_stage_samples = []
            self._enroll_all_samples = []
        self.engine.stop()
        prevent_sleep(False)
        with self._preview_cond:
            self._preview_jpeg = None
            self._preview_cond.notify_all()
        self._set_status("SYSTEM INACTIVE", COLORS["text_dim"])

    def enroll_face(
        self,
        name: str = "Owner",
        profile_id: str | None = None,
        pin: str | None = None,
        append: bool = False,
        stages: list[str] | None = None,
        windows_account: str | None = None,
    ) -> tuple[bool, str]:
        """Start guided multi-angle biometric registration for a user profile."""
        clean_pin = pin.strip() if isinstance(pin, str) and pin.strip() else None
        if clean_pin is not None and not is_valid_pin(clean_pin):
            return False, "PIN must be 4-12 numeric digits"

        chosen_stages = [str(s).strip().lower() for s in stages] if stages else list(ANGLE_STAGES)
        chosen_stages = [s for s in chosen_stages if s in ANGLE_STAGES]
        if not chosen_stages:
            chosen_stages = list(ANGLE_STAGES)

        with self._enroll_lock:
            if self._enrolling:
                return False, "Registration already in progress"
            if not self.monitoring:
                ok, msg = self.start_monitoring()
                if not ok:
                    return False, msg
            self.shield.hide()
            self.state_machine.mark_unlocked(time.monotonic())

            self._enrolling = True
            self._enroll_training = False
            self._enroll_append = bool(append)
            self._enroll_name = (name or "Owner").strip()[:40] or "Owner"
            self._enroll_profile_id = profile_id
            self._enroll_pin = clean_pin
            self._enroll_windows_account = windows_account.strip()[:80] if isinstance(windows_account, str) else None
            self._enroll_stages = chosen_stages
            self._enroll_stage_idx = 0
            self._enroll_per_stage = 10 if len(chosen_stages) == 1 else (4 if append else 7)
            self._enroll_stage_samples = []
            self._enroll_all_samples = []
            self._enroll_completed_angles = []
            self._enroll_avatar_bgr = None
            now = time.monotonic()
            self._enroll_started_at = now
            self._enroll_stage_started_at = now
            self._enroll_last_capture_at = 0.0
            self._enroll_detected_pose = chosen_stages[0]
            self._enroll_base_yaw = 0.0
            self._enroll_base_pitch = 0.05
            self._enroll_base_samples = []
            self._enroll_hint = _ANGLE_HINTS[chosen_stages[0]]
            self._enroll_error = ""

        self._set_status(f"REGISTERING {self._enroll_name.upper()} — {chosen_stages[0].upper()}", COLORS["warn"])
        return True, self._enroll_hint

    def cancel_enrollment(self) -> None:
        with self._enroll_lock:
            self._enrolling = False
            self._enroll_stage_samples = []
            self._enroll_all_samples = []
            self._enroll_error = ""
        self._set_status("REGISTRATION CANCELLED", COLORS["text_dim"])

    def toggle_profile_active(self, profile_id: str, active: bool) -> bool:
        if not self.profile_store.set_active(profile_id, active):
            return False
        imgs, lbls = self.profile_store.collect_training_dataset()
        self.engine.retrain_from_dataset(imgs, lbls)
        return True

    def set_profile_windows_account(self, profile_id: str, windows_account: str) -> bool:
        return self.profile_store.set_windows_account(profile_id, windows_account)

    def trigger_windows_vault_linker(self) -> tuple[bool, str]:
        return launch_windows_vault_linker()

    def delete_profile(self, profile_id: str) -> bool:
        if not self.profile_store.delete_profile(profile_id):
            return False
        imgs, lbls = self.profile_store.collect_training_dataset()
        self.engine.retrain_from_dataset(imgs, lbls)
        return True

    def _process_enrollment_frame(self, result, now: float) -> None:
        with self._enroll_lock:
            if not self._enrolling or self._enroll_training:
                return

            if now - self._enroll_started_at > 75.0:
                self._enrolling = False
                self._enroll_stage_samples = []
                self._enroll_all_samples = []
                self._enroll_error = "Registration timed out — ensure good lighting and try again."
                play_chime("error")
                self._set_status("❌ REGISTRATION TIMED OUT", COLORS["critical"])
                return

            if self._enroll_stage_idx >= len(self._enroll_stages):
                return

            target_angle = self._enroll_stages[self._enroll_stage_idx]
            em = result.eye_metrics
            if em is not None and em.detected:
                if target_angle == "center" and (em.head_yaw != 0.0 or em.head_pitch != 0.0):
                    self._enroll_base_samples.append((em.head_yaw, em.head_pitch))
                    self._enroll_base_yaw = sum(p[0] for p in self._enroll_base_samples) / len(self._enroll_base_samples)
                    self._enroll_base_pitch = sum(p[1] for p in self._enroll_base_samples) / len(self._enroll_base_samples)
                if em.head_yaw == 0.0 and em.head_pitch == 0.0 and em.head_pose != "center":
                    detected_pose = em.head_pose
                else:
                    detected_pose = classify_head_pose(
                        em.head_yaw,
                        em.head_pitch,
                        self._enroll_base_yaw,
                        self._enroll_base_pitch,
                    )
            else:
                detected_pose = target_angle
            self._enroll_detected_pose = detected_pose
            stage_elapsed = now - self._enroll_stage_started_at

            if (
                result.camera_ok
                and result.frame is not None
                and result.num_faces == 1
                and (now - self._enroll_last_capture_at) >= 0.09
            ):
                bx, by, bw, bh = result.boxes[0]
                gray = cv2.cvtColor(result.frame, cv2.COLOR_BGR2GRAY)
                crop = gray[by : by + bh, bx : bx + bw]
                is_good, quality_msg, _sharp, _bright = assess_face_quality(crop)

                pose_matches = (detected_pose == target_angle) or (stage_elapsed >= 4.0)
                if not is_good:
                    self._enroll_hint = f"{_ANGLE_HINTS[target_angle]} ({quality_msg})"
                elif not pose_matches:
                    self._enroll_hint = f"{_ANGLE_HINTS[target_angle]} (detected: {detected_pose.upper()})"
                else:
                    sample_crop = (
                        result.aligned_crops[0].copy()
                        if result.aligned_crops
                        else normalize_face_crop(crop)
                    )
                    self._enroll_stage_samples.append(sample_crop)
                    self._enroll_all_samples.append(sample_crop)
                    self._enroll_last_capture_at = now
                    self._enroll_hint = f"Capturing {target_angle.upper()} ({len(self._enroll_stage_samples)}/{self._enroll_per_stage})..."

                    if target_angle == "center" and self._enroll_avatar_bgr is None:
                        self._enroll_avatar_bgr = result.frame[by : by + bh, bx : bx + bw].copy()

                    if len(self._enroll_stage_samples) >= self._enroll_per_stage:
                        self._enroll_completed_angles.append(target_angle)
                        self._enroll_stage_idx += 1
                        self._enroll_stage_samples = []
                        self._enroll_stage_started_at = now
                        if self._enroll_stage_idx < len(self._enroll_stages):
                            next_angle = self._enroll_stages[self._enroll_stage_idx]
                            self._enroll_hint = _ANGLE_HINTS[next_angle]
                            play_chime("lock")
                            self._set_status(
                                f"REGISTERING {self._enroll_name.upper()} — {next_angle.upper()}",
                                COLORS["warn"],
                            )
            elif result.num_faces > 1:
                self._enroll_hint = "Multiple faces detected — only one person should be in frame"
            elif result.num_faces == 0:
                self._enroll_hint = f"No face in frame — {_ANGLE_HINTS[target_angle]}"

            if self._enroll_stage_idx >= len(self._enroll_stages):
                samples = list(self._enroll_all_samples)
                angles = list(self._enroll_completed_angles)
                name = self._enroll_name
                pid = self._enroll_profile_id
                pin = self._enroll_pin
                win_acct = self._enroll_windows_account
                append_mode = self._enroll_append
                avatar = None if self._enroll_avatar_bgr is None else self._enroll_avatar_bgr.copy()

                self._enroll_training = True
                self._enroll_hint = "Saving profile & training biometric model..."
                threading.Thread(
                    target=self._train_enrolled_samples,
                    args=(name, pid, pin, samples, angles, avatar, append_mode, win_acct),
                    daemon=True,
                ).start()

    def _train_enrolled_samples(
        self,
        name: str,
        profile_id: str | None,
        pin: str | None,
        samples: list[np.ndarray],
        angles: list[str],
        avatar_bgr: np.ndarray | None,
        append: bool,
        windows_account: str | None = None,
    ) -> None:
        try:
            if len(samples) < 10:
                play_chime("error")
                self._set_status("❌ REGISTRATION FAILED — TOO FEW SAMPLES", COLORS["critical"])
                return

            prof = self.profile_store.save_profile_samples(
                name=name,
                normalized_crops=samples,
                angles=angles,
                avatar_bgr=avatar_bgr,
                profile_id=profile_id,
                append=append,
                windows_account=windows_account,
            )
            imgs, lbls = self.profile_store.collect_training_dataset()
            ok = self.engine.retrain_from_dataset(imgs, lbls)
            if ok:
                if pin:
                    with self._state_lock:
                        set_pin_in_config(self.config, pin)
                        save_config(self.config)
                self.state_machine.reset_for_monitoring(time.monotonic())
                play_chime("unlock")
                self._set_status(f"✅ PROFILE '{prof.name.upper()}' REGISTERED (ALL ANGLES)!", COLORS["emerald"])
            else:
                play_chime("error")
                self._set_status("❌ PROFILE TRAINING FAILED — TRY AGAIN", COLORS["critical"])
        finally:
            with self._enroll_lock:
                self._enrolling = False
                self._enroll_training = False
                self._enroll_stage_samples = []
                self._enroll_all_samples = []

    def update_pin(self, raw_pin: str) -> tuple[bool, str]:
        cleaned = raw_pin.strip()
        if not is_valid_pin(cleaned):
            play_chime("error")
            return False, "PIN must be 4-12 numeric digits"
        with self._state_lock:
            set_pin_in_config(self.config, cleaned)
            save_config(self.config)
        play_chime("unlock")
        self._set_status("✅ SECURITY PIN UPDATED", COLORS["accent"])
        return True, "Security PIN updated"

    def verify_pin(self, entered_pin: str) -> bool:
        with self._state_lock:
            ok = verify_pin_in_config(self.config, entered_pin)
            override_secs = int(self.config.get("override_duration", 60))
        if ok:
            self.state_machine.activate_override(override_secs, now=time.monotonic())
            print(f"[FaceGuard] Manual PIN Override approved. Collaborator mode active for {override_secs}s.")
        return ok

    def unlock_with_pin_status(self, entered_pin: str) -> tuple[bool, str, int]:
        now = time.monotonic()
        with self._state_lock:
            if now < self._pin_lockout_until:
                rem = max(1, int(round(self._pin_lockout_until - now)))
                return False, f"Too many wrong PIN attempts. Wait {rem}s.", rem

        if self.verify_pin(entered_pin):
            with self._state_lock:
                self._pin_fail_count = 0
                self._pin_lockout_until = 0.0
            self.shield.hide()
            self.handle_shield_unlocked()
            return True, "OK", 0

        play_chime("error")
        with self._state_lock:
            self._pin_fail_count += 1
            if self._pin_fail_count >= 5:
                self._pin_fail_count = 0
                self._pin_lockout_until = now + 30.0
                return False, "Too many failed attempts. Locked for 30s.", 30
            left = 5 - self._pin_fail_count
            return False, f"Incorrect PIN ({left} attempts left)", 0

    def unlock_with_pin(self, entered_pin: str) -> bool:
        ok, _msg, _lockout = self.unlock_with_pin_status(entered_pin)
        return ok

    def handle_shield_unlocked(self) -> None:
        now = time.monotonic()
        self.state_machine.mark_unlocked(now)
        play_chime("unlock")
        if now < self.state_machine.intruder_override_until:
            rem = int(self.state_machine.intruder_override_until - now)
            self._set_status(f"🤝 COLLABORATOR OVERRIDE ACTIVE ({rem}s)", COLORS["warn"])
        else:
            self._set_status("🛡️ SYSTEM SECURE & UNLOCKED", COLORS["emerald"])

    def set_startup_enabled(self, enabled: bool) -> tuple[bool, str]:
        if set_windows_startup(enabled):
            return True, "Startup setting updated"
        return False, "Failed to update Windows startup"

    @staticmethod
    def _windows_user_matches(bound_account: str, target_windows_user: str) -> bool:
        bound = bound_account.strip().lower()
        if not bound:
            return True
        target = target_windows_user.strip().lower()
        if not target:
            return True
        bound_short = bound.split("\\")[-1].split("@")[0]
        target_short = target.split("\\")[-1].split("@")[0]
        return bound == target or bound_short == target_short or bound == target.split("\\")[-1]

    def verify_for_logon_pipe(self, windows_username: str = "") -> str | None:
        """Called by Windows LogonUI Named Pipe client to verify face for Win+L / Logon."""
        self._reload_profiles_if_needed()
        if not self.engine.is_trained or self.stop_event.is_set():
            if self._is_logon_service:
                self._log_logon_service(f"VERIFY({windows_username}): skipped — no trained face profile.")
            return None

        started_temporarily = False
        with self._logon_cam_lock:
            self._pipe_last_request_ts = time.monotonic()
            if not self.monitoring:
                with self._state_lock:
                    self._pipe_auth_streak = 0
                    self._last_pipe_auth = None
                opened = False
                last_err = ""
                for attempt in range(4):
                    if self.stop_event.is_set():
                        break
                    ok, err = self._start_camera_capture()
                    if ok:
                        with self._state_lock:
                            self.monitoring = True
                            self.state_machine.reset_for_monitoring(time.monotonic())
                        opened = True
                        started_temporarily = True
                        break
                    last_err = err
                    if attempt < 3:
                        time.sleep(0.35)
                if not opened:
                    if self._is_logon_service:
                        self._log_logon_service(f"VERIFY({windows_username}): failed to open camera ({last_err}).")
                    return None
                if self._is_logon_service:
                    self._log_logon_service(f"VERIFY({windows_username}): camera opened for lock-screen verification.")

        try:
            deadline = time.monotonic() + float(self._pipe_verify_timeout)
            while time.monotonic() < deadline and not self.stop_event.is_set():
                self._pipe_last_request_ts = time.monotonic()
                with self._state_lock:
                    auth = self._last_pipe_auth
                if auth is not None and (time.monotonic() - auth[0]) <= 1.5:
                    matched_user = str(auth[1])
                    bound_win = str(auth[2]) if len(auth) > 2 else ""
                    if not self._windows_user_matches(bound_win, windows_username):
                        time.sleep(0.04)
                        continue
                    if self._is_logon_service:
                        self._log_logon_service(f"VERIFY({windows_username}): OK -> {matched_user}")
                        self.stop_monitoring()
                    return matched_user
                time.sleep(0.04)
            return None
        finally:
            if started_temporarily and not self._is_logon_service:
                self.stop_monitoring()

    def trigger_face_unlock_on_open(self, reason: str = "WINDOW OPENED — LOOK AT CAMERA TO UNLOCK") -> bool:
        """Lock behind the biometric shield and verify the user's face to unlock the PC."""
        if self.state_machine.locked_state:
            return True
        with self._enroll_lock:
            if self._enrolling:
                return False
        if not self.monitoring:
            ok, _ = self.start_monitoring()
            if not ok:
                return False

        prevent_sleep(False)
        self.engine.reset_liveness()
        self.state_machine.trigger_manual_lock(time.monotonic(), use_shield=True)
        play_chime("lock")
        self._set_status(f"🔒 {reason}", COLORS["accent"])
        self.shield.show(is_intruder=False, reason=reason)
        return True

    def manual_lock(self) -> None:
        use_shield = self.config.get("lock_mode", "shield") in ("shield", "hybrid")
        self.state_machine.trigger_manual_lock(time.monotonic(), use_shield=use_shield)
        self._apply_lock(reason="MANUAL LOCK TRIGGERED", is_intruder=False)

    def _record_intruder_event(self, reason: str) -> None:
        if not self.config.get("log_intruders", True):
            return
        now = time.monotonic()
        if (now - self._last_intruder_log_ts) < 5.0:
            return
        self._last_intruder_log_ts = now

        with self._latest_frame_lock:
            frame_copy = None if self._latest_frame is None else self._latest_frame.copy()

        def _write_log() -> None:
            try:
                LOGS_DIR.mkdir(parents=True, exist_ok=True)
                stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                file_stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                log_path = LOGS_DIR / "security_events.log"
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write(f"[{stamp}] INTRUDER LOCK: {reason}\n")
                if frame_copy is not None:
                    INTRUDER_DIR.mkdir(parents=True, exist_ok=True)
                    cv2.imwrite(str(INTRUDER_DIR / f"intruder_{file_stamp}.jpg"), frame_copy)
            except Exception as exc:
                print(f"[FaceGuard] Failed to log intruder event: {exc}")

        threading.Thread(target=_write_log, daemon=True).start()

    def _apply_lock(self, reason: str, is_intruder: bool) -> None:
        prevent_sleep(False)
        self.engine.reset_liveness()
        if is_intruder:
            play_chime("intruder")
            self._set_status(f"🚨 {reason}", COLORS["critical"])
            self._record_intruder_event(reason)
        else:
            play_chime("lock")
            self._set_status(f"🔒 {reason}", COLORS["critical"])

        mode = self.config.get("lock_mode", "shield")
        if mode in ("shield", "hybrid"):
            self.shield.show(is_intruder=is_intruder, reason=reason)
        else:
            lock_workstation_native()

    def _apply_escalate_native(self, reason: str) -> None:
        self.shield.hide()
        self._set_status(f"🔒 {reason}", COLORS["critical"])
        lock_workstation_native()

    def _apply_unlock(self) -> None:
        if self.shield.is_locked or self.config.get("lock_mode", "shield") in ("shield", "hybrid"):
            self.shield.update_scan_status("BIOMETRIC VERIFIED — WELCOME BACK!", COLORS["emerald"], verified=True)
            time.sleep(0.35)
            self.shield.hide()
            self.handle_shield_unlocked()
        else:
            self.state_machine.mark_unlocked(time.monotonic())
            self._set_status("🛡️ FACE RECOGNIZED", COLORS["accent"])

    # ── Detection & MJPEG Encoding Loop ──────────────────────────────────────
    def detection_loop(self) -> None:
        prev_mono = time.monotonic()
        prev_wall = time.time()
        last_os_check = prev_mono
        prev_os_locked = is_workstation_locked()

        while not self.stop_event.is_set():
            if not self.monitoring:
                self._paused_for_os_lock = False
                prev_mono = time.monotonic()
                prev_wall = time.time()
                time.sleep(0.06)
                continue

            with self._enroll_lock:
                enrolling = self._enrolling

            now_check = time.monotonic()
            # Release the desktop webcam while Windows is locked so SYSTEM LogonService can use it.
            if not self._is_logon_service and not enrolling:
                if self._paused_for_os_lock:
                    if not is_workstation_locked():
                        self._paused_for_os_lock = False
                        ok, msg = self._start_camera_capture()
                        if not ok:
                            time.sleep(0.30)
                            ok, msg = self._start_camera_capture()
                        prev_os_locked = False
                        last_os_check = now_check
                        prev_mono = now_check
                        prev_wall = time.time()
                        self.state_machine.mark_unlocked(now_check)
                        if ok:
                            self._set_status("🔓 WINDOWS UNLOCKED — MONITORING RESUMED", COLORS["accent"])
                        else:
                            self._set_status(f"⚠️ {msg}", COLORS["warn"])
                        if (
                            self.config.get("lock_mode", "shield") != "native"
                            and not self.profile_store.is_first_run()
                            and self.config.get("face_unlock_on_open", True)
                        ):
                            self.trigger_face_unlock_on_open("SESSION OPENED — LOOK AT CAMERA TO UNLOCK")
                    else:
                        time.sleep(0.30)
                        continue
                elif (now_check - last_os_check) >= 0.35 or self.state_machine.locked_state:
                    last_os_check = now_check
                    if is_workstation_locked():
                        self._paused_for_os_lock = True
                        prev_os_locked = True
                        with self._state_lock:
                            self._pipe_auth_streak = 0
                            self._last_pipe_auth = None
                        self.engine.stop()
                        self._set_status("🔒 WINDOWS LOCKED — CAMERA HANDED TO LOGON SERVICE", COLORS["warn"])
                        time.sleep(0.30)
                        continue

            result = self.engine.get_frame(force_landmarks=enrolling)
            now = time.monotonic()
            wall_now = time.time()

            # Detect PC wake from sleep/hibernation and trigger face verification
            drift = (wall_now - prev_wall) - (now - prev_mono)
            prev_wall = wall_now
            prev_mono = now
            if (
                drift > 15.0
                and not self.profile_store.is_first_run()
                and self.config.get("face_unlock_on_open", True)
                and not self.state_machine.locked_state
            ):
                self.trigger_face_unlock_on_open("PC WOKE UP — LOOK AT CAMERA TO UNLOCK")

            matched_prof = (
                self.profile_store.get_by_label(result.matched_label)
                if result.matched_label is not None
                else None
            )

            with self._state_lock:
                self._last_brightness = result.brightness
                self._last_lighting_mode = result.lighting_mode
                self._last_fps = result.capture_fps
                self._last_matched_user = matched_prof.name if matched_prof else None

                # Track consecutive authorized single-face matches for LogonUI Named Pipe
                live_ok = (not self.config.get("liveness_check", False)) or result.liveness_ok
                if result.camera_ok and result.num_faces == 1 and result.is_authorized and live_ok:
                    self._pipe_auth_streak += 1
                    if self._pipe_auth_streak >= 2:
                        self._last_pipe_auth = (
                            now,
                            matched_prof.name if matched_prof else "User",
                            matched_prof.windows_account if matched_prof else "",
                        )
                else:
                    self._pipe_auth_streak = 0
                self._last_match_score = (
                    result.best_confidence
                    if (self.engine.is_trained and result.num_faces > 0 and result.best_confidence < 999.0)
                    else None
                )
                em = result.eye_metrics
                if em is not None and em.detected:
                    self._last_eye_state = {
                        "detected": True,
                        "gaze": em.gaze_direction,
                        "ear": em.ear,
                        "blinks": em.blink_count,
                        "looking_at_screen": em.looking_at_screen,
                    }
                else:
                    self._last_eye_state = {
                        "detected": False,
                        "gaze": "--",
                        "ear": 0.0,
                        "blinks": em.blink_count if em else 0,
                        "looking_at_screen": True,
                    }

            if result.frame is not None:
                with self._latest_frame_lock:
                    self._latest_frame = result.frame

            with self._enroll_lock:
                enrolling = self._enrolling

            if enrolling:
                self._process_enrollment_frame(result, now)
                self._publish_preview_frame(result, intruder_detected=False, now=now)
                time.sleep(0.03)
                continue

            mode = self.config.get("lock_mode", "shield")
            needs_os_poll = self.state_machine.locked_state and not self.state_machine.shield_lock_active and (
                mode == "native" or (mode == "hybrid" and self.state_machine.escalated_to_native)
            )
            os_locked = is_workstation_locked() if needs_os_poll else False

            # Detect Windows lock-screen -> desktop unlock transition
            if not self._is_logon_service and not self.state_machine.locked_state and (now - last_os_check) >= 0.5:
                last_os_check = now
                cur_os_locked = is_workstation_locked()
                if (
                    prev_os_locked
                    and not cur_os_locked
                    and self.config.get("lock_mode", "shield") != "native"
                    and not self.profile_store.is_first_run()
                    and self.config.get("face_unlock_on_open", True)
                ):
                    prev_os_locked = cur_os_locked
                    self.trigger_face_unlock_on_open("SESSION OPENED — LOOK AT CAMERA TO UNLOCK")
                else:
                    prev_os_locked = cur_os_locked
            elif needs_os_poll:
                prev_os_locked = os_locked

            # On first run (no registered user profile yet), keep preview active without auto-locking
            if self.profile_store.is_first_run():
                self.state_machine.reset_for_monitoring(now)
                self._set_status("👤 FIRST-TIME SETUP — REGISTER YOUR FACE PROFILE", COLORS["warn"])
                self._publish_preview_frame(result, intruder_detected=False, now=now)
                time.sleep(0.045)
                continue

            looking_ok = True if result.eye_metrics is None or not result.eye_metrics.detected else result.eye_metrics.looking_at_screen
            decision = self.state_machine.evaluate(
                num_faces=result.num_faces,
                is_authorized=result.is_authorized,
                camera_ok=result.camera_ok,
                config=self.config,
                now=now,
                os_locked=os_locked,
                liveness_ok=result.liveness_ok,
                looking_at_screen=looking_ok,
            )

            self._dispatch_decision(decision)
            self._publish_preview_frame(result, intruder_detected=decision.intruder_detected, now=now)

            if decision.action == "present" and not self.state_machine.locked_state:
                if not self.config.get("show_preview", True):
                    time.sleep(0.32)
                else:
                    time.sleep(0.22)
            elif decision.action == "present":
                time.sleep(0.045)
            else:
                time.sleep(0.035)

    def _dispatch_decision(self, decision) -> None:
        action = decision.action
        if action == "camera_error":
            prevent_sleep(False)
            self._set_status(f"⚠️ {decision.reason}", COLORS["warn"])
        elif action == "intruder_present":
            self.shield.update_scan_status(decision.reason, COLORS["critical"])
        elif action == "verifying_liveness":
            self.shield.update_scan_status(decision.reason, COLORS["warn"])
        elif action == "verifying":
            self.shield.update_scan_status(
                f"AUTHORIZED USER VERIFYING ({decision.consecutive_matches}/2)...",
                COLORS["accent"],
            )
        elif action == "waiting_face":
            self.shield.update_scan_status("LOOK AT CAMERA TO UNLOCK", COLORS["accent"])
        elif action == "unlock":
            self._apply_unlock()
        elif action == "escalate_native":
            self._apply_escalate_native(decision.reason)
        elif action == "native_unlocked":
            self._set_status("🛡️ SYSTEM UNLOCKED", COLORS["emerald"])
        elif action == "collaborator_override":
            rem = int(decision.remaining)
            self._set_status(f"🤝 COLLABORATOR OVERRIDE ACTIVE ({rem}s)", COLORS["warn"])
        elif action == "lock":
            self._apply_lock(decision.reason, decision.is_intruder)
        elif action == "present":
            prevent_sleep(True)
            who = self._last_matched_user.upper() if self._last_matched_user else "USER"
            self._set_status(f"🛡️ SECURE - {who} PRESENT", COLORS["emerald"])
        elif action == "countdown":
            label = decision.reason or "NO USER"
            self._set_status(f"⚠️ {label} — LOCKING IN {decision.remaining:.1f}s", COLORS["warn"])

    def _publish_preview_frame(self, result, intruder_detected: bool, now: float) -> None:
        if result.frame is None or not self.config.get("show_preview", True):
            return
        if (now - self._last_preview_ts) < 0.04:
            return
        self._last_preview_ts = now

        frame_disp = cv2.flip(result.frame, 1)
        img_h, img_w = frame_disp.shape[:2]
        draw_bgr = (0, 0, 255) if intruder_detected else ((0, 255, 0) if result.is_authorized else (0, 180, 255))
        for (x, y, w, h) in result.boxes:
            mirrored_x = max(0, img_w - x - w)
            cv2.rectangle(frame_disp, (mirrored_x, y), (mirrored_x + w, y + h), draw_bgr, 2)
            who = self._last_matched_user.upper() if self._last_matched_user else "USER"
            tag = "SNOOPER" if intruder_detected else (who if result.is_authorized else "FACE")
            cv2.putText(frame_disp, tag, (mirrored_x, max(20, y - 10)), cv2.FONT_HERSHEY_SIMPLEX, 0.65, draw_bgr, 2)

        em = result.eye_metrics
        if em is not None and em.detected and not intruder_detected:
            eye_bgr = (0, 255, 180) if em.looking_at_screen else (0, 180, 255)
            for rect in (em.left_eye_rect, em.right_eye_rect):
                if rect is not None:
                    rx, ry, rw, rh = rect
                    mx = max(0, img_w - rx - rw)
                    cv2.rectangle(frame_disp, (mx, ry), (mx + rw, ry + rh), eye_bgr, 1)
            for iris in (em.left_iris, em.right_iris):
                if iris is not None:
                    ix, iy = iris
                    mix = max(0, min(img_w - 1, img_w - ix))
                    cv2.circle(frame_disp, (mix, iy), 6, (255, 245, 0), 1)
                    cv2.circle(frame_disp, (mix, iy), 2, (0, 255, 255), -1)
            cv2.putText(
                frame_disp,
                f"GAZE: {em.gaze_direction}  EAR:{em.ear:.2f}",
                (14, 28),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.6,
                eye_bgr,
                2,
            )

        if img_w > 960:
            new_h = max(1, int(round(img_h * (960 / img_w))))
            frame_disp = cv2.resize(frame_disp, (960, new_h), interpolation=cv2.INTER_AREA)

        ok, buf = cv2.imencode(".jpg", frame_disp, [cv2.IMWRITE_JPEG_QUALITY, 84])
        if ok:
            jpg = buf.tobytes()
            with self._preview_cond:
                self._preview_jpeg = jpg
                self._preview_seq += 1
                self._preview_cond.notify_all()

    # ── Tray & Lifecycle ─────────────────────────────────────────────────────
    def _run_tray(self) -> None:
        image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        draw.ellipse((4, 4, 60, 60), fill=COLORS["accent"], outline="white")
        draw.text((22, 24), "FG", fill="black")

        menu = (
            item("Open HTML Dashboard", lambda: self.open_dashboard()),
            item("Lock PC Now", lambda: self.manual_lock()),
            item("Exit", lambda: self.request_shutdown()),
        )
        self.tray_icon = pystray.Icon(APP_NAME, image, f"{APP_NAME} v{VERSION}", menu)
        self.tray_icon.run()

    def request_shutdown(self) -> None:
        already_stopping = self.stop_event.is_set()
        self.stop_event.set()
        self.monitoring = False
        prevent_sleep(False)
        self.shield.hide()
        self.logon_pipe.stop()
        self._close_dashboard_window()
        if not already_stopping and self.httpd:
            # Allow active browser pollers one cycle to observe shutting_down=true
            time.sleep(0.15)
        self.engine.close()
        if self.tray_icon:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
            self.tray_icon = None
        if self.httpd:
            try:
                self.httpd.shutdown()
                self.httpd.server_close()
            except Exception:
                pass
            self.httpd = None

    def run(self, open_browser: bool = True) -> None:
        def _handle_signal(_signum, _frame) -> None:
            self.request_shutdown()

        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    signal.signal(sig, _handle_signal)
                except Exception:
                    pass

        url = self.start_server()
        print(f"[FaceGuard] HTML Dashboard running at {url}")
        if open_browser:
            self.open_dashboard()
        elif self.profile_store.is_first_run():
            self.start_monitoring()
        elif self.config.get("face_unlock_on_open", True):
            self.trigger_face_unlock_on_open("WINDOW OPENED — LOOK AT CAMERA TO UNLOCK")
        elif self.config.get("auto_start", False):
            self.start_monitoring()

        tray_thread = threading.Thread(target=self._run_tray, daemon=True)
        tray_thread.start()
        try:
            while not self.stop_event.is_set():
                time.sleep(0.25)
        except KeyboardInterrupt:
            self.request_shutdown()
        finally:
            self.request_shutdown()


    def run_logon_service(self) -> None:
        """Run headless as SYSTEM service for Windows LogonUI Named Pipe verification."""
        self._is_logon_service = True
        self.logon_pipe.start()
        self._log_logon_service("FaceGuardLogonService started.")
        print("[FaceGuard] Logon Named Pipe service running on \\\\.\\pipe\\FaceGuardLogonPipe")
        try:
            while not self.stop_event.is_set():
                if self.monitoring:
                    idle_s = time.monotonic() - self._pipe_last_request_ts
                    if idle_s > 4.0:
                        self._log_logon_service("Idle timeout — releasing lock-screen camera.")
                        self.stop_monitoring()
                time.sleep(0.20)
        except KeyboardInterrupt:
            pass
        finally:
            self.request_shutdown()


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if "--check" in args:
        print(f"{APP_NAME} v{VERSION} HTML UI ready ({sys.executable})")
        return
    app = FaceGuardApp()
    if "--logon-service" in args:
        app.run_logon_service()
        return
    app.run(open_browser="--no-browser" not in args)


if __name__ == "__main__":
    main()
