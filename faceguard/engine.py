"""Thread-safe webcam capture, ISP enhancement, downscaled MediaPipe detection, and LBPH recognition."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
import threading
import time
import urllib.request
from typing import Iterable

import cv2
import mediapipe as mp
from mediapipe.tasks import python
from mediapipe.tasks.python import vision
import numpy as np

from .config import LANDMARKER_MODEL_PATH, MODEL_PATH, SFACE_EMBEDDINGS_PATH, SFACE_MODEL_PATH, TRAINING_DATA
from .eye_tracker import EyeMetrics, EyeTracker
from .platform_utils import OS

_BLAZEFACE_URL = (
    "https://storage.googleapis.com/mediapipe-models/face_detector/"
    "blaze_face_short_range/float16/1/blaze_face_short_range.tflite"
)
_SFACE_URL = (
    "https://github.com/opencv/opencv_zoo/raw/main/models/"
    "face_recognition_sface/face_recognition_sface_2021dec.onnx"
)

_CLAHE = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
_GAMMA_LUT_CACHE: dict[int, np.ndarray] = {}


@dataclass
class DetectionResult:
    """Structured result from a single camera detection & recognition pass."""

    frame: np.ndarray | None = None
    num_faces: int = 0
    boxes: list[tuple[int, int, int, int]] = field(default_factory=list)
    is_authorized: bool = False
    matched_label: int | None = None
    best_confidence: float = 999.0
    camera_ok: bool = False
    error: str | None = None
    brightness: float = 0.0
    liveness_ok: bool = True
    lighting_mode: str = "NORMAL"
    capture_fps: float = 0.0
    eye_metrics: EyeMetrics | None = None
    aligned_crops: list[np.ndarray] = field(default_factory=list)


def _create_lbph_recognizer():
    return cv2.face.LBPHFaceRecognizer_create(radius=1, neighbors=8, grid_x=8, grid_y=8)


def _get_gamma_lut(gamma: float) -> np.ndarray:
    """Return a cached 256-entry uint8 lookup table for fast gamma correction."""
    key = int(round(gamma * 100))
    lut = _GAMMA_LUT_CACHE.get(key)
    if lut is None:
        table = np.clip(((np.arange(256) / 255.0) ** gamma) * 255.0, 0, 255).astype(np.uint8)
        _GAMMA_LUT_CACHE[key] = table
        lut = table
    return lut


def _auto_white_balance(image_bgr: np.ndarray) -> np.ndarray:
    """Apply subtle, clamped gray-world white balance to reduce monitor/lamp color casts."""
    b_mean, g_mean, r_mean = cv2.mean(image_bgr)[:3]
    avg = (b_mean + g_mean + r_mean) / 3.0
    if avg < 12.0:
        return image_bgr

    max_diff = max(abs(b_mean - avg), abs(g_mean - avg), abs(r_mean - avg))
    if max_diff < max(4.0, avg * 0.05):
        return image_bgr

    channels = cv2.split(image_bgr)
    balanced = []
    for ch, ch_mean in zip(channels, (b_mean, g_mean, r_mean)):
        raw_gain = avg / max(1.0, ch_mean)
        clamped = max(0.85, min(1.18, raw_gain))
        # Blend 55% toward neutral gain so large colored objects never skew skin tones
        gain = 0.45 + 0.55 * clamped
        balanced.append(cv2.convertScaleAbs(ch, alpha=gain, beta=0))
    return cv2.merge(balanced)


def enhance_capture_frame(
    image_bgr: np.ndarray,
    enabled: bool = True,
    prev_bgr: np.ndarray | None = None,
) -> tuple[np.ndarray, float, str]:
    """
    Improve webcam image quality via temporal low-light denoise, auto white balance,
    chroma noise reduction, adaptive gamma + CLAHE, and luminance unsharp masking.
    Returns (enhanced_bgr, mean_luma, lighting_mode).
    """
    if image_bgr is None or image_bgr.size == 0:
        return image_bgr, 0.0, "EMPTY"

    if not enabled:
        gray_mean = float(cv2.mean(cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY))[0])
        return image_bgr, gray_mean, "RAW"

    work = image_bgr
    raw_luma = float(cv2.mean(work)[0])

    # Temporal averaging in very dark scenes to cut sensor noise before processing
    if prev_bgr is not None and prev_bgr.shape == work.shape and raw_luma < 85.0:
        diff = float(cv2.mean(cv2.absdiff(work, prev_bgr))[0])
        if diff < 12.0:
            work = cv2.addWeighted(work, 0.68, prev_bgr, 0.32, 0)

    work = _auto_white_balance(work)

    ycrcb = cv2.cvtColor(work, cv2.COLOR_BGR2YCrCb)
    y, cr, cb = cv2.split(ycrcb)
    mean_luma = float(np.mean(y))
    std_luma = float(np.std(y))
    mode = "HD CLARITY"

    # Suppress RGB/chroma grain in low-light rooms without blurring facial edges
    if mean_luma < 105.0:
        cr = cv2.GaussianBlur(cr, (5, 5), 0)
        cb = cv2.GaussianBlur(cb, (5, 5), 0)

    if mean_luma < 95.0:
        gamma = max(0.52, min(0.88, mean_luma / 108.0))
        y = cv2.LUT(y, _get_gamma_lut(gamma))
        mode = "LOW LIGHT BOOST"
    elif mean_luma > 195.0:
        # Gently recover overexposed window/monitor glare
        y = cv2.LUT(y, _get_gamma_lut(1.14))
        mode = "GLARE CONTROL"

    if mean_luma < 120.0 or std_luma > 62.0:
        y = _CLAHE.apply(y)
        if mode == "HD CLARITY" and std_luma > 62.0:
            mode = "BACKLIT BOOST"

    # Mild luminance unsharp mask to counteract soft webcam optics
    blurred_y = cv2.GaussianBlur(y, (0, 0), 1.1)
    sharp_amount = 0.22 if mean_luma < 90.0 else 0.30
    y = cv2.addWeighted(y, 1.0 + sharp_amount, blurred_y, -sharp_amount, 0)

    merged = cv2.merge((y, cr, cb))
    enhanced = cv2.cvtColor(merged, cv2.COLOR_YCrCb2BGR)
    return enhanced, float(np.mean(y)), mode


def assess_face_quality(
    gray_crop: np.ndarray,
    min_size: int = 40,
    min_sharpness: float = 20.0,
    min_brightness: float = 28.0,
    max_brightness: float = 238.0,
) -> tuple[bool, str, float, float]:
    """Check whether a face crop is sharp and well-lit enough for biometric enrollment."""
    if gray_crop is None or gray_crop.size == 0:
        return False, "EMPTY FRAME", 0.0, 0.0

    h, w = gray_crop.shape[:2]
    if h < min_size or w < min_size:
        return False, "MOVE CLOSER TO CAMERA", 0.0, 0.0

    brightness = float(np.mean(gray_crop))
    if brightness < min_brightness:
        return False, "TOO DARK — ADD LIGHT", 0.0, brightness
    if brightness > max_brightness:
        return False, "TOO BRIGHT — REDUCE GLARE", 0.0, brightness

    sharpness = float(cv2.Laplacian(gray_crop, cv2.CV_64F).var())
    if sharpness < min_sharpness:
        return False, "HOLD STEADY — BLURRY", sharpness, brightness

    return True, "OK", sharpness, brightness


def normalize_face_crop(gray_crop: np.ndarray) -> np.ndarray:
    """Resize and locally equalize a grayscale face ROI for LBPH."""
    resized = cv2.resize(gray_crop, (120, 120), interpolation=cv2.INTER_AREA)
    return _CLAHE.apply(resized)


_normalize_face_crop = normalize_face_crop


def align_face_crop_bgr(
    image_bgr: np.ndarray,
    box: tuple[int, int, int, int],
    keypoints: list[Any] | None = None,
    size: int = 112,
) -> np.ndarray:
    """Extract and optionally eye-align a color BGR face crop for deep embedding extraction."""
    img_h, img_w = image_bgr.shape[:2]
    bx, by, bw, bh = box
    x1, y1 = max(0, bx), max(0, by)
    x2, y2 = min(img_w, bx + bw), min(img_h, by + bh)
    if x2 <= x1 or y2 <= y1:
        return np.zeros((size, size, 3), dtype=np.uint8)

    if keypoints and len(keypoints) >= 2:
        try:
            k0 = (float(keypoints[0].x) * img_w, float(keypoints[0].y) * img_h)
            k1 = (float(keypoints[1].x) * img_w, float(keypoints[1].y) * img_h)
            p_left, p_right = (k0, k1) if k0[0] <= k1[0] else (k1, k0)
            dx = p_right[0] - p_left[0]
            dy = p_right[1] - p_left[1]
            if dx >= 8.0:
                angle = float(np.degrees(np.arctan2(dy, dx)))
                if abs(angle) <= 35.0:
                    pad_x = int(bw * 0.25)
                    pad_y = int(bh * 0.25)
                    px1 = max(0, x1 - pad_x)
                    py1 = max(0, y1 - pad_y)
                    px2 = min(img_w, x2 + pad_x)
                    py2 = min(img_h, y2 + pad_y)
                    patch = image_bgr[py1:py2, px1:px2]
                    cx = (x1 + x2) * 0.5 - px1
                    cy = (y1 + y2) * 0.5 - py1
                    rot_mat = cv2.getRotationMatrix2D((cx, cy), angle, 1.0)
                    rotated = cv2.warpAffine(
                        patch,
                        rot_mat,
                        (patch.shape[1], patch.shape[0]),
                        flags=cv2.INTER_LINEAR,
                        borderMode=cv2.BORDER_REFLECT_101,
                    )
                    rx1 = max(0, int(round(cx - bw * 0.5)))
                    ry1 = max(0, int(round(cy - bh * 0.5)))
                    rx2 = min(rotated.shape[1], rx1 + bw)
                    ry2 = min(rotated.shape[0], ry1 + bh)
                    if rx2 > rx1 and ry2 > ry1:
                        return cv2.resize(rotated[ry1:ry2, rx1:rx2], (size, size), interpolation=cv2.INTER_AREA)
        except Exception:
            pass

    return cv2.resize(image_bgr[y1:y2, x1:x2], (size, size), interpolation=cv2.INTER_AREA)


class FaceEngine:
    """Manages live webcam capture, ISP enhancement, MediaPipe face detection, and LBPH verification."""

    def __init__(
        self,
        model_path: Path | str = MODEL_PATH,
        training_data_path: Path | str = TRAINING_DATA,
        sensitivity: float = 0.5,
        match_threshold: float = 85.0,
        enhance_low_light: bool = True,
        eye_tracking: bool = True,
        landmarker_model_path: Path | str = LANDMARKER_MODEL_PATH,
        sface_model_path: Path | str = SFACE_MODEL_PATH,
        embeddings_path: Path | str | None = None,
    ) -> None:
        self.model_path = Path(model_path)
        self.training_data_path = Path(training_data_path)
        self.sface_model_path = Path(sface_model_path)
        if embeddings_path is not None:
            self.embeddings_path = Path(embeddings_path)
        elif self.training_data_path == TRAINING_DATA:
            self.embeddings_path = SFACE_EMBEDDINGS_PATH
        else:
            self.embeddings_path = self.training_data_path.with_suffix(".sface.npz")
        self.match_threshold = float(match_threshold)
        self.enhance_low_light = bool(enhance_low_light)
        self.eye_tracking_enabled = bool(eye_tracking)

        self._lock = threading.RLock()
        self._frame_lock = threading.Lock()
        self._last_timestamp_ms = 0
        self.detector = None
        self.recognizer = _create_lbph_recognizer()
        self.sface = self._load_sface_recognizer()
        self._sface_gallery: dict[int, np.ndarray] = {}
        self._sface_centroids: dict[int, np.ndarray] = {}
        self.is_trained = False
        self.cap: cv2.VideoCapture | None = None
        self.is_running = False
        self.last_error: str | None = None

        self.camera_index = 0
        self.capture_width = 1280
        self.capture_height = 720
        self.capture_fps = 30
        self.actual_resolution: tuple[int, int] = (0, 0)
        self.actual_fps: float = 0.0

        self._grab_stop = threading.Event()
        self._grab_thread: threading.Thread | None = None
        self._latest_raw: np.ndarray | None = None
        self._prev_raw: np.ndarray | None = None
        self._latest_frame_id = 0
        self._last_consumed_frame_id = 0
        self._last_frame_ts = 0.0
        self._fps_times: deque[float] = deque(maxlen=20)
        self._consecutive_failures = 0
        self._last_recovery_attempt = 0.0
        self._motion_history: deque[tuple[float, float]] = deque(maxlen=10)

        self.download_model_if_missing()
        if self.sface is None:
            self.sface = self._load_sface_recognizer()
        self.reconfigure(sensitivity)
        self.load_training_data()
        self.eye_tracker = EyeTracker(model_path=landmarker_model_path)

    def download_model_if_missing(self) -> bool:
        """Ensure BlazeFace and SFace models exist locally using a bounded network timeout."""
        ok = True
        if not self.model_path.exists():
            print(f"[FaceGuard] Downloading MediaPipe model to {self.model_path}...")
            try:
                self.model_path.parent.mkdir(parents=True, exist_ok=True)
                with urllib.request.urlopen(_BLAZEFACE_URL, timeout=15) as resp:
                    data = resp.read()
                if not data:
                    raise ValueError("Empty model response")
                self.model_path.write_bytes(data)
                print("[FaceGuard] Model downloaded successfully.")
            except Exception as exc:
                self.last_error = f"Model download failed: {exc}"
                print(f"[FaceGuard] {self.last_error}")
                ok = False

        if self.sface_model_path == SFACE_MODEL_PATH and not self.sface_model_path.exists():
            print(f"[FaceGuard] Downloading SFace recognition model to {self.sface_model_path}...")
            try:
                self.sface_model_path.parent.mkdir(parents=True, exist_ok=True)
                with urllib.request.urlopen(_SFACE_URL, timeout=20) as resp:
                    data = resp.read()
                if data:
                    self.sface_model_path.write_bytes(data)
                    print("[FaceGuard] SFace model downloaded successfully.")
            except Exception as exc:
                print(f"[FaceGuard] SFace download skipped (using LBPH fallback): {exc}")
        return ok

    def reconfigure(self, confidence: float = 0.5) -> None:
        """Update MediaPipe detection confidence threshold safely."""
        with self._lock:
            if self.detector is not None:
                try:
                    self.detector.close()
                except Exception:
                    pass
                self.detector = None

            if not self.model_path.exists():
                self.last_error = f"Model file missing: {self.model_path}"
                return

            base_options = python.BaseOptions(model_asset_path=str(self.model_path))
            options = vision.FaceDetectorOptions(
                base_options=base_options,
                running_mode=vision.RunningMode.VIDEO,
                min_detection_confidence=float(confidence),
            )
            self.detector = vision.FaceDetector.create_from_options(options)

    def _load_sface_recognizer(self):
        if self.sface_model_path.exists() and hasattr(cv2, "FaceRecognizerSF"):
            try:
                return cv2.FaceRecognizerSF.create(str(self.sface_model_path), "")
            except Exception as exc:
                print(f"[FaceGuard] Failed to load SFace model: {exc}")
        return None

    @property
    def recognition_backend(self) -> str:
        with self._lock:
            if self.sface is not None and self._sface_gallery:
                return "SFace-128D"
            return "LBPH"

    @staticmethod
    def _l2_normalize(vec: np.ndarray) -> np.ndarray:
        arr = np.asarray(vec, dtype=np.float32).reshape(1, -1)
        norm = float(np.linalg.norm(arr))
        return arr / max(norm, 1e-8)

    def _rebuild_sface_centroids(self) -> None:
        self._sface_centroids = {}
        for lbl, mat in self._sface_gallery.items():
            if mat is not None and len(mat) > 0:
                mean_vec = np.mean(mat, axis=0, keepdims=True)
                self._sface_centroids[lbl] = self._l2_normalize(mean_vec)

    def _save_sface_gallery(self) -> None:
        if not self._sface_gallery:
            if self.embeddings_path.exists():
                try:
                    self.embeddings_path.unlink()
                except OSError:
                    pass
            return
        payload = {f"lbl_{lbl}": mat for lbl, mat in self._sface_gallery.items()}
        self.embeddings_path.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(str(self.embeddings_path), **payload)

    def load_training_data(self) -> bool:
        """Load enrolled biometric LBPH and SFace embeddings if present."""
        with self._lock:
            loaded_any = False
            self._sface_gallery = {}
            self._sface_centroids = {}

            if self.embeddings_path.exists():
                try:
                    with np.load(str(self.embeddings_path)) as npz:
                        for key in npz.files:
                            if key.startswith("lbl_"):
                                lbl = int(key[4:])
                                mat = np.asarray(npz[key], dtype=np.float32)
                                if mat.ndim == 2 and mat.shape[0] > 0:
                                    self._sface_gallery[lbl] = mat
                    if self._sface_gallery:
                        self._rebuild_sface_centroids()
                        loaded_any = True
                except Exception as exc:
                    print(f"[FaceGuard] Error loading SFace gallery: {exc}")

            if self.training_data_path.exists():
                try:
                    self.recognizer.read(str(self.training_data_path))
                    loaded_any = True
                except Exception as exc:
                    print(f"[FaceGuard] Error loading LBPH profile: {exc}")

            self.is_trained = loaded_any
            if loaded_any:
                print(f"[FaceGuard] Biometric face profile loaded ({self.recognition_backend}).")
            return loaded_any

    def train_face(
        self,
        face_images: Iterable[np.ndarray],
        labels: Iterable[int] | None = None,
        append: bool = False,
    ) -> bool:
        """Train or incrementally update LBPH and SFace 128-D embeddings."""
        raw_labels = list(labels) if labels is not None else None
        normalized: list[np.ndarray] = []
        filtered_labels: list[int] = []
        sface_inputs: list[tuple[int, np.ndarray]] = []

        for idx, img in enumerate(face_images):
            if img is None or img.size == 0:
                continue
            if img.shape[0] < 20 or img.shape[1] < 20:
                continue
            lbl = int(raw_labels[idx]) if raw_labels is not None and idx < len(raw_labels) else 1
            if img.ndim == 3:
                bgr = img
                gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
            else:
                gray = img
                bgr = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
            normalized.append(normalize_face_crop(gray))
            filtered_labels.append(lbl)
            sface_inputs.append((lbl, cv2.resize(bgr, (112, 112), interpolation=cv2.INTER_AREA)))

        if len(normalized) < 10:
            return False

        label_arr = np.array(filtered_labels, dtype=np.int32)
        with self._lock:
            self.training_data_path.parent.mkdir(parents=True, exist_ok=True)
            if append and self.is_trained and self.training_data_path.exists():
                self.recognizer.update(normalized, label_arr)
                self.recognizer.save(str(self.training_data_path))
            else:
                recognizer = _create_lbph_recognizer()
                recognizer.train(normalized, label_arr)
                recognizer.save(str(self.training_data_path))
                self.recognizer = recognizer

            if self.sface is not None:
                new_gallery: dict[int, list[np.ndarray]] = (
                    {k: [row.reshape(1, -1) for row in v] for k, v in self._sface_gallery.items()}
                    if append
                    else {}
                )
                for lbl, crop_bgr in sface_inputs:
                    try:
                        feat = self.sface.feature(crop_bgr)
                        new_gallery.setdefault(lbl, []).append(self._l2_normalize(feat))
                    except Exception:
                        pass
                self._sface_gallery = {
                    lbl: np.vstack(vecs[-40:]) for lbl, vecs in new_gallery.items() if vecs
                }
                self._rebuild_sface_centroids()
                self._save_sface_gallery()

            self.is_trained = True
        return True

    def retrain_from_dataset(self, images: list[np.ndarray], labels: list[int]) -> bool:
        """Rebuild the LBPH + SFace biometric models from stored user profile samples."""
        if len(images) < 10 or len(images) != len(labels):
            with self._lock:
                self.recognizer = _create_lbph_recognizer()
                self._sface_gallery = {}
                self._sface_centroids = {}
                self.is_trained = False
                for p in (self.training_data_path, self.embeddings_path):
                    if p.exists():
                        try:
                            p.unlink()
                        except OSError:
                            pass
            return False
        return self.train_face(images, labels=labels, append=False)

    def _predict_identity(
        self,
        face_bgr_aligned: np.ndarray,
        face_gray: np.ndarray,
    ) -> tuple[int | None, float]:
        """Match face via SFace 128-D cosine similarity (preferred) or LBPH fallback."""
        if self.sface is not None and self._sface_gallery:
            try:
                feat = self._l2_normalize(self.sface.feature(face_bgr_aligned))
                best_lbl: int | None = None
                best_dist = 999.0
                for lbl, gallery in self._sface_gallery.items():
                    sims = gallery @ feat.T
                    max_sim = float(np.max(sims))
                    centroid = self._sface_centroids.get(lbl)
                    cent_sim = float((centroid @ feat.T)[0, 0]) if centroid is not None else max_sim
                    blended = 0.75 * max_sim + 0.25 * cent_sim
                    dist = max(0.0, (1.0 - blended) * 140.0)
                    if dist < best_dist:
                        best_dist = dist
                        best_lbl = int(lbl)
                return (best_lbl if best_dist < self.match_threshold else None), best_dist
            except Exception:
                pass

        eq = normalize_face_crop(face_gray)
        label, conf = self.recognizer.predict(eq)
        if label >= 1 and conf < self.match_threshold:
            return int(label), float(conf)
        return None, float(conf)

    def reset_liveness(self) -> None:
        """Clear motion and blink history when entering lock state."""
        with self._lock:
            self._motion_history.clear()
            self.eye_tracker.reset_blinks()

    def _evaluate_liveness(self, boxes: list[tuple[int, int, int, int]], img_w: int, img_h: int) -> bool:
        """Check for subtle natural head/face micro-motion across recent frames."""
        if len(boxes) != 1 or img_w <= 0 or img_h <= 0:
            self._motion_history.clear()
            return False

        bx, by, bw, bh = boxes[0]
        cx = (bx + bw * 0.5) / img_w
        cy = (by + bh * 0.5) / img_h
        self._motion_history.append((cx, cy))

        if len(self._motion_history) < 3:
            return False

        xs = [p[0] for p in self._motion_history]
        ys = [p[1] for p in self._motion_history]
        span = max(max(xs) - min(xs), max(ys) - min(ys))
        return span >= 0.0025

    @staticmethod
    def _safe_release(cap: cv2.VideoCapture | None) -> None:
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass

    def list_available_cameras(self, max_index: int = 3) -> list[int]:
        """Probe available webcam indices without disrupting an active capture."""
        available: list[int] = []
        backend = cv2.CAP_DSHOW if OS == "Windows" else cv2.CAP_ANY
        with self._lock:
            active_idx = self.camera_index if self.is_running else None
            for idx in range(max_index + 1):
                if active_idx is not None and idx == active_idx:
                    available.append(idx)
                    continue
                cap = None
                try:
                    cap = cv2.VideoCapture(idx, backend)
                    if cap is not None and cap.isOpened():
                        available.append(idx)
                except Exception:
                    pass
                finally:
                    self._safe_release(cap)
        return available or [0]

    def _configure_capture(self, cap: cv2.VideoCapture, width: int, height: int, fps: int) -> None:
        """Apply optimal webcam properties (MJPG, HD resolution, FPS, low buffer, autofocus, AWB)."""
        try:
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        except Exception:
            pass
        for prop, val in (
            (cv2.CAP_PROP_FRAME_WIDTH, width),
            (cv2.CAP_PROP_FRAME_HEIGHT, height),
            (cv2.CAP_PROP_FPS, fps),
            (cv2.CAP_PROP_BUFFERSIZE, 1),
            (cv2.CAP_PROP_AUTOFOCUS, 1),
            (cv2.CAP_PROP_AUTO_WB, 1),
            (cv2.CAP_PROP_BACKLIGHT, 1),
        ):
            try:
                cap.set(prop, val)
            except Exception:
                pass

    def _open_with_fallback(self, camera_index: int, width: int, height: int, fps: int) -> cv2.VideoCapture | None:
        backends = (cv2.CAP_DSHOW, cv2.CAP_MSMF, cv2.CAP_ANY) if OS == "Windows" else (cv2.CAP_ANY,)
        for backend in backends:
            cap = None
            try:
                cap = cv2.VideoCapture(camera_index, backend)
                if not cap or not cap.isOpened():
                    self._safe_release(cap)
                    continue
            except Exception:
                self._safe_release(cap)
                continue

            self._configure_capture(cap, width, height, fps)

            got_frame = False
            for _ in range(8):
                ok, frame = cap.read()
                if ok and frame is not None and frame.size > 0 and float(np.mean(frame)) > 3.0:
                    got_frame = True
                    break
                time.sleep(0.03)

            if got_frame:
                actual_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
                actual_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
                self.actual_resolution = (actual_w, actual_h)
                return cap

            ok, frame = cap.read()
            if ok and frame is not None and frame.size > 0:
                actual_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
                actual_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
                self.actual_resolution = (actual_w, actual_h)
                return cap

            self._safe_release(cap)
        return None

    def _grab_loop(self) -> None:
        """Continuously drain webcam buffer so detection always sees the newest sensor frame."""
        while not self._grab_stop.is_set():
            cap = self.cap
            if cap is None or not cap.isOpened():
                self._consecutive_failures += 1
                if self._consecutive_failures >= 15:
                    self._attempt_recover()
                time.sleep(0.05)
                continue

            ok, frame = cap.read()
            if ok and frame is not None and frame.size > 0:
                now = time.monotonic()
                self._consecutive_failures = 0
                with self._frame_lock:
                    self._prev_raw = self._latest_raw
                    self._latest_raw = frame
                    self._latest_frame_id += 1
                    self._last_frame_ts = now
                    self._fps_times.append(now)
                    if len(self._fps_times) >= 2:
                        span = self._fps_times[-1] - self._fps_times[0]
                        if span > 0:
                            self.actual_fps = (len(self._fps_times) - 1) / span
            else:
                self._consecutive_failures += 1
                if self._consecutive_failures >= 25:
                    self._attempt_recover()
                time.sleep(0.02)

    def start(self, camera_index: int = 0, width: int = 1280, height: int = 720, fps: int = 30) -> bool:
        """Open the webcam capture device with HD/MJPG settings, warmup, and live grabber thread."""
        with self._lock:
            self.stop()
            self.camera_index = int(camera_index)
            self.capture_width = int(width)
            self.capture_height = int(height)
            self.capture_fps = int(fps)
            self._consecutive_failures = 0
            self._motion_history.clear()

            cap = self._open_with_fallback(self.camera_index, self.capture_width, self.capture_height, self.capture_fps)
            if cap is None:
                self.cap = None
                self.is_running = False
                self.actual_resolution = (0, 0)
                self.actual_fps = 0.0
                self.last_error = f"Unable to open camera #{camera_index}"
                return False

            self.cap = cap
            self.is_running = True
            self.last_error = None
            with self._frame_lock:
                self._latest_raw = None
                self._prev_raw = None
                self._latest_frame_id = 0
                self._last_consumed_frame_id = 0
                self._last_frame_ts = time.monotonic()
                self._fps_times.clear()

            self._grab_stop.clear()
            self._grab_thread = threading.Thread(target=self._grab_loop, daemon=True)
            self._grab_thread.start()
            return True

    def stop(self) -> None:
        """Stop the grabber thread and release the webcam capture device."""
        with self._lock:
            self.is_running = False
            self._grab_stop.set()
            grab_t = self._grab_thread
            self._grab_thread = None

        if grab_t is not None and grab_t.is_alive():
            grab_t.join(timeout=1.5)

        with self._lock:
            self._consecutive_failures = 0
            self._motion_history.clear()
            self.actual_fps = 0.0
            with self._frame_lock:
                self._latest_raw = None
                self._prev_raw = None
            if self.cap is not None:
                try:
                    self.cap.release()
                except Exception:
                    pass
                self.cap = None

    def close(self) -> None:
        """Release camera and MediaPipe detector resources."""
        with self._lock:
            self.stop()
            if self.detector is not None:
                try:
                    self.detector.close()
                except Exception:
                    pass
                self.detector = None
            self.eye_tracker.close()

    def _next_timestamp_ms(self) -> int:
        now_ms = time.monotonic_ns() // 1_000_000
        ts = max(now_ms, self._last_timestamp_ms + 1)
        self._last_timestamp_ms = ts
        return ts

    def _attempt_recover(self) -> bool:
        now = time.monotonic()
        if (now - self._last_recovery_attempt) < 3.0:
            return False
        self._last_recovery_attempt = now
        if self.cap is not None:
            try:
                self.cap.release()
            except Exception:
                pass
            self.cap = None
        cap = self._open_with_fallback(self.camera_index, self.capture_width, self.capture_height, self.capture_fps)
        if cap is not None:
            self.cap = cap
            self._consecutive_failures = 0
            self.last_error = None
            return True
        return False

    def get_frame(self, force_landmarks: bool = False) -> DetectionResult:
        """Read newest grabbed frame, enhance clarity, run downscaled detection, and verify identity."""
        with self._lock:
            if not self.is_running:
                return DetectionResult(camera_ok=False, error="Camera not running")
            if self.detector is None:
                return DetectionResult(camera_ok=False, error="Face detector unavailable")

        # Wait briefly for a fresh frame if grabber just started or hasn't delivered a new one yet
        deadline = time.monotonic() + 0.25
        raw_image = None
        prev_image = None
        fps_now = 0.0
        while time.monotonic() < deadline:
            with self._frame_lock:
                if self._latest_raw is not None and (
                    self._latest_frame_id != self._last_consumed_frame_id or (time.monotonic() - self._last_frame_ts) < 0.5
                ):
                    raw_image = self._latest_raw.copy()
                    prev_image = None if self._prev_raw is None else self._prev_raw
                    self._last_consumed_frame_id = self._latest_frame_id
                    fps_now = self.actual_fps
                    break
            time.sleep(0.01)

        if raw_image is None:
            return DetectionResult(camera_ok=False, error="Failed to read frame")

        image, mean_luma, lighting_mode = enhance_capture_frame(
            raw_image,
            enabled=self.enhance_low_light,
            prev_bgr=prev_image,
        )
        img_h, img_w = image.shape[:2]

        scale_x = 1.0
        scale_y = 1.0
        if img_w > 480:
            det_w = 480
            det_h = max(1, int(round(img_h * (det_w / img_w))))
            det_bgr = cv2.resize(image, (det_w, det_h), interpolation=cv2.INTER_AREA)
            scale_x = img_w / det_w
            scale_y = img_h / det_h
        else:
            det_bgr = image

        with self._lock:
            if self.detector is None:
                return DetectionResult(camera_ok=False, error="Face detector unavailable")
            try:
                image_rgb = cv2.cvtColor(det_bgr, cv2.COLOR_BGR2RGB)
                mp_image = mp.Image(image_format=mp.ImageFormat.SRGB, data=image_rgb)
                timestamp_ms = self._next_timestamp_ms()
                detection_result = self.detector.detect_for_video(mp_image, timestamp_ms)
            except Exception as exc:
                return DetectionResult(
                    frame=image,
                    camera_ok=True,
                    error=f"Detection error: {exc}",
                    brightness=mean_luma,
                    lighting_mode=lighting_mode,
                    capture_fps=fps_now,
                )

            detections = detection_result.detections or []
            num_faces = len(detections)
            boxes: list[tuple[int, int, int, int]] = []
            aligned_crops: list[np.ndarray] = []
            is_authorized = False
            matched_label: int | None = None
            best_confidence = 999.0

            gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if (self.is_trained and num_faces > 0) else None

            for detection in detections:
                bbox = detection.bounding_box
                bx = max(0, int(round(bbox.origin_x * scale_x)))
                by = max(0, int(round(bbox.origin_y * scale_y)))
                bw = max(0, min(int(round(bbox.width * scale_x)), img_w - bx))
                bh = max(0, min(int(round(bbox.height * scale_y)), img_h - by))
                boxes.append((bx, by, bw, bh))
                kps = getattr(detection, "keypoints", None)
                aligned_bgr = align_face_crop_bgr(image, (bx, by, bw, bh), keypoints=kps, size=112)
                aligned_crops.append(aligned_bgr)

                if self.is_trained and gray is not None and bw > 20 and bh > 20:
                    face_crop = gray[by : by + bh, bx : bx + bw]
                    try:
                        pred_lbl, conf = self._predict_identity(aligned_bgr, face_crop)
                        if conf < best_confidence:
                            best_confidence = conf
                            if pred_lbl is not None:
                                matched_label = pred_lbl
                        if pred_lbl is not None:
                            is_authorized = True
                    except Exception:
                        pass

            if not self.is_trained and num_faces > 0:
                is_authorized = True

            eye_metrics = None
            if (self.eye_tracking_enabled or force_landmarks) and num_faces == 1:
                eye_metrics = self.eye_tracker.process_rgb(mp_image, img_w, img_h)

            motion_live = self._evaluate_liveness(boxes, img_w, img_h)
            blink_live = bool(eye_metrics and eye_metrics.detected and eye_metrics.blink_count > 0)
            liveness_ok = motion_live or blink_live

        return DetectionResult(
            frame=image,
            num_faces=num_faces,
            boxes=boxes,
            is_authorized=is_authorized,
            matched_label=matched_label,
            best_confidence=best_confidence,
            camera_ok=True,
            error=None,
            brightness=mean_luma,
            liveness_ok=liveness_ok,
            lighting_mode=lighting_mode,
            capture_fps=fps_now,
            eye_metrics=eye_metrics,
            aligned_crops=aligned_crops,
        )
