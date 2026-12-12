"""Comprehensive unit tests for FaceGuard v3."""

from __future__ import annotations

import json
from pathlib import Path
import time
import urllib.error
import urllib.request

import numpy as np
import pytest

from faceguard.app import FaceGuardApp
from faceguard.config import (
    CONFIG_FILE,
    LANDMARKER_MODEL_PATH,
    MODEL_PATH,
    PROFILES_DIR,
    TRAINING_DATA,
    is_valid_pin,
    load_config,
    sanitize_config,
    save_config,
    set_pin_in_config,
    verify_pin_in_config,
)
from faceguard.engine import DetectionResult, FaceEngine, assess_face_quality, enhance_capture_frame
from faceguard.eye_tracker import EyeMetrics, EyeTracker, classify_head_pose, compute_ear, estimate_gaze_direction
from faceguard.logon_pipe import (
    DLL_BUILD_PATH,
    LogonPipeServer,
    get_credential_provider_status,
    is_pipe_available,
)
from faceguard.platform_utils import OS, get_monitor_rects
from faceguard.profiles import ANGLE_STAGES, ProfileStore
from faceguard.state import SecurityStateMachine


def _isolate_app(tmp_path: Path, monkeypatch, initial_cfg: dict | None = None):
    tmp_cfg = tmp_path / "fg_cfg.json"
    if initial_cfg is not None:
        save_config(initial_cfg, tmp_cfg)
    tmp_profiles = tmp_path / "profiles"
    tmp_model = tmp_path / "face_model.xml"
    monkeypatch.setattr("faceguard.app.save_config", lambda cfg: save_config(cfg, tmp_cfg))
    monkeypatch.setattr("faceguard.app.load_config", lambda: load_config(tmp_cfg))
    monkeypatch.setattr("faceguard.app.ProfileStore", lambda: ProfileStore(tmp_profiles))
    orig_engine = FaceEngine

    def _patched_engine(*args, **kwargs):
        kwargs.setdefault("training_data_path", tmp_model)
        return orig_engine(*args, **kwargs)

    monkeypatch.setattr("faceguard.app.FaceEngine", _patched_engine)


def test_config_paths_point_to_workspace_root():
    assert CONFIG_FILE.name == "face_guard_config.json"
    assert MODEL_PATH.name == "face_detector.tflite"
    assert TRAINING_DATA.name == "face_model.xml"
    assert PROFILES_DIR.name == "profiles"
    assert CONFIG_FILE.parent == MODEL_PATH.parent == TRAINING_DATA.parent == PROFILES_DIR.parent


def test_sanitize_config_clamps_and_validates():
    cleaned = sanitize_config(
        {
            "grace_period": 999,
            "sensitivity": -2.0,
            "match_threshold": 500,
            "override_duration": 1,
            "lock_mode": "INVALID",
            "camera_index": -3,
            "theme": "BLUE",
        }
    )
    assert cleaned["grace_period"] == 60
    assert cleaned["sensitivity"] == 0.1
    assert cleaned["match_threshold"] == 140.0
    assert cleaned["override_duration"] == 5
    assert cleaned["lock_mode"] == "shield"
    assert cleaned["camera_index"] == 0
    assert cleaned["face_unlock_on_open"] is True
    assert cleaned["eye_tracking"] is True
    assert cleaned["theme"] == "light"
    assert sanitize_config({"theme": "dark"})["theme"] == "dark"


def test_config_roundtrip_and_pin_hashing(tmp_path: Path):
    cfg_path = tmp_path / "cfg.json"
    cfg = load_config(cfg_path)
    assert verify_pin_in_config(cfg, "1234")
    assert is_valid_pin("120502")
    assert not is_valid_pin("123")
    assert not is_valid_pin("abcd")

    set_pin_in_config(cfg, "987654")
    assert "security_pin" not in cfg
    assert verify_pin_in_config(cfg, "987654")
    assert not verify_pin_in_config(cfg, "1234")

    assert save_config(cfg, cfg_path)
    reloaded = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "security_pin" not in reloaded
    assert verify_pin_in_config(reloaded, "987654")

    # Even saving an unmodified default config never writes plaintext security_pin
    default_path = tmp_path / "default_cfg.json"
    assert save_config(load_config(default_path), default_path)
    raw_default = json.loads(default_path.read_text(encoding="utf-8"))
    assert "security_pin" not in raw_default
    assert verify_pin_in_config(raw_default, "1234")


