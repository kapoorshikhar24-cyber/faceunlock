"""Multi-user biometric profile storage and sample management."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
from pathlib import Path
import re
import shutil
import threading
from typing import Any

import cv2
import numpy as np

from .config import PROFILES_DIR

ANGLE_STAGES: tuple[str, ...] = ("center", "left", "right", "up", "down")


@dataclass
class UserProfile:
    """Registered user profile metadata."""

    id: str
    label_id: int
    name: str
    role: str = "Owner"
    created_at: str = ""
    angles: list[str] = field(default_factory=list)
    samples_count: int = 0
    active: bool = True
    avatar_rel: str = ""
    windows_account: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> UserProfile:
        return cls(
            id=str(raw["id"]),
            label_id=int(raw["label_id"]),
            name=str(raw.get("name", "User")),
            role=str(raw.get("role", "Authorized")),
            created_at=str(raw.get("created_at", "")),
            angles=list(raw.get("angles", [])),
            samples_count=int(raw.get("samples_count", 0)),
            active=bool(raw.get("active", True)),
            avatar_rel=str(raw.get("avatar_rel", "")),
            windows_account=str(raw.get("windows_account", "")),
        )


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
    return slug or "user"


class ProfileStore:
    """Persists user profiles, face sample crops, and avatar thumbnails on disk."""

    def __init__(self, profiles_dir: Path = PROFILES_DIR) -> None:
        self.profiles_dir = Path(profiles_dir)
        self.index_path = self.profiles_dir / "profiles.json"
        self._lock = threading.RLock()
        self.profiles: list[UserProfile] = []
        self.load()

    def load(self) -> list[UserProfile]:
        with self._lock:
            self.profiles = []
            if self.index_path.exists():
                try:
                    raw = json.loads(self.index_path.read_text(encoding="utf-8"))
                    if isinstance(raw, list):
                        self.profiles = [UserProfile.from_dict(item) for item in raw if isinstance(item, dict)]
                except Exception as exc:
                    print(f"[FaceGuard] Failed to read profiles index: {exc}")
            return list(self.profiles)

    def save(self) -> None:
        with self._lock:
            self.profiles_dir.mkdir(parents=True, exist_ok=True)
            data = [p.to_dict() for p in self.profiles]
            self.index_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def is_first_run(self) -> bool:
        with self._lock:
            return len(self.profiles) == 0

    def list_profiles(self) -> list[UserProfile]:
        with self._lock:
            return list(self.profiles)

    def get_by_id(self, profile_id: str) -> UserProfile | None:
        with self._lock:
            return next((p for p in self.profiles if p.id == profile_id), None)

    def get_by_label(self, label_id: int) -> UserProfile | None:
        with self._lock:
            return next((p for p in self.profiles if p.label_id == label_id and p.active), None)

    def _next_label_id(self) -> int:
        used = {p.label_id for p in self.profiles}
        candidate = 1
        while candidate in used:
            candidate += 1
        return candidate

    def _unique_id(self, name: str) -> str:
        base = _slugify(name)
        used = {p.id for p in self.profiles}
        if base not in used:
            return base
        idx = 2
        while f"{base}_{idx}" in used:
            idx += 1
        return f"{base}_{idx}"

    def save_profile_samples(
        self,
        *,
        name: str,
        normalized_crops: list[np.ndarray],
        angles: list[str],
        avatar_bgr: np.ndarray | None = None,
        profile_id: str | None = None,
        append: bool = False,
        windows_account: str | None = None,
    ) -> UserProfile:
        """Create or update a user profile with normalized face sample crops (BGR or grayscale)."""
        clean_name = name.strip()[:40] or "Owner"
        clean_win = "" if windows_account is None else windows_account.strip()[:80]
        with self._lock:
            existing = self.get_by_id(profile_id) if profile_id else None
            if existing is None:
                pid = self._unique_id(clean_name)
                label_id = self._next_label_id()
                role = "Owner" if len(self.profiles) == 0 else "Authorized"
                profile = UserProfile(
                    id=pid,
                    label_id=label_id,
                    name=clean_name,
                    role=role,
                    created_at=datetime.now().strftime("%Y-%m-%d %H:%M"),
                    angles=list(dict.fromkeys(angles)),
                    samples_count=0,
                    active=True,
                    windows_account=clean_win,
                )
                self.profiles.append(profile)
            else:
                profile = existing
                profile.name = clean_name
                if windows_account is not None:
                    profile.windows_account = clean_win
                if append:
                    profile.angles = list(dict.fromkeys([*profile.angles, *angles]))
                else:
                    profile.angles = list(dict.fromkeys(angles))

            user_dir = self.profiles_dir / profile.id
            samples_dir = user_dir / "samples"
            if not append and samples_dir.exists():
                shutil.rmtree(samples_dir, ignore_errors=True)
            samples_dir.mkdir(parents=True, exist_ok=True)

            existing_files = sorted(samples_dir.glob("*.png")) if append else []
            start_idx = len(existing_files)
            written = 0
            for idx, crop in enumerate(normalized_crops):
                if crop is None or crop.size == 0:
                    continue
                out_path = samples_dir / f"s_{start_idx + idx:04d}.png"
                if cv2.imwrite(str(out_path), crop):
                    written += 1

            profile.samples_count = len(list(samples_dir.glob("*.png")))

            if avatar_bgr is not None and avatar_bgr.size > 0:
                thumb = cv2.resize(avatar_bgr, (160, 160), interpolation=cv2.INTER_AREA)
                avatar_path = user_dir / "avatar.jpg"
                if cv2.imwrite(str(avatar_path), thumb, [cv2.IMWRITE_JPEG_QUALITY, 90]):
                    profile.avatar_rel = f"{profile.id}/avatar.jpg"

            self.save()
            return profile

    def set_active(self, profile_id: str, active: bool) -> bool:
        with self._lock:
            prof = self.get_by_id(profile_id)
            if prof is None:
                return False
            prof.active = bool(active)
            self.save()
            return True

    def set_windows_account(self, profile_id: str, windows_account: str) -> bool:
        with self._lock:
            prof = self.get_by_id(profile_id)
            if prof is None:
                return False
            prof.windows_account = windows_account.strip()[:80]
            self.save()
            return True

    def delete_profile(self, profile_id: str) -> bool:
        with self._lock:
            prof = self.get_by_id(profile_id)
            if prof is None:
                return False
            self.profiles = [p for p in self.profiles if p.id != profile_id]
            user_dir = self.profiles_dir / profile_id
            if user_dir.exists():
                shutil.rmtree(user_dir, ignore_errors=True)
            self.save()
            return True

    def collect_training_dataset(self) -> tuple[list[np.ndarray], list[int]]:
        """Load all active users' face crops and integer label IDs for LBPH training."""
        images: list[np.ndarray] = []
        labels: list[int] = []
        with self._lock:
            for prof in self.profiles:
                if not prof.active:
                    continue
                samples_dir = self.profiles_dir / prof.id / "samples"
                if not samples_dir.exists():
                    continue
                for img_path in sorted(samples_dir.glob("*.png")):
                    sample = cv2.imread(str(img_path), cv2.IMREAD_UNCHANGED)
                    if sample is not None and sample.size > 0:
                        images.append(sample)
                        labels.append(prof.label_id)
        return images, labels

    def get_avatar_path(self, profile_id: str) -> Path | None:
        with self._lock:
            prof = self.get_by_id(profile_id)
            if prof is None or not prof.avatar_rel:
                return None
            target = (self.profiles_dir / prof.avatar_rel).resolve()
            if target.is_file() and str(target).startswith(str(self.profiles_dir.resolve())):
                return target
            return None

    def to_public_list(self) -> list[dict[str, Any]]:
        with self._lock:
            items = []
            for p in self.profiles:
                d = p.to_dict()
                d["avatar_url"] = f"/api/profiles/{p.id}/avatar" if p.avatar_rel else ""
                items.append(d)
            return items
