"""Pure state machine for FaceGuard lock, hybrid escalation, intruder, grace, and native lock sync."""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any


@dataclass
class StateDecision:
    """Action returned by evaluating one detection cycle."""

    action: str
    reason: str = ""
    remaining: float = 0.0
    is_intruder: bool = False
    keep_awake: bool = False
    intruder_detected: bool = False
    consecutive_matches: int = 0


class SecurityStateMachine:
    """Deterministic state machine for FaceGuard lock/unlock transitions."""

    def __init__(self, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        self.locked_state: bool = False
        self.locked_at: float = 0.0
        self.native_lock_observed: bool = False
        self.escalated_to_native: bool = False
        self.shield_lock_active: bool = False
        self.last_seen: float = current
        self.consecutive_matches: int = 0
        self.intruder_override_until: float = 0.0
        self.camera_fail_since: float | None = None

    def reset_for_monitoring(self, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        self.last_seen = current
        self.consecutive_matches = 0
        self.camera_fail_since = None

    def trigger_manual_lock(self, now: float | None = None, use_shield: bool = False) -> None:
        current = time.monotonic() if now is None else now
        self.locked_state = True
        self.locked_at = current
        self.native_lock_observed = False
        self.escalated_to_native = False
        self.shield_lock_active = bool(use_shield)
        self.consecutive_matches = 0

    def mark_unlocked(self, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        self.locked_state = False
        self.native_lock_observed = False
        self.escalated_to_native = False
        self.shield_lock_active = False
        self.last_seen = current
        self.consecutive_matches = 0

    def activate_override(self, duration_seconds: int, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        self.intruder_override_until = current + max(0, int(duration_seconds))

    def _evaluate_native_unlock_sync(self, now: float, os_locked: bool, intruder_detected: bool) -> StateDecision:
        if os_locked:
            self.native_lock_observed = True
            return StateDecision(action="locked_native", intruder_detected=intruder_detected)
        if self.native_lock_observed or (now - self.locked_at >= 2.0):
            self.mark_unlocked(now)
            return StateDecision(action="native_unlocked", intruder_detected=intruder_detected)
        return StateDecision(action="locked_native", intruder_detected=intruder_detected)

    def evaluate(
        self,
        *,
        num_faces: int,
        is_authorized: bool,
        camera_ok: bool,
        config: dict[str, Any],
        now: float,
        os_locked: bool = False,
        liveness_ok: bool = True,
        looking_at_screen: bool = True,
    ) -> StateDecision:
        if not camera_ok:
            if self.camera_fail_since is None:
                self.camera_fail_since = now
            # Pause auto-lock when camera drops so hardware errors never lock out the user
            self.last_seen = now
            if now - self.camera_fail_since >= 2.0:
                return StateDecision(action="camera_error", reason="CAMERA SIGNAL LOST — AUTO-LOCK PAUSED")
            return StateDecision(action="none")

        self.camera_fail_since = None
        face_detected = num_faces > 0

        intruder_detected = False
        intruder_reason = ""
        if config.get("privacy_mode", True) and num_faces > 1:
            intruder_detected = True
            intruder_reason = f"SHOULDER-SURFING DETECTED ({num_faces} FACES)"
        elif config.get("identity_only", True) and face_detected and not is_authorized:
            intruder_detected = True
            intruder_reason = "UNAUTHORIZED PERSON LOOKING AT SCREEN"

        override_active = now < self.intruder_override_until
        lock_mode = config.get("lock_mode", "shield")

        if self.locked_state:
            if not self.shield_lock_active and (
                lock_mode == "native" or (lock_mode == "hybrid" and self.escalated_to_native)
            ):
                return self._evaluate_native_unlock_sync(now, os_locked, intruder_detected)

            # Hybrid mode escalates from Shield to Native OS Lock after timeout
            if lock_mode == "hybrid":
                escalate_after = float(config.get("hybrid_escalate_seconds", 45))
                if (now - self.locked_at) >= escalate_after:
                    self.escalated_to_native = True
                    self.shield_lock_active = False
                    self.locked_at = now
                    self.native_lock_observed = False
                    return StateDecision(
                        action="escalate_native",
                        reason="HYBRID TIMEOUT — LOCKING WINDOWS",
                        intruder_detected=intruder_detected,
                    )

            # Shield mode unlock evaluation
            if intruder_detected:
                self.consecutive_matches = 0
                return StateDecision(
                    action="intruder_present",
                    reason="INTRUDER PRESENT — USE PIN TO OVERRIDE",
                    intruder_detected=True,
                )
            if is_authorized:
                if config.get("liveness_check", False) and not liveness_ok:
                    return StateDecision(
                        action="verifying_liveness",
                        reason="BLINK OR MOVE SLIGHTLY TO VERIFY LIVENESS",
                        consecutive_matches=self.consecutive_matches,
                    )
                self.consecutive_matches += 1
                if self.consecutive_matches >= 2:
                    return StateDecision(
                        action="unlock",
                        consecutive_matches=self.consecutive_matches,
                    )
                return StateDecision(
                    action="verifying",
                    consecutive_matches=self.consecutive_matches,
                )
            self.consecutive_matches = 0
            return StateDecision(action="waiting_face")

        # Unlocked & active
        if intruder_detected:
            if override_active:
                self.last_seen = now
                return StateDecision(
                    action="collaborator_override",
                    remaining=max(0.0, self.intruder_override_until - now),
                    intruder_detected=True,
                )
            self.locked_state = True
            self.locked_at = now
            self.native_lock_observed = False
            self.escalated_to_native = False
            self.shield_lock_active = lock_mode in ("shield", "hybrid")
            self.consecutive_matches = 0
            return StateDecision(
                action="lock",
                reason=intruder_reason,
                is_intruder=True,
                intruder_detected=True,
            )

        gaze_away = (
            face_detected
            and is_authorized
            and config.get("eye_tracking", True)
            and config.get("gaze_lock", False)
            and not looking_at_screen
        )

        if face_detected and is_authorized and not gaze_away:
            self.last_seen = now
            return StateDecision(action="present", keep_awake=True)

        elapsed = now - self.last_seen
        remaining = max(0.0, float(config.get("grace_period", 5)) - elapsed)
        if remaining > 0:
            away_reason = "LOOKING AWAY" if gaze_away else "NO USER"
            return StateDecision(action="countdown", reason=away_reason, remaining=remaining)

        self.locked_state = True
        self.locked_at = now
        self.native_lock_observed = False
        self.escalated_to_native = False
        self.shield_lock_active = lock_mode in ("shield", "hybrid")
        self.consecutive_matches = 0
        lock_reason = "AUTO-LOCKED (LOOKED AWAY)" if gaze_away else "AUTO-LOCKED (USER LEFT)"
        return StateDecision(
            action="lock",
            reason=lock_reason,
            is_intruder=False,
            keep_awake=False,
        )
