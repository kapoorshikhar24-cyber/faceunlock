"""MediaPipe FaceLandmarker eye, iris gaze, and blink (EAR) tracking."""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import threading
import time
import urllib.request

import mediapipe as mp
from mediapipe.tasks import python
from mediapipe.tasks.python import vision
import numpy as np

from .config import LANDMARKER_MODEL_PATH

_FACE_LANDMARKER_URL = (
    "https://storage.googleapis.com/mediapipe-models/face_landmarker/"
    "face_landmarker/float16/1/face_landmarker.task"
)

# MediaPipe 478-point landmark indices
_R_EYE_EAR = (33, 160, 158, 133, 153, 144)
_L_EYE_EAR = (362, 385, 387, 263, 373, 380)
_R_EYE_BOX = (33, 133, 159, 145)  # outer, inner, top, bottom
_L_EYE_BOX = (362, 263, 386, 374)  # inner, outer, top, bottom
_R_IRIS_CENTER = 468
_L_IRIS_CENTER = 473


@dataclass
class EyeMetrics:
    """Real-time iris gaze and blink metrics for a detected face."""

    detected: bool = False
    left_iris: tuple[int, int] | None = None
    right_iris: tuple[int, int] | None = None
    left_eye_rect: tuple[int, int, int, int] | None = None
    right_eye_rect: tuple[int, int, int, int] | None = None
    ear: float = 0.0
    is_blinking: bool = False
    blink_count: int = 0
    gaze_direction: str = "UNKNOWN"
    looking_at_screen: bool = True
    gaze_ratio_x: float = 0.5
    gaze_ratio_y: float = 0.5
    head_yaw: float = 0.0
    head_pitch: float = 0.0
    head_pose: str = "center"


def classify_head_pose(
    yaw: float,
    pitch: float,
    base_yaw: float = 0.0,
    base_pitch: float = 0.05,
) -> str:
    """Classify head orientation into center, left, right, up, or down relative to neutral baseline."""
    dyaw = yaw - base_yaw
    dpitch = pitch - base_pitch
    yaw_score = abs(dyaw) / 0.085
    pitch_score = abs(dpitch) / 0.055

    if yaw_score < 1.0 and pitch_score < 1.0:
        return "center"
    if yaw_score >= pitch_score:
        return "left" if dyaw > 0 else "right"
    return "up" if dpitch < 0 else "down"


def _dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def compute_ear(points: list[tuple[float, float]]) -> float:
    """Compute Eye Aspect Ratio from 6 ordered eye contour points [p1..p6]."""
    if len(points) != 6:
        return 0.0
    p1, p2, p3, p4, p5, p6 = points
    horiz = _dist(p1, p4)
    if horiz <= 1e-6:
        return 0.0
    vert = _dist(p2, p6) + _dist(p3, p5)
    return vert / (2.0 * horiz)


def estimate_gaze_direction(
    iris_xy: tuple[float, float],
    c1_xy: tuple[float, float],
    c2_xy: tuple[float, float],
    top_xy: tuple[float, float],
    bot_xy: tuple[float, float],
) -> tuple[float, float, str]:
    """
    Estimate normalized iris position within the eye socket and classify gaze direction.
    Returns (ratio_x, ratio_y, direction).
    """
    min_x, max_x = min(c1_xy[0], c2_xy[0]), max(c1_xy[0], c2_xy[0])
    min_y, max_y = min(top_xy[1], bot_xy[1]), max(top_xy[1], bot_xy[1])

    span_x = max(1e-6, max_x - min_x)
    # Eye vertical opening can be narrow; pad slightly to stabilize vertical ratio
    span_y = max(span_x * 0.28, max_y - min_y)
    mid_y = (min_y + max_y) * 0.5

    rx = max(0.0, min(1.0, (iris_xy[0] - min_x) / span_x))
    ry = max(0.0, min(1.0, (iris_xy[1] - (mid_y - span_y * 0.5)) / span_y))

    if rx < 0.34:
        direction = "RIGHT"
    elif rx > 0.66:
        direction = "LEFT"
    elif ry < 0.25:
        direction = "UP"
    elif ry > 0.78:
        direction = "DOWN"
    else:
        direction = "CENTER"
    return rx, ry, direction


