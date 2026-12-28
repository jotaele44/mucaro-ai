"""ASGI guards shared by the Mucaro service and the model API listener: response hardening headers and the
refusal of browser requests sent from another site."""
from __future__ import annotations

import json

from .auth import browser_request_refusal
from .config import Settings
from .error_categories import classify_error

SECURITY_HEADERS = (
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"cross-origin-opener-policy", b"same-origin"),
    (
        b"content-security-policy",
        (
            b"default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; "
            b"connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        ),
    ),
)


class SecurityHeadersMiddleware:
    """Pure ASGI middleware (safe for streamed responses) adding browser hardening headers."""

    def __init__(self, app: object) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: object, send: object) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)  # type: ignore[operator]
            return

        async def send_with_headers(message: dict) -> None:
            if message.get("type") == "http.response.start":
                present = {key.lower() for key, _ in message.get("headers", [])}
                message["headers"] = list(message.get("headers", [])) + [
                    (key, value) for key, value in SECURITY_HEADERS if key not in present
                ]
            await send(message)  # type: ignore[operator]

        await self.app(scope, receive, send_with_headers)  # type: ignore[operator]


class BrowserRequestGuardMiddleware:
    """Pure ASGI middleware refusing rebinding and cross-site state-changing requests (see auth)."""

    def __init__(self, app: object, cfg: Settings) -> None:
        self.app = app
        self.cfg = cfg

    async def __call__(self, scope: dict, receive: object, send: object) -> None:
        refusal = browser_request_refusal(self.cfg, scope) if scope.get("type") == "http" else None
        if refusal is None:
            await self.app(scope, receive, send)  # type: ignore[operator]
            return
        status, detail = refusal
        body = json.dumps(
            {"detail": {"status": status, "category": classify_error(status), "detail": detail}}
        ).encode("utf-8")
        await send(  # type: ignore[operator]
            {
                "type": "http.response.start",
                "status": 403,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})  # type: ignore[operator]