def test_state_machine_grace_intruder_hybrid_and_gaze_lock():
    cfg = sanitize_config({"grace_period": 5, "privacy_mode": True, "identity_only": True, "lock_mode": "shield"})
    sm = SecurityStateMachine(now=100.0)
    assert sm.evaluate(num_faces=1, is_authorized=True, camera_ok=True, config=cfg, now=102.0).action == "present"
    assert sm.evaluate(num_faces=0, is_authorized=False, camera_ok=True, config=cfg, now=104.5).action == "countdown"
    d_lock = sm.evaluate(num_faces=0, is_authorized=False, camera_ok=True, config=cfg, now=107.0)
    assert d_lock.action == "lock" and d_lock.is_intruder is False

    # Hybrid escalation & native sync
    h_cfg = sanitize_config({"lock_mode": "hybrid", "hybrid_escalate_seconds": 30, "liveness_check": True})
    sm2 = SecurityStateMachine(now=0.0)
    sm2.trigger_manual_lock(now=10.0, use_shield=True)
    assert sm2.evaluate(num_faces=1, is_authorized=True, camera_ok=True, config=h_cfg, now=15.0, liveness_ok=False).action == "verifying_liveness"
    assert sm2.evaluate(num_faces=0, is_authorized=False, camera_ok=True, config=h_cfg, now=41.0).action == "escalate_native"
    assert sm2.evaluate(num_faces=0, is_authorized=False, camera_ok=True, config=h_cfg, now=42.0, os_locked=True).action == "locked_native"
    assert sm2.evaluate(num_faces=0, is_authorized=False, camera_ok=True, config=h_cfg, now=45.0, os_locked=False).action == "native_unlocked"

    # Gaze away countdown
    g_cfg = sanitize_config({"grace_period": 4, "eye_tracking": True, "gaze_lock": True})
    sm3 = SecurityStateMachine(now=0.0)
    assert sm3.evaluate(num_faces=1, is_authorized=True, camera_ok=True, config=g_cfg, now=1.0, looking_at_screen=True).action == "present"
    d_away = sm3.evaluate(num_faces=1, is_authorized=True, camera_ok=True, config=g_cfg, now=3.0, looking_at_screen=False)
    assert d_away.action == "countdown" and d_away.reason == "LOOKING AWAY"


def test_enhance_capture_and_quality_checks():
    rng = np.random.default_rng(7)
    dark = np.empty((120, 160, 3), dtype=np.uint8)
    dark[:, :, 0] = rng.integers(35, 65, size=(120, 160), dtype=np.uint8)
    dark[:, :, 1] = rng.integers(15, 35, size=(120, 160), dtype=np.uint8)
    dark[:, :, 2] = rng.integers(12, 30, size=(120, 160), dtype=np.uint8)
    enhanced, luma_after, mode = enhance_capture_frame(dark, enabled=True, prev_bgr=dark.copy())
    assert enhanced.shape == dark.shape and mode == "LOW LIGHT BOOST"
    assert luma_after > float(np.mean(dark))

    assert assess_face_quality(np.full((25, 25), 120, dtype=np.uint8))[0] is False
    assert assess_face_quality(np.full((60, 60), 128, dtype=np.uint8))[0] is False
    checker = (np.indices((80, 80)).sum(axis=0) % 2 * 120 + 60).astype(np.uint8)
    assert assess_face_quality(checker)[0] is True