class EyeTracker:
    """Tracks iris positions, gaze direction, and blink events using MediaPipe FaceLandmarker."""

    def __init__(self, model_path: Path | str = LANDMARKER_MODEL_PATH) -> None:
        self.model_path = Path(model_path)
        self._lock = threading.RLock()
        self._last_timestamp_ms = 0
        self.landmarker = None

        self._blink_frames = 0
        self._blink_count = 0
        self._ear_threshold = 0.20

        self.download_model_if_missing()
        self._init_landmarker()

    def download_model_if_missing(self) -> bool:
        if self.model_path.exists():
            return True
        print(f"[FaceGuard] Downloading FaceLandmarker model to {self.model_path}...")
        try:
            self.model_path.parent.mkdir(parents=True, exist_ok=True)
            with urllib.request.urlopen(_FACE_LANDMARKER_URL, timeout=15) as resp:
                data = resp.read()
            if not data:
                raise ValueError("Empty landmarker response")
            self.model_path.write_bytes(data)
            print("[FaceGuard] FaceLandmarker model downloaded successfully.")
            return True
        except Exception as exc:
            print(f"[FaceGuard] FaceLandmarker download skipped: {exc}")
            return False

    def _init_landmarker(self) -> None:
        with self._lock:
            if not self.model_path.exists():
                self.landmarker = None
                return
            try:
                base_options = python.BaseOptions(model_asset_path=str(self.model_path))
                options = vision.FaceLandmarkerOptions(
                    base_options=base_options,
                    running_mode=vision.RunningMode.VIDEO,
                    num_faces=1,
                    min_face_detection_confidence=0.45,
                    min_face_presence_confidence=0.45,
                    min_tracking_confidence=0.45,
                )
                self.landmarker = vision.FaceLandmarker.create_from_options(options)
            except Exception as exc:
                print(f"[FaceGuard] Failed to initialize FaceLandmarker: {exc}")
                self.landmarker = None

    def reset_blinks(self) -> None:
        with self._lock:
            self._blink_frames = 0
            self._blink_count = 0

    def _next_timestamp_ms(self) -> int:
        now_ms = time.monotonic_ns() // 1_000_000
        ts = max(now_ms, self._last_timestamp_ms + 1)
        self._last_timestamp_ms = ts
        return ts

    def process_rgb(self, mp_image: mp.Image, out_w: int, out_h: int) -> EyeMetrics:
        """Detect facial & iris landmarks on a single RGB MediaPipe image."""
        with self._lock:
            if self.landmarker is None:
                return EyeMetrics(detected=False)
            try:
                ts = self._next_timestamp_ms()
                res = self.landmarker.detect_for_video(mp_image, ts)
            except Exception:
                return EyeMetrics(detected=False)

            if not res.face_landmarks:
                self._blink_frames = 0
                return EyeMetrics(detected=False, blink_count=self._blink_count)

            lm = res.face_landmarks[0]
            if len(lm) < 478:
                return EyeMetrics(detected=False, blink_count=self._blink_count)

            def pt(idx: int) -> tuple[float, float]:
                return lm[idx].x * out_w, lm[idx].y * out_h

            r_ear = compute_ear([pt(i) for i in _R_EYE_EAR])
            l_ear = compute_ear([pt(i) for i in _L_EYE_EAR])
            ear = (r_ear + l_ear) * 0.5

            is_blinking = ear < self._ear_threshold
            if is_blinking:
                self._blink_frames += 1
            else:
                if self._blink_frames >= 1:
                    self._blink_count += 1
                self._blink_frames = 0

            r_iris = pt(_R_IRIS_CENTER)
            l_iris = pt(_L_IRIS_CENTER)
            rc1, rc2, rt, rb = (pt(i) for i in _R_EYE_BOX)
            lc1, lc2, lt, lb = (pt(i) for i in _L_EYE_BOX)

            rrx, rry, _ = estimate_gaze_direction(r_iris, rc1, rc2, rt, rb)
            lrx, lry, _ = estimate_gaze_direction(l_iris, lc1, lc2, lt, lb)
            rx = (rrx + lrx) * 0.5
            ry = (rry + lry) * 0.5

            if is_blinking:
                gaze = "BLINKING"
            elif rx < 0.34:
                gaze = "RIGHT"
            elif rx > 0.66:
                gaze = "LEFT"
            elif ry < 0.25:
                gaze = "UP"
            elif ry > 0.78:
                gaze = "DOWN"
            else:
                gaze = "CENTER"

            looking_at_screen = gaze in ("CENTER", "BLINKING")

            # Head pose yaw & pitch from nose tip (1), cheeks (234, 454), forehead (10), chin (152)
            face_w = max(1e-6, lm[454].x - lm[234].x)
            face_h = max(1e-6, lm[152].y - lm[10].y)
            head_yaw = (lm[1].x - (lm[234].x + lm[454].x) * 0.5) / face_w
            head_pitch = (lm[1].y - (lm[10].y + lm[152].y) * 0.5) / face_h
            head_pose = classify_head_pose(head_yaw, head_pitch)

            def _rect(c1, c2, t, b) -> tuple[int, int, int, int]:
                x1 = max(0, int(min(c1[0], c2[0]) - 4))
                y1 = max(0, int(min(t[1], b[1]) - 6))
                x2 = min(out_w, int(max(c1[0], c2[0]) + 4))
                y2 = min(out_h, int(max(t[1], b[1]) + 6))
                return (x1, y1, max(1, x2 - x1), max(1, y2 - y1))

            return EyeMetrics(
                detected=True,
                left_iris=(int(round(l_iris[0])), int(round(l_iris[1]))),
                right_iris=(int(round(r_iris[0])), int(round(r_iris[1]))),
                left_eye_rect=_rect(lc1, lc2, lt, lb),
                right_eye_rect=_rect(rc1, rc2, rt, rb),
                ear=round(ear, 3),
                is_blinking=is_blinking,
                blink_count=self._blink_count,
                gaze_direction=gaze,
                looking_at_screen=looking_at_screen,
                gaze_ratio_x=round(rx, 3),
                gaze_ratio_y=round(ry, 3),
                head_yaw=round(head_yaw, 3),
                head_pitch=round(head_pitch, 3),
                head_pose=head_pose,
            )

    def close(self) -> None:
        with self._lock:
            if self.landmarker is not None:
                try:
                    self.landmarker.close()
                except Exception:
                    pass
                self.landmarker = None
