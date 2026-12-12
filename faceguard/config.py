"""Configuration, paths, theme palette, and PIN management for FaceGuard."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_FILE = BASE_DIR / "face_guard_config.json"
TRAINING_DATA = BASE_DIR / "face_model.xml"
MODEL_PATH = BASE_DIR / "face_detector.tflite"
LANDMARKER_MODEL_PATH = BASE_DIR / "face_landmarker.task"
SFACE_MODEL_PATH = BASE_DIR / "face_recognition_sface_2021dec.onnx"
SFACE_EMBEDDINGS_PATH = BASE_DIR / "face_embeddings.npz"
LOGS_DIR = BASE_DIR / "logs"
INTRUDER_DIR = LOGS_DIR / "intruders"
PROFILES_DIR = BASE_DIR / "profiles"

# Deep Space Cyber color palette
COLORS = {
    "bg": "#0B0F19",
    "card": "#161B22",
    "card_dark": "#0E121B",
    "accent": "#00F5FF",
    "accent_hov": "#00C7D1",
    "emerald": "#10B981",
    "warn": "#FFB800",
    "critical": "#FF3B3B",
    "text": "#E6EDF3",
    "text_dim": "#8B949E",
    "border": "#242B38",
}

DEFAULT_CONFIG: dict[str, Any] = {
    "grace_period": 5,
    "auto_start": False,
    "show_preview": True,
    "privacy_mode": True,
    "identity_only": True,
    "lock_mode": "shield",
    "sensitivity": 0.5,
    "match_threshold": 85.0,
    "security_pin": "1234",
    "override_duration": 60,
    "hybrid_escalate_seconds": 45,
    "camera_index": 0,
    "enhance_low_light": True,
    "liveness_check": True,
    "log_intruders": True,
    "face_unlock_on_open": True,
    "eye_tracking": True,
    "gaze_lock": False,
    "capture_width": 1280,
    "capture_height": 720,
    "capture_fps": 30,
    "theme": "light",
}


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def sanitize_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Merge user configuration with defaults and clamp values to safe ranges."""
    merged = dict(DEFAULT_CONFIG)
    if isinstance(raw, dict):
        merged.update(raw)

    try:
        merged["grace_period"] = int(_clamp(float(merged.get("grace_period", 5)), 1, 60))
    except (TypeError, ValueError):
        merged["grace_period"] = DEFAULT_CONFIG["grace_period"]

    try:
        merged["sensitivity"] = round(float(_clamp(float(merged.get("sensitivity", 0.5)), 0.1, 0.9)), 2)
    except (TypeError, ValueError):
        merged["sensitivity"] = DEFAULT_CONFIG["sensitivity"]

    try:
        merged["match_threshold"] = round(float(_clamp(float(merged.get("match_threshold", 85.0)), 35.0, 140.0)), 1)
    except (TypeError, ValueError):
        merged["match_threshold"] = DEFAULT_CONFIG["match_threshold"]

    try:
        merged["override_duration"] = int(_clamp(float(merged.get("override_duration", 60)), 5, 600))
    except (TypeError, ValueError):
        merged["override_duration"] = DEFAULT_CONFIG["override_duration"]

    try:
        merged["hybrid_escalate_seconds"] = int(_clamp(float(merged.get("hybrid_escalate_seconds", 45)), 10, 600))
    except (TypeError, ValueError):
        merged["hybrid_escalate_seconds"] = DEFAULT_CONFIG["hybrid_escalate_seconds"]

    try:
        merged["camera_index"] = max(0, int(merged.get("camera_index", 0)))
    except (TypeError, ValueError):
        merged["camera_index"] = 0

    try:
        merged["capture_width"] = int(_clamp(float(merged.get("capture_width", 1280)), 320, 3840))
    except (TypeError, ValueError):
        merged["capture_width"] = DEFAULT_CONFIG["capture_width"]

    try:
        merged["capture_height"] = int(_clamp(float(merged.get("capture_height", 720)), 240, 2160))
    except (TypeError, ValueError):
        merged["capture_height"] = DEFAULT_CONFIG["capture_height"]

    try:
        merged["capture_fps"] = int(_clamp(float(merged.get("capture_fps", 30)), 5, 60))
    except (TypeError, ValueError):
        merged["capture_fps"] = DEFAULT_CONFIG["capture_fps"]

    for bool_key in (
        "auto_start",
        "show_preview",
        "privacy_mode",
        "identity_only",
        "enhance_low_light",
        "liveness_check",
        "log_intruders",
        "face_unlock_on_open",
        "eye_tracking",
        "gaze_lock",
    ):
        merged[bool_key] = bool(merged.get(bool_key, DEFAULT_CONFIG[bool_key]))

    mode = str(merged.get("lock_mode", "shield")).strip().lower()
    merged["lock_mode"] = mode if mode in ("shield", "hybrid", "native") else "shield"

    theme = str(merged.get("theme", DEFAULT_CONFIG["theme"])).strip().lower()
    merged["theme"] = theme if theme in ("light", "dark") else "light"

    if isinstance(merged.get("security_pin_hash"), str) and isinstance(merged.get("security_pin_salt"), str):
        merged.pop("security_pin", None)

    return merged


