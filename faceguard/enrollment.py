"""Guided multi-angle biometric profile enrollment and background model training."""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

import cv2
import numpy as np

from .config import COLORS, is_valid_pin
from .engine import assess_face_quality, normalize_face_crop
from .eye_tracker import classify_head_pose
from .platform_utils import play_chime
from .profiles import ANGLE_STAGES, ProfileStore

ANGLE_HINTS: dict[str, str] = {
    "center": "Look straight at the camera",
    "left": "Look LEFT (turn head slightly left)",
    "right": "Look RIGHT (turn head slightly right)",
    "up": "Look UP (tilt chin slightly up)",
    "down": "Look DOWN (tilt chin slightly down)",
}


class EnrollmentManager:
    """Manages multi-angle sample capture, pose gating, and asynchronous model retraining."""

    def __init__(
        self,
        *,
        profile_store: ProfileStore,
        on_status: Callable[[str, str], None],
        on_trained: Callable[[str | None], None],
        retrain_fn: Callable[[list[np.ndarray], list[int]], bool],
    ) -> None:
        self._profile_store = profile_store
        self._on_status = on_status
        self._on_trained = on_trained
        self._retrain_fn = retrain_fn

        self.lock = threading.Lock()
        self.active = False
        self.training = False
        self.append = False
        self.name = "Owner"
        self.profile_id: str | None = None
        self.pin: str | None = None
        self.windows_account: str | None = None
        self.stages: list[str] = list(ANGLE_STAGES)
        self.stage_idx = 0
        self.per_stage = 7
        self.stage_samples: list[np.ndarray] = []
        self.all_samples: list[np.ndarray] = []
        self.completed_angles: list[str] = []
        self.avatar_bgr: np.ndarray | None = None
        self.started_at = 0.0
        self.stage_started_at = 0.0
        self.last_capture_at = 0.0
        self.detected_pose = "center"
        self.base_yaw = 0.0
        self.base_pitch = 0.05
        self.base_samples: list[tuple[float, float]] = []
        self.hint = ANGLE_HINTS["center"]
        self.error = ""

    def status_dict(self) -> dict[str, Any]:
        """Return enrollment progress snapshot; caller must hold `self.lock`."""
        total_target = max(1, len(self.stages) * self.per_stage)
        cur_stage = self.stages[self.stage_idx] if self.stage_idx < len(self.stages) else "done"
        return {
            "active": self.active,
            "name": self.name,
            "stage_index": self.stage_idx,
            "current_stage": cur_stage,
            "stages": list(self.stages),
            "stage_samples": len(self.stage_samples),
            "stage_target": self.per_stage,
            "completed_angles": list(self.completed_angles),
            "detected_pose": self.detected_pose,
            "progress_pct": min(100, int((len(self.all_samples) / total_target) * 100)),
            "hint": self.hint,
            "error": self.error,
        }

    def start(
        self,
        *,
        name: str = "Owner",
        profile_id: str | None = None,
        pin: str | None = None,
        append: bool = False,
        stages: list[str] | None = None,
        windows_account: str | None = None,
        ensure_camera_fn: Callable[[], tuple[bool, str]],
        before_start_fn: Callable[[], None],
    ) -> tuple[bool, str]:
        """Validate inputs and begin guided biometric sample capture."""
        clean_pin = pin.strip() if isinstance(pin, str) and pin.strip() else None
        if clean_pin is not None and not is_valid_pin(clean_pin):
            return False, "PIN must be 4-12 numeric digits"

        chosen = [str(s).strip().lower() for s in stages] if stages else list(ANGLE_STAGES)
        chosen = [s for s in chosen if s in ANGLE_STAGES] or list(ANGLE_STAGES)

        with self.lock:
            if self.active:
                return False, "Registration already in progress"
            ok, msg = ensure_camera_fn()
            if not ok:
                return False, msg
            before_start_fn()

            self.active = True
            self.training = False
            self.append = bool(append)
            self.name = (name or "Owner").strip()[:40] or "Owner"
            self.profile_id = profile_id
            self.pin = clean_pin
            self.windows_account = windows_account.strip()[:80] if isinstance(windows_account, str) else None
            self.stages = chosen
            self.stage_idx = 0
            self.per_stage = 10 if len(chosen) == 1 else (4 if append else 7)
            self.stage_samples = []
            self.all_samples = []
            self.completed_angles = []
            self.avatar_bgr = None
            now = time.monotonic()
            self.started_at = now
            self.stage_started_at = now
            self.last_capture_at = 0.0
            self.detected_pose = chosen[0]
            self.base_yaw = 0.0
            self.base_pitch = 0.05
            self.base_samples = []
            self.hint = ANGLE_HINTS[chosen[0]]
            self.error = ""

        self._on_status(f"REGISTERING {self.name.upper()} — {chosen[0].upper()}", COLORS["warn"])
        return True, self.hint

    def cancel(self) -> None:
        with self.lock:
            self.active = False
            self.stage_samples = []
            self.all_samples = []
            self.error = ""
        self._on_status("REGISTRATION CANCELLED", COLORS["text_dim"])

    def process_frame(self, result: Any, now: float) -> None:
        """Process one camera detection result toward the active enrollment stage."""
        with self.lock:
            if not self.active or self.training:
                return

            if now - self.started_at > 75.0:
                self.active = False
                self.stage_samples = []
                self.all_samples = []
                self.error = "Registration timed out — ensure good lighting and try again."
                play_chime("error")
                self._on_status("❌ REGISTRATION TIMED OUT", COLORS["critical"])
                return

            if self.stage_idx >= len(self.stages):
                return

            target_angle = self.stages[self.stage_idx]
            em = result.eye_metrics
            if em is not None and em.detected:
                if target_angle == "center" and (em.head_yaw != 0.0 or em.head_pitch != 0.0):
                    self.base_samples.append((em.head_yaw, em.head_pitch))
                    self.base_yaw = sum(p[0] for p in self.base_samples) / len(self.base_samples)
                    self.base_pitch = sum(p[1] for p in self.base_samples) / len(self.base_samples)
                if em.head_yaw == 0.0 and em.head_pitch == 0.0 and em.head_pose != "center":
                    detected_pose = em.head_pose
                else:
                    detected_pose = classify_head_pose(em.head_yaw, em.head_pitch, self.base_yaw, self.base_pitch)
            else:
                detected_pose = target_angle
            self.detected_pose = detected_pose
            stage_elapsed = now - self.stage_started_at

            if (
                result.camera_ok
                and result.frame is not None
                and result.num_faces == 1
                and (now - self.last_capture_at) >= 0.09
            ):
                bx, by, bw, bh = result.boxes[0]
                gray = cv2.cvtColor(result.frame, cv2.COLOR_BGR2GRAY)
                crop = gray[by : by + bh, bx : bx + bw]
                is_good, quality_msg, _sharp, _bright = assess_face_quality(crop)

                pose_matches = (detected_pose == target_angle) or (stage_elapsed >= 4.0)
                if not is_good:
                    self.hint = f"{ANGLE_HINTS[target_angle]} ({quality_msg})"
                elif not pose_matches:
                    self.hint = f"{ANGLE_HINTS[target_angle]} (detected: {detected_pose.upper()})"
                else:
                    sample_crop = (
                        result.aligned_crops[0].copy()
                        if getattr(result, "aligned_crops", None)
                        else normalize_face_crop(crop)
                    )
                    self.stage_samples.append(sample_crop)
                    self.all_samples.append(sample_crop)
                    self.last_capture_at = now
                    self.hint = f"Capturing {target_angle.upper()} ({len(self.stage_samples)}/{self.per_stage})..."

                    if target_angle == "center" and self.avatar_bgr is None:
                        self.avatar_bgr = result.frame[by : by + bh, bx : bx + bw].copy()

                    if len(self.stage_samples) >= self.per_stage:
                        self.completed_angles.append(target_angle)
                        self.stage_idx += 1
                        self.stage_samples = []
                        self.stage_started_at = now
                        if self.stage_idx < len(self.stages):
                            next_angle = self.stages[self.stage_idx]
                            self.hint = ANGLE_HINTS[next_angle]
                            play_chime("lock")
                            self._on_status(
                                f"REGISTERING {self.name.upper()} — {next_angle.upper()}",
                                COLORS["warn"],
                            )
            elif result.num_faces > 1:
                self.hint = "Multiple faces detected — only one person should be in frame"
            elif result.num_faces == 0:
                self.hint = f"No face in frame — {ANGLE_HINTS[target_angle]}"

            if self.stage_idx >= len(self.stages):
                samples = list(self.all_samples)
                angles = list(self.completed_angles)
                name = self.name
                pid = self.profile_id
                pin = self.pin
                win_acct = self.windows_account
                append_mode = self.append
                avatar = None if self.avatar_bgr is None else self.avatar_bgr.copy()

                self.training = True
                self.hint = "Saving profile & training biometric model..."
                threading.Thread(
                    target=self._train_worker,
                    args=(name, pid, pin, samples, angles, avatar, append_mode, win_acct),
                    daemon=True,
                ).start()

    def _train_worker(
        self,
        name: str,
        profile_id: str | None,
        pin: str | None,
        samples: list[np.ndarray],
        angles: list[str],
        avatar_bgr: np.ndarray | None,
        append: bool,
        windows_account: str | None,
    ) -> None:
        try:
            if len(samples) < 10:
                play_chime("error")
                self._on_status("❌ REGISTRATION FAILED — TOO FEW SAMPLES", COLORS["critical"])
                return

            prof = self._profile_store.save_profile_samples(
                name=name,
                normalized_crops=samples,
                angles=angles,
                avatar_bgr=avatar_bgr,
                profile_id=profile_id,
                append=append,
                windows_account=windows_account,
            )
            imgs, lbls = self._profile_store.collect_training_dataset()
            ok = self._retrain_fn(imgs, lbls)
            if ok:
                self._on_trained(pin)
                play_chime("unlock")
                self._on_status(f"✅ PROFILE '{prof.name.upper()}' REGISTERED (ALL ANGLES)!", COLORS["emerald"])
            else:
                play_chime("error")
                self._on_status("❌ PROFILE TRAINING FAILED — TRY AGAIN", COLORS["critical"])
        finally:
            with self.lock:
                self.active = False
                self.training = False
                self.stage_samples = []
                self.all_samples = []
