"""Keep websites in your browser away from the local server.

The server listens on 127.0.0.1 only, but any page open in your browser can still
send requests there. Browsers do not apply the same-origin rule to WebSocket
handshakes, and a plain cross-site POST needs no CORS preflight, so without this
check a random website could open a terminal or type into one.

OriginGuard is plain ASGI middleware (it covers WebSockets, which Starlette's
BaseHTTPMiddleware does not). It rejects a request when:

* the Host header is not a loopback name (this also stops DNS-rebinding, where
  an attacker's domain is pointed at 127.0.0.1), or
* the request carries an Origin header that is not exactly this app's own page,
  i.e. http://<the same Host>. Another local port (say a dev server on
  localhost:3000) counts as a different site and is refused.

A missing Origin header is allowed: browsers always send one on WebSocket
handshakes and on cross-site POSTs, so its absence means a non-browser client
on this machine (curl, a script), which could reach 127.0.0.1 anyway.
"""
from __future__ import annotations

LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _header(scope, name: bytes) -> str | None:
    for key, value in scope.get("headers") or ():
        if key.lower() == name:
            return value.decode("latin-1")
    return None


def _hostname(host: str) -> str:
    """'localhost:8765' -> 'localhost', '[::1]:8765' -> '::1'."""
    host = host.strip().lower()
    if host.startswith("["):
        return host[1:].split("]", 1)[0]
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def is_allowed(host: str | None, origin: str | None) -> bool:
    """True when a request with these Host and Origin headers may proceed."""
    if not host or _hostname(host) not in LOOPBACK_HOSTS:
        return False
    if origin is None:
        return True
    return origin.strip().lower() == "http://" + host.strip().lower()


class OriginGuard:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        host = _header(scope, b"host")
        origin = _header(scope, b"origin")
        if is_allowed(host, origin):
            return await self.app(scope, receive, send)

        if scope["type"] == "websocket":
            # Closing before accept makes the server answer the handshake with 403.
            await send({"type": "websocket.close", "code": 1008})
            return
        body = b"Forbidden: request did not come from this app's own page."
        await send({
            "type": "http.response.start",
            "status": 403,
            "headers": [(b"content-type", b"text/plain; charset=utf-8"),
                        (b"content-length", str(len(body)).encode())],
        })
        await send({"type": "http.response.body", "body": body})