def test_eye_tracking_ear_gaze_and_head_pose():
    open_eye = [(0.0, 0.0), (10.0, 6.0), (20.0, 6.0), (30.0, 0.0), (20.0, -6.0), (10.0, -6.0)]
    closed_eye = [(0.0, 0.0), (10.0, 1.0), (20.0, 1.0), (30.0, 0.0), (20.0, -1.0), (10.0, -1.0)]
    assert compute_ear(open_eye) > 0.3
    assert compute_ear(closed_eye) < 0.1

    c1, c2, top, bot = (100.0, 100.0), (160.0, 100.0), (130.0, 90.0), (130.0, 110.0)
    assert estimate_gaze_direction((130.0, 100.0), c1, c2, top, bot)[2] == "CENTER"
    assert estimate_gaze_direction((110.0, 100.0), c1, c2, top, bot)[2] == "RIGHT"
    assert estimate_gaze_direction((150.0, 100.0), c1, c2, top, bot)[2] == "LEFT"

    assert classify_head_pose(0.0, 0.05) == "center"
    assert classify_head_pose(0.18, 0.05) == "left"
    assert classify_head_pose(-0.18, 0.05) == "right"
    assert classify_head_pose(0.0, -0.05) == "up"
    assert classify_head_pose(0.0, 0.20) == "down"
    # Relative baseline calibration (e.g. tilted laptop webcam where neutral pitch=0.10)
    assert classify_head_pose(0.02, 0.10, base_yaw=0.0, base_pitch=0.10) == "center"
    assert classify_head_pose(0.02, 0.03, base_yaw=0.0, base_pitch=0.10) == "up"
    assert classify_head_pose(0.02, 0.17, base_yaw=0.0, base_pitch=0.10) == "down"

    if LANDMARKER_MODEL_PATH.exists():
        et = EyeTracker(LANDMARKER_MODEL_PATH)
        assert et.landmarker is not None
        et.close()


def test_profile_store_multi_user_and_engine_training(tmp_path: Path):
    store = ProfileStore(tmp_path / "profiles")
    assert store.is_first_run() is True

    rng = np.random.default_rng(42)
    crops1 = [rng.integers(30, 220, size=(120, 120), dtype=np.uint8) for _ in range(12)]
    avatar = rng.integers(30, 220, size=(100, 100, 3), dtype=np.uint8)
    p1 = store.save_profile_samples(
        name="Alice",
        normalized_crops=crops1,
        angles=list(ANGLE_STAGES),
        avatar_bgr=avatar,
    )
    assert p1.label_id == 1 and p1.role == "Owner" and p1.samples_count == 12
    assert store.is_first_run() is False
    assert store.get_avatar_path(p1.id) is not None

    crops2 = [rng.integers(50, 240, size=(120, 120), dtype=np.uint8) for _ in range(10)]
    p2 = store.save_profile_samples(
        name="Bob",
        normalized_crops=crops2,
        angles=list(ANGLE_STAGES),
    )
    assert p2.label_id == 2 and p2.role == "Authorized"

    imgs, lbls = store.collect_training_dataset()
    assert len(imgs) == 22 and set(lbls) == {1, 2}

    # Disabling Bob excludes Bob's samples from training dataset
    assert store.set_active(p2.id, False) is True
    imgs_active, lbls_active = store.collect_training_dataset()
    assert len(imgs_active) == 12 and set(lbls_active) == {1}

    if MODEL_PATH.exists():
        eng = FaceEngine(model_path=MODEL_PATH, training_data_path=tmp_path / "model.xml")
        try:
            assert eng.retrain_from_dataset(imgs, lbls) is True
            assert eng.is_trained is True
        finally:
            eng.close()

    assert store.delete_profile(p2.id) is True
    assert len(store.list_profiles()) == 1


