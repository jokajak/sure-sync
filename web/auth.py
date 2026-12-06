"""Optional HTTP Basic authentication for the dashboard.

Enabled when both ``DASHBOARD_USERNAME`` and ``DASHBOARD_PASSWORD`` are set.
It protects every route (pages, ``/api/*`` and ``/static``). When neither is
set the dashboard stays unauthenticated for backwards compatibility and a
warning is logged once at startup. If only one of the two is set the
dashboard fails closed (every request is rejected) rather than silently
running without authentication.
"""

import base64
import binascii
import os
import secrets

from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from core.helpers.logger import log

REALM = "sure-sync"


def get_dashboard_credentials():
    """Return ``(username, password)`` from the environment (``None`` when unset)."""
    username = os.getenv("DASHBOARD_USERNAME") or None
    password = os.getenv("DASHBOARD_PASSWORD") or None
    return username, password


def auth_mode() -> str:
    """``"enabled"``, ``"disabled"`` or ``"misconfigured"``."""
    username, password = get_dashboard_credentials()
    if username and password:
        return "enabled"
    if username or password:
        return "misconfigured"
    return "disabled"


def log_auth_status():
    mode = auth_mode()
    if mode == "disabled":
        log(
            "WARNING: dashboard authentication is disabled. Anyone who can reach "
            "this port can view and modify account mappings. Set "
            "DASHBOARD_USERNAME and DASHBOARD_PASSWORD to enable it."
        )
    elif mode == "misconfigured":
        log(
            "ERROR: only one of DASHBOARD_USERNAME / DASHBOARD_PASSWORD is set; "
            "all dashboard requests will be rejected until both are set."
        )
    else:
        log("Dashboard HTTP Basic authentication enabled")


def check_basic_auth(header_value, username: str, password: str) -> bool:
    if not header_value:
        return False
    scheme, _, encoded = header_value.partition(" ")
    if scheme.lower() != "basic" or not encoded:
        return False
    try:
        decoded = base64.b64decode(encoded.strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return False
    given_user, sep, given_pass = decoded.partition(":")
    if not sep:
        return False
    user_ok = secrets.compare_digest(
        given_user.encode("utf-8"), username.encode("utf-8")
    )
    pass_ok = secrets.compare_digest(
        given_pass.encode("utf-8"), password.encode("utf-8")
    )
    return user_ok and pass_ok


class BasicAuthMiddleware:
    """ASGI middleware enforcing HTTP Basic auth when credentials are configured."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        mode = auth_mode()
        if mode == "disabled":
            await self.app(scope, receive, send)
            return

        if mode == "misconfigured":
            response = PlainTextResponse(
                "Dashboard authentication is misconfigured", status_code=503
            )
            await response(scope, receive, send)
            return

        username, password = get_dashboard_credentials()
        header = None
        for name, value in scope.get("headers", []):
            if name == b"authorization":
                header = value.decode("latin-1")
                break

        if check_basic_auth(header, username, password):
            await self.app(scope, receive, send)
            return

        response = PlainTextResponse(
            "Unauthorized",
            status_code=401,
            headers={"WWW-Authenticate": f'Basic realm="{REALM}", charset="UTF-8"'},
        )
        await response(scope, receive, send)
