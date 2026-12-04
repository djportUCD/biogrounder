"""HTTP guards shared by the REST API and the stand-alone MCP server, and log hygiene for API keys."""

from __future__ import annotations

import json
import logging
import secrets
from collections.abc import Iterable
from typing import Any

# httpx logs every request URL at INFO, and some services take their API key as a query parameter
# (NCBI E-utilities). Keys must never reach a log, so these stay at WARNING wherever the server starts.
QUIET_LOGGERS = ("httpx", "httpx2", "httpcore")


def quiet_http_logs() -> None:
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def host_allowed(value: str, allowed: Iterable[str]) -> bool:
    """Exact match (any case), or 'name:*' for the name on any numeric port; '*' allows everything."""
    value = value.lower()
    for a in allowed:
        a = a.lower()
        if a == "*" or value == a:
            return True
        if a.endswith(":*"):
            name = a[:-2]
            port = value[len(name) + 1 :] if value.startswith(name + ":") else None
            if value == name or (port and port.isdigit()):
                return True
    return False


async def _reject(send: Any, status: int, detail: str) -> None:
    body = json.dumps({"detail": detail}).encode()
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class HostGuard:
    """Refuse requests addressed to a host name that is not allowed, or sent by a web page from another origin.
    This is protection against DNS rebinding, where a web page reaches a server on localhost through a host
    name the attacker controls. It covers every route; the MCP SDK does the same for /mcp alone."""

    def __init__(self, app: Any, allowed_hosts: Iterable[str]):
        self.app = app
        self.hosts = list(allowed_hosts)
        self.any_host = "*" in self.hosts  # behind a proxy that checks hosts itself: no Origin check either
        self.origins = [f"{scheme}://{h}" for h in self.hosts for scheme in ("http", "https")]

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            headers = dict(scope.get("headers") or [])
            host = headers.get(b"host", b"").decode("latin-1")
            if not host_allowed(host, self.hosts):
                await _reject(
                    send, 421, f"host {host!r} is not allowed; add it to DESCRIPTION_TO_ONTOLOGY_ALLOWED_HOSTS"
                )
                return
            origin = headers.get(b"origin")
            if origin is not None and not self.any_host and not host_allowed(origin.decode("latin-1"), self.origins):
                await _reject(send, 403, "requests from this web origin are not allowed")
                return
        await self.app(scope, receive, send)


def bearer_ok(authorization: str | None, token: str) -> bool:
    """'Authorization: Bearer <token>', the scheme in any case, compared in constant time."""
    scheme, _, value = (authorization or "").partition(" ")
    return scheme.lower() == "bearer" and secrets.compare_digest(value.strip().encode(), token.encode())


class TokenGuard:
    """Requests under `prefix` must carry 'Authorization: Bearer <token>'. No token set: no check."""

    def __init__(self, app: Any, token: str | None, prefix: str = "/mcp"):
        self.app, self.token, self.prefix = app, token, prefix.rstrip("/")

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if self.token and scope["type"] == "http":
            path = scope.get("path", "")
            if path == self.prefix or path.startswith(self.prefix + "/"):
                got = dict(scope.get("headers") or []).get(b"authorization", b"").decode("latin-1")
                if not bearer_ok(got, self.token):
                    await _reject(
                        send, 401, f"{self.prefix} needs Authorization: Bearer <DESCRIPTION_TO_ONTOLOGY_ADMIN_TOKEN>"
                    )
                    return
        await self.app(scope, receive, send)
