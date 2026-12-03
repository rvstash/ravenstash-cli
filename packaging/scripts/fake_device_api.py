"""A loopback stand-in for the Ravenstash sign-in API, for certification only.

It approves every device login at once and answers token refresh, revocation,
and the identity endpoint, so a frozen ``rvs`` can sign in and keep a session in
a real credential store without a Ravenstash account or a browser. Every other
route answers 404, which ``rvs`` treats as missing optional discovery.

``rvs`` accepts plain HTTP only for loopback addresses, so this server binds to
127.0.0.1 and must never be exposed.
"""

from __future__ import annotations

import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


_PREFIX = "/v0/platform"


class FakeDeviceApi:
    """Serve the sign-in routes on 127.0.0.1 in a background thread."""

    def __init__(self, *, access_seconds: int = 3600) -> None:
        self.access_seconds = access_seconds
        self.requests: list[str] = []
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self) -> FakeDeviceApi:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    def _tokens(self) -> dict[str, object]:
        return {
            "access_token": "rvs_ust" + secrets.token_urlsafe(32),
            "refresh_token": "rvs_urt" + secrets.token_urlsafe(32),
            "expires_in": self.access_seconds,
            "refresh_expires_in": 86400,
            "account_ref": "ac_certification",
        }

    def _answer(self, method: str, path: str) -> tuple[int, dict[str, object]]:
        route = path.split("?", 1)[0]
        if method == "POST" and route == f"{_PREFIX}/auth/device/code":
            return 200, {
                "device_code": secrets.token_urlsafe(16),
                "user_code": "CERT-TEST",
                "verification_uri": "http://127.0.0.1/approve",
                "interval": 1,
                "expires_in": 120,
            }
        if method == "POST" and route in {
            f"{_PREFIX}/auth/device/token",
            f"{_PREFIX}/auth/device/refresh",
        }:
            return 200, self._tokens()
        if method == "POST" and route == f"{_PREFIX}/auth/device/revoke":
            return 200, {}
        if method == "GET" and route == f"{_PREFIX}/me":
            return 200, {
                "principal_type": "user",
                "user": {"handle": "certification", "display_name": "Certification"},
            }
        return 404, {"error": "not_found"}

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        api = self

        class Handler(BaseHTTPRequestHandler):
            def _respond(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                api.requests.append(f"{method} {self.path}")
                status, payload = api._answer(method, self.path)
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Ravenstash-API-Version", "v0")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                self._respond("GET")

            def do_POST(self) -> None:
                self._respond("POST")

            def log_message(self, format: str, *args: object) -> None:
                return

        return Handler
