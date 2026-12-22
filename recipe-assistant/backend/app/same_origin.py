"""A page from elsewhere cannot change anything here.

The add-on's port has no login, and a browser sends a POST without a body to any address
a page names, without asking first: a page somebody in the house has open could place an
order. It cannot hide where it comes from, though. The browser puts that into `Origin`, so
a request that is to change something is refused when its `Origin` is not the address it
was sent to. What is no browser (the scanner, Home Assistant's rest commands, curl) sends
no `Origin` and is not concerned.

Behind Home Assistant's ingress the two can differ, when a proxy in front of it asks for
another host. Its requests have `X-Ingress-Path`, set by Home Assistant. A page cannot
add that by itself: for such a header the browser asks this app first (a preflight), which
never says yes. So no route may allow other origins (CORS), or this guard is open.
"""

from __future__ import annotations

import logging

from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger("same_origin")

FOREIGN = "Von einer fremden Seite aus lässt sich hier nichts ändern."
#: These change nothing. A page from elsewhere can send them, and cannot read the answer.
_READING = ("GET", "HEAD", "OPTIONS")
#: What browsers leave out of an address.
_DEFAULT_PORTS = {b"http": b":80", b"https": b":443"}


class SameOriginOnly:
    """Plain ASGI: what passes is handed on as it is, the event stream piece by piece."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] not in _READING and _is_foreign(scope["headers"]):
            logger.warning("refused %s %r from another page: %s", scope["method"], scope["path"],
                           _all(scope["headers"], b"origin"))
            await JSONResponse({"detail": {"error": FOREIGN}}, 403)(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _all(headers: list[tuple[bytes, bytes]], wanted: bytes) -> list[bytes]:
    return [value for name, value in headers if name == wanted]


def _is_foreign(headers: list[tuple[bytes, bytes]]) -> bool:
    origins, hosts = _all(headers, b"origin"), _all(headers, b"host")
    if not origins or _all(headers, b"x-ingress-path"):
        return False
    return len(hosts) != 1 or not all(_is_here(origin, hosts[0]) for origin in origins)


def _is_here(origin: bytes, host: bytes) -> bool:
    """`null`, and whatever else is no address of the web, is nowhere."""
    scheme, _, place = origin.lower().partition(b"://")
    if (port := _DEFAULT_PORTS.get(scheme)) is None:
        return False
    here = host.lower().removesuffix(port)
    return here != b"" and place.removesuffix(port) == here
