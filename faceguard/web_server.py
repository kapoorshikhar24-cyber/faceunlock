"""Local threaded HTTP server providing the HTML/CSS/JS UI, MJPEG stream, and JSON API."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import html
import json
import mimetypes
from pathlib import Path
import sys
import time
from typing import Any
from urllib.parse import urlparse

WEB_DIR = Path(__file__).resolve().parent / "web"
_SOCKET_DISCONNECT_ERRORS = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError)


class FaceGuardHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer bound to a FaceGuardApp controller instance."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], app_controller: Any) -> None:
        self.app = app_controller
        super().__init__(server_address, FaceGuardRequestHandler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, _SOCKET_DISCONNECT_ERRORS):
            return
        if isinstance(exc, OSError) and getattr(exc, "winerror", None) in (10053, 10054, 10058):
            return
        super().handle_error(request, client_address)


class FaceGuardRequestHandler(BaseHTTPRequestHandler):
    """Serves static HTML/CSS/JS assets, MJPEG video stream, and JSON control endpoints."""

    protocol_version = "HTTP/1.1"

    def handle(self) -> None:
        try:
            super().handle()
        except _SOCKET_DISCONNECT_ERRORS:
            pass
        except OSError as exc:
            if getattr(exc, "winerror", None) not in (10053, 10054, 10058):
                raise

    def log_message(self, format: str, *args) -> None:
        # Suppress noisy per-request access logs
        return

    def _send_json(self, payload: dict[str, Any], status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return {}
        if length <= 0 or length > 1_000_000:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _serve_static(self, rel_path: str) -> None:
        clean = rel_path.lstrip("/") or "index.html"
        target = (WEB_DIR / clean).resolve()
        if not str(target).startswith(str(WEB_DIR.resolve())) or not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return

        data = target.read_bytes()
        mime, _ = mimetypes.guess_type(str(target))
        if target.suffix == ".js":
            mime = "application/javascript; charset=utf-8"
        elif target.suffix == ".css":
            mime = "text/css; charset=utf-8"
        elif target.suffix == ".html":
            mime = "text/html; charset=utf-8"
            token = getattr(self.server.app, "api_token", "")
            theme = "light"
            cfg = getattr(self.server.app, "config", None)
            if isinstance(cfg, dict):
                t = str(cfg.get("theme", "light")).strip().lower()
                theme = t if t in ("light", "dark") else "light"
            text = data.decode("utf-8")
            text = text.replace('<html lang="en">', f'<html lang="en" data-theme="{theme}">', 1)
            if token:
                meta = f'<meta name="fg-token" content="{html.escape(token, quote=True)}">'
                if "</head>" in text:
                    text = text.replace("</head>", f"  {meta}\n</head>", 1)
            data = text.encode("utf-8")
        elif not mime:
            mime = "application/octet-stream"

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _serve_mjpeg(self) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Age", "0")
        self.send_header("Cache-Control", "no-cache, private")
        self.send_header("Pragma", "no-cache")
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.end_headers()

        app = self.server.app
        last_seq = -1
        try:
            while not app.stop_event.is_set():
                jpg_bytes, seq = app.get_preview_jpeg(last_seq)
                if jpg_bytes is None:
                    time.sleep(0.03)
                    continue
                last_seq = seq
                header = (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    + f"Content-Length: {len(jpg_bytes)}\r\n\r\n".encode("ascii")
                )
                self.wfile.write(header + jpg_bytes + b"\r\n")
                self.wfile.flush()
                time.sleep(0.035)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        app = self.server.app

        if path == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/video_feed":
            self._serve_mjpeg()
            return
        if path == "/api/status":
            self._send_json(app.get_status_payload())
            return
        if path == "/api/lock_status":
            state = app.shield.get_state()
            state["shutting_down"] = app.stop_event.is_set()
            state["theme"] = app.config.get("theme", "light")
            self._send_json(state)
            return
        if path == "/api/cameras":
            self._send_json({"cameras": app.get_available_cameras()})
            return
        if path == "/api/events":
            self._send_json({"events": app.get_recent_events()})
            return
        if path == "/api/profiles":
            self._send_json(
                {
                    "profiles": app.profile_store.to_public_list(),
                    "first_run": app.profile_store.is_first_run(),
                }
            )
            return
        if path.startswith("/api/profiles/") and path.endswith("/avatar"):
            parts = path.strip("/").split("/")
            if len(parts) == 4:
                avatar_path = app.profile_store.get_avatar_path(parts[2])
                if avatar_path is not None and avatar_path.is_file():
                    data = avatar_path.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(data)
                    return
            self.send_error(HTTPStatus.NOT_FOUND, "Avatar not found")
            return

        if path == "/":
            path = "/index.html"
        self._serve_static(path)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        app = self.server.app
        expected_tok = getattr(app, "api_token", "")
        if expected_tok:
            supplied_tok = self.headers.get("X-FaceGuard-Token", "")
            if not hmac.compare_digest(supplied_tok, expected_tok):
                self._send_json(
                    {"ok": False, "message": "Invalid or missing session token"},
                    HTTPStatus.FORBIDDEN,
                )
                return
        body = self._read_json_body()

        if path == "/api/monitor/start":
            ok, msg = app.start_monitoring()
            self._send_json({"ok": ok, "message": msg}, HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST)
            return
        if path == "/api/monitor/stop":
            app.stop_monitoring()
            self._send_json({"ok": True})
            return
        if path == "/api/config":
            updated = app.update_config(body)
            self._send_json({"ok": True, "config": updated})
            return
        if path == "/api/enroll":
            raw_stages = body.get("stages")
            stages = raw_stages if isinstance(raw_stages, list) else None
            ok, msg = app.enroll_face(
                name=str(body.get("name", "Owner")),
                profile_id=body.get("profile_id"),
                pin=body.get("pin"),
                append=bool(body.get("append", False)),
                stages=stages,
                windows_account=body.get("windows_account"),
            )
            self._send_json({"ok": ok, "message": msg}, HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST)
            return
        if path == "/api/enroll/cancel":
            app.cancel_enrollment()
            self._send_json({"ok": True})
            return
        if path == "/api/profiles/toggle":
            ok = app.toggle_profile_active(str(body.get("id", "")), bool(body.get("active", True)))
            self._send_json({"ok": ok}, HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND)
            return
        if path == "/api/profiles/windows_account":
            ok = app.set_profile_windows_account(str(body.get("id", "")), str(body.get("windows_account", "")))
            self._send_json({"ok": ok}, HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND)
            return
        if path == "/api/profiles/delete":
            ok = app.delete_profile(str(body.get("id", "")))
            self._send_json({"ok": ok}, HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND)
            return
        if path == "/api/pin":
            ok, msg = app.update_pin(str(body.get("pin", "")))
            self._send_json({"ok": ok, "message": msg}, HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST)
            return
        if path == "/api/lock":
            app.manual_lock()
            self._send_json({"ok": True})
            return
        if path == "/api/unlock_pin":
            ok, msg, lockout_s = app.unlock_with_pin_status(str(body.get("pin", "")))
            status = (
                HTTPStatus.OK
                if ok
                else (HTTPStatus.TOO_MANY_REQUESTS if lockout_s > 0 else HTTPStatus.FORBIDDEN)
            )
            self._send_json({"ok": ok, "message": msg, "lockout_seconds": lockout_s}, status)
            return
        if path == "/api/startup":
            ok, msg = app.set_startup_enabled(bool(body.get("enabled", False)))
            self._send_json({"ok": ok, "message": msg}, HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST)
            return
        if path == "/api/link_windows":
            ok, msg = app.trigger_windows_vault_linker()
            self._send_json({"ok": ok, "message": msg}, HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST)
            return
        if path == "/api/shutdown":
            self._send_json({"ok": True})
            app.request_shutdown()
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Unknown endpoint")