def load_config(config_path: Path = CONFIG_FILE) -> dict[str, Any]:
    """Load configuration from JSON, falling back cleanly to defaults."""
    if config_path.exists():
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return sanitize_config(data)
        except Exception as exc:
            print(f"[FaceGuard] Failed to read config, using defaults: {exc}")
    return sanitize_config(None)


def save_config(config: dict[str, Any], config_path: Path = CONFIG_FILE) -> bool:
    """Persist sanitized configuration to disk without plaintext PIN."""
    try:
        clean = sanitize_config(config)
        if not (isinstance(clean.get("security_pin_hash"), str) and isinstance(clean.get("security_pin_salt"), str)):
            raw_pin = str(clean.get("security_pin", DEFAULT_CONFIG["security_pin"])).strip()
            if is_valid_pin(raw_pin):
                set_pin_in_config(clean, raw_pin)
            else:
                set_pin_in_config(clean, str(DEFAULT_CONFIG["security_pin"]))
        clean.pop("security_pin", None)
        config_path.parent.mkdir(parents=True, exist_ok=True)
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(clean, f, indent=2)
        return True
    except Exception as exc:
        print(f"[FaceGuard] Error saving config: {exc}")
        return False


def is_valid_pin(pin: str) -> bool:
    """Validate that a PIN consists of 4 to 12 numeric digits."""
    stripped = pin.strip()
    return stripped.isdigit() and 4 <= len(stripped) <= 12


def _hash_pin(pin: str, salt_hex: str) -> str:
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        pin.encode("utf-8"),
        bytes.fromhex(salt_hex),
        100_000,
    )
    return digest.hex()


def set_pin_in_config(config: dict[str, Any], new_pin: str) -> None:
    """Store a salted PBKDF2 hash of the new PIN and clear any legacy plaintext PIN."""
    salt_hex = os.urandom(16).hex()
    config["security_pin_salt"] = salt_hex
    config["security_pin_hash"] = _hash_pin(new_pin.strip(), salt_hex)
    config.pop("security_pin", None)


def verify_pin_in_config(config: dict[str, Any], entered_pin: str) -> bool:
    """Verify entered PIN against hashed PIN (or legacy plaintext PIN if not yet rotated)."""
    candidate = entered_pin.strip()
    if not candidate:
        return False

    pin_hash = config.get("security_pin_hash")
    pin_salt = config.get("security_pin_salt")
    if isinstance(pin_hash, str) and isinstance(pin_salt, str):
        try:
            candidate_hash = _hash_pin(candidate, pin_salt)
            return hmac.compare_digest(candidate_hash, pin_hash)
        except ValueError:
            return False

    legacy_pin = str(config.get("security_pin", DEFAULT_CONFIG["security_pin"]))
    return hmac.compare_digest(candidate, legacy_pin)