def test_first_time_all_angle_registration_and_web_apis(tmp_path: Path, monkeypatch):
    _isolate_app(tmp_path, monkeypatch, {"lock_mode": "native", "face_unlock_on_open": True})
    app = FaceGuardApp(port=0)
    try:
        base_url = app.start_server()

        # First run exposes first_run=True and empty profiles
        with urllib.request.urlopen(f"{base_url}/api/status", timeout=5) as resp:
            st = json.loads(resp.read().decode("utf-8"))
            assert st["first_run"] is True
            assert st["profiles_count"] == 0
            assert "security_pin" not in st["config"]

        with urllib.request.urlopen(f"{base_url}/api/profiles", timeout=5) as resp:
            pdata = json.loads(resp.read().decode("utf-8"))
            assert pdata["first_run"] is True
            assert pdata["profiles"] == []

        # Start 5-angle registration for new user profile
        monkeypatch.setattr(app, "start_monitoring", lambda: (True, "OK"))
        app.monitoring = True
        ok, _ = app.enroll_face(name="Aarav", pin="4321", append=False)
        assert ok is True

        # Feed crisp synthetic face frames for all 5 angles: center, left, right, up, down
        checker = (np.indices((140, 140)).sum(axis=0) % 2 * 110 + 65).astype(np.uint8)
        frame_bgr = np.stack([checker, checker, checker], axis=-1)
        t = time.monotonic()
        for idx, angle in enumerate(ANGLE_STAGES):
            for rep in range(7):
                t += 0.12
                res = DetectionResult(
                    frame=frame_bgr,
                    num_faces=1,
                    boxes=[(10, 10, 120, 120)],
                    camera_ok=True,
                    eye_metrics=EyeMetrics(detected=True, head_pose=angle),
                )
                app._process_enrollment_frame(res, t)

        # Wait briefly for background profile save & LBPH training thread
        deadline = time.monotonic() + 8.0
        while (app._enrolling or app.profile_store.is_first_run()) and time.monotonic() < deadline:
            time.sleep(0.05)

        profiles = app.profile_store.list_profiles()
        assert len(profiles) == 1
        assert profiles[0].name == "Aarav"
        assert profiles[0].angles == list(ANGLE_STAGES)
        assert profiles[0].samples_count == 35
        assert app.engine.is_trained is True
        assert verify_pin_in_config(app.config, "4321") is True

        # Profile & avatar endpoints work over HTTP
        with urllib.request.urlopen(f"{base_url}/api/profiles", timeout=5) as resp:
            pdata2 = json.loads(resp.read().decode("utf-8"))
            assert pdata2["first_run"] is False
            assert pdata2["profiles"][0]["name"] == "Aarav"
            avatar_url = pdata2["profiles"][0]["avatar_url"]
        with urllib.request.urlopen(f"{base_url}{avatar_url}", timeout=5) as resp:
            assert resp.status == 200 and len(resp.read()) > 100

        # Unauthenticated POST without X-FaceGuard-Token must be rejected (403)
        unauth_req = urllib.request.Request(
            f"{base_url}/api/lock",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(unauth_req, timeout=5)
        assert exc_info.value.code == 403

        # HTML embeds session token meta tag and default light theme attribute
        with urllib.request.urlopen(f"{base_url}/", timeout=5) as resp:
            index_html = resp.read().decode("utf-8")
            assert f'content="{app.api_token}"' in index_html
            assert 'data-theme="light"' in index_html
        with urllib.request.urlopen(f"{base_url}/lock.html", timeout=5) as resp:
            lock_html = resp.read().decode("utf-8")
            assert 'data-theme="light"' in lock_html

        # Single-angle targeted enrollment via /api/enroll (Look Down, Look Up, Look Left)
        for angle_name, yaw, pitch in (("down", 0.0, 0.16), ("up", 0.0, -0.05), ("left", 0.16, 0.05)):
            req = urllib.request.Request(
                f"{base_url}/api/enroll",
                data=json.dumps(
                    {
                        "name": "Aarav",
                        "profile_id": profiles[0].id,
                        "append": True,
                        "stages": [angle_name],
                    }
                ).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "X-FaceGuard-Token": app.api_token,
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert json.loads(resp.read().decode("utf-8"))["ok"] is True

            for _ in range(10):
                t += 0.12
                app._process_enrollment_frame(
                    DetectionResult(
                        frame=frame_bgr,
                        num_faces=1,
                        boxes=[(10, 10, 120, 120)],
                        camera_ok=True,
                        eye_metrics=EyeMetrics(detected=True, head_yaw=yaw, head_pitch=pitch, head_pose=angle_name),
                    ),
                    t,
                )
            deadline = time.monotonic() + 8.0
            while app._enrolling and time.monotonic() < deadline:
                time.sleep(0.05)

        assert app.profile_store.get_by_id(profiles[0].id).samples_count == 65

        # Backend shutdown sets shutting_down=True cleanly
        app.stop_event.set()
        with urllib.request.urlopen(f"{base_url}/api/status", timeout=5) as resp:
            assert json.loads(resp.read().decode("utf-8"))["shutting_down"] is True
    finally:
        app.request_shutdown()


def test_monitor_rects_on_windows():
    rects = get_monitor_rects()
    if OS == "Windows":
        assert len(rects) >= 1
        assert all(m.width > 0 and m.height > 0 for m in rects)


def test_credential_provider_dll_and_named_pipe():
    status = get_credential_provider_status()
    assert DLL_BUILD_PATH.is_file()
    assert status["dll_built"] is True

    if OS != "Windows":
        return

    import ctypes
    from ctypes import wintypes
    import os

    pipe_name = rf"\\.\pipe\FaceGuardTestPipe_{os.getpid()}"
    allow = {"name": "Aarav"}
    srv = LogonPipeServer(verify_callback=lambda _u: allow["name"], pipe_name=pipe_name)
    assert srv.start() is True
    try:
        k32 = ctypes.windll.kernel32
        k32.WaitNamedPipeW(pipe_name, 2000)

        def _query(msg: bytes) -> str:
            k32.WaitNamedPipeW(pipe_name, 2000)
            h = k32.CreateFileW(pipe_name, 0xC0000000, 0, None, 3, 0, None)
            assert h != wintypes.HANDLE(-1).value
            try:
                written = wintypes.DWORD(0)
                k32.WriteFile(h, msg, len(msg), ctypes.byref(written), None)
                buf = ctypes.create_string_buffer(256)
                read_b = wintypes.DWORD(0)
                k32.ReadFile(h, buf, 255, ctypes.byref(read_b), None)
                return buf.raw[: read_b.value].decode("utf-8").strip()
            finally:
                k32.CloseHandle(h)

        assert _query(b"VERIFY:Aarav\n") == "AUTHORIZED:Aarav"
        assert is_pipe_available(pipe_name) is True
        allow["name"] = None
        assert _query(b"VERIFY:Aarav\n") == "DENIED"
    finally:
        srv.stop()
    assert is_pipe_available(pipe_name) is False


def test_logon_service_pipe_verify_and_camera_handoff(tmp_path: Path, monkeypatch):
    _isolate_app(tmp_path, monkeypatch, {"lock_mode": "native", "face_unlock_on_open": True})

    # Desktop app must not hijack pipe if SYSTEM LogonService already owns it
    monkeypatch.setattr("faceguard.app.is_pipe_available", lambda: True)
    app = FaceGuardApp(port=0)
    try:
        app.start_server()
        assert app.logon_pipe.is_running is False

        # LogonService keeps camera active across miss, then releases immediately on match
        app._is_logon_service = True
        app._pipe_verify_timeout = 0.15
        app.engine.is_trained = True

        cam_calls = {"start": 0, "stop": 0}
        monkeypatch.setattr(app, "_start_camera_capture", lambda: (cam_calls.__setitem__("start", cam_calls["start"] + 1) or True, "OK"))
        monkeypatch.setattr(app.engine, "stop", lambda: cam_calls.__setitem__("stop", cam_calls["stop"] + 1))

        assert app.verify_for_logon_pipe("Owner") is None
        assert cam_calls["start"] == 1
        assert app.monitoring is True
        assert cam_calls["stop"] == 0

        app._last_pipe_auth = (time.monotonic(), "Shikhar")
        assert app.verify_for_logon_pipe("Owner") == "Shikhar"
        assert app.monitoring is False
        assert cam_calls["stop"] == 1

        # Desktop app hands off camera while Windows workstation is locked and resumes after unlock
        app._is_logon_service = False
        app.monitoring = True
        app._paused_for_os_lock = False
        locked_state = {"locked": True}
        monkeypatch.setattr("faceguard.app.is_workstation_locked", lambda: locked_state["locked"])
        monkeypatch.setattr(app.engine, "get_frame", lambda force_landmarks=False: DetectionResult(camera_ok=True))

        t_loop = app._det_thread
        assert t_loop.is_alive()
        deadline = time.monotonic() + 2.0
        while not app._paused_for_os_lock and time.monotonic() < deadline:
            time.sleep(0.05)
        assert app._paused_for_os_lock is True
        assert cam_calls["stop"] >= 2

        starts_before = cam_calls["start"]
        locked_state["locked"] = False
        deadline = time.monotonic() + 2.0
        while app._paused_for_os_lock and time.monotonic() < deadline:
            time.sleep(0.05)
        assert app._paused_for_os_lock is False
        assert cam_calls["start"] > starts_before
    finally:
        app.request_shutdown()


def test_sface_embeddings_pin_lockout_and_multimonitor_shield(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace
    import cv2
    from faceguard.config import SFACE_MODEL_PATH
    from faceguard.engine import align_face_crop_bgr
    from faceguard.platform_utils import MonitorRect
    from faceguard.shield import BiometricLockShield

    # 1. SFace 128-D training, matching & eye alignment when model is available
    rng = np.random.default_rng(123)
    base_face = rng.integers(40, 210, size=(120, 120, 3), dtype=np.uint8)
    samples = [np.clip(base_face.astype(np.int16) + rng.integers(-8, 9, size=base_face.shape), 0, 255).astype(np.uint8) for _ in range(12)]
    aligned = align_face_crop_bgr(
        base_face,
        (10, 10, 90, 90),
        keypoints=[SimpleNamespace(x=0.35, y=0.4), SimpleNamespace(x=0.65, y=0.45)],
        size=112,
    )
    assert aligned.shape == (112, 112, 3)

    if MODEL_PATH.exists() and SFACE_MODEL_PATH.exists():
        eng = FaceEngine(
            model_path=MODEL_PATH,
            training_data_path=tmp_path / "m.xml",
            sface_model_path=SFACE_MODEL_PATH,
        )
        try:
            assert eng.train_face(samples, labels=[1] * len(samples)) is True
            assert eng.recognition_backend == "SFace-128D"
            lbl, dist = eng._predict_identity(cv2.resize(base_face, (112, 112)), cv2.cvtColor(base_face, cv2.COLOR_BGR2GRAY))
            assert lbl == 1 and dist < eng.match_threshold
        finally:
            eng.close()

    # 2. PIN brute-force lockout + per-user Windows binding
    _isolate_app(tmp_path, monkeypatch, {"lock_mode": "shield"})
    app = FaceGuardApp(port=0)
    try:
        base_url = app.start_server()
        for idx in range(4):
            ok, _msg, lockout = app.unlock_with_pin_status("9999")
            assert ok is False and lockout == 0
        ok5, msg5, lockout5 = app.unlock_with_pin_status("9999")
        assert ok5 is False and lockout5 == 30
        assert "Locked" in msg5

        req_pin = urllib.request.Request(
            f"{base_url}/api/unlock_pin",
            data=json.dumps({"pin": "1234"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-FaceGuard-Token": app.api_token},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_pin:
            urllib.request.urlopen(req_pin, timeout=5)
        assert exc_pin.value.code == 429

        # Per-user Windows account binding filter
        assert app._windows_user_matches("kapoo", "SHIKHAR\\kapoo") is True
        assert app._windows_user_matches("alice@outlook.com", "MicrosoftAccount\\alice@outlook.com") is True
        assert app._windows_user_matches("alice", "SHIKHAR\\kapoo") is False
    finally:
        app.request_shutdown()

    # 3. Multi-monitor shield spawns and cleans up one kiosk instance per monitor
    spawned: list[list[str]] = []

    class _FakeProc:
        def __init__(self, pid: int):
            self.pid = pid

        def terminate(self):
            pass

    monkeypatch.setattr("faceguard.shield.find_chromium_browser", lambda: "msedge.exe")
    monkeypatch.setattr(
        "faceguard.shield.get_monitor_rects",
        lambda: [MonitorRect(0, 0, 1920, 1080, True), MonitorRect(1920, 0, 1280, 720, False)],
    )
    monkeypatch.setattr(
        "faceguard.shield.subprocess.Popen",
        lambda args, **_kw: spawned.append(list(args)) or _FakeProc(100 + len(spawned)),
    )
    monkeypatch.setattr("faceguard.shield.subprocess.run", lambda *_a, **_kw: None)

    shield = BiometricLockShield(base_url_provider=lambda: "http://127.0.0.1:9999")
    shield.show(reason="TEST")
    assert len(spawned) == 2
    assert "--window-position=1920,0" in spawned[1]
    assert "--window-size=1280,720" in spawned[1]
    shield.hide()
    assert shield.is_locked is False and len(shield._procs) == 0
