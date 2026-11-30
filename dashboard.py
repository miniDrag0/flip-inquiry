"""Dashboard lokal untuk agent.py: status HP, jeda atau lanjutkan, cek ulang, dan log.

Hanya mendengarkan di 127.0.0.1. Untuk membuka dari komputer lain, pakai SSH tunnel:
  ssh -L 8790:127.0.0.1:8790 user@komputer-hp
lalu buka http://127.0.0.1:8790 di browser.
"""

from __future__ import annotations

import json
import re
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PAGE = Path(__file__).with_name("dashboard.html")
DEVICE_ACTION = re.compile(r"^/api/devices/([^/]+)/(pause|resume|recheck)$")
GLOBAL_ACTIONS = {"/api/pause-all": "pause_all", "/api/resume-all": "resume_all"}
LOCAL_HOSTS = {"127.0.0.1", "localhost"}


def serve(agent, port: int) -> ThreadingHTTPServer:
    handler = type("BoundDashboardHandler", (DashboardHandler,), {"agent": agent})
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=server.serve_forever, name="dashboard", daemon=True).start()
    return server


class DashboardHandler(BaseHTTPRequestHandler):
    agent = None

    def do_GET(self) -> None:
        if not self.local_host():
            return self.send_json(403, {"error": "forbidden"})
        path = urllib.parse.urlsplit(self.path).path
        if path == "/":
            return self.send_body(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        if path == "/api/status":
            return self.send_json(200, self.agent.snapshot())
        self.send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        # Header khusus memaksa preflight CORS yang tidak pernah dijawab, jadi situs lain tidak bisa menekan tombol ini.
        if not self.local_host() or self.headers.get("X-Dashboard") != "1":
            return self.send_json(403, {"error": "forbidden"})
        path = urllib.parse.urlsplit(self.path).path
        if path in GLOBAL_ACTIONS:
            getattr(self.agent, GLOBAL_ACTIONS[path])()
            return self.send_json(200, {"ok": True})
        match = DEVICE_ACTION.match(path)
        if match and getattr(self.agent, match.group(2))(urllib.parse.unquote(match.group(1))):
            return self.send_json(200, {"ok": True})
        self.send_json(404, {"error": "not_found"})

    def local_host(self) -> bool:
        # Menolak Host lain menutup DNS rebinding dari halaman web luar.
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        return host in LOCAL_HOSTS

    def send_json(self, status: int, data: dict) -> None:
        self.send_body(status, json.dumps(data).encode("utf-8"), "application/json")

    def send_body(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args) -> None:
        pass
