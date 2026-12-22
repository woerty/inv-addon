"""The far end of the Picnic library's HTTP session.

The library and the client on top of it are the real ones; every request they
send ends here instead of on the network.
"""

from __future__ import annotations

import json
import threading
from typing import Any
from urllib.parse import urlsplit

import requests
from requests.adapters import BaseAdapter

AUTH_ERROR = {"error": {"code": "AUTH_ERROR", "message": "token expired"}}


class PicnicWire(BaseAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.paths: list[str] = []
        #: What each request was sent with, as requests takes it: (connect, read).
        self.timeouts: list[Any] = []
        #: JSON answers by path; {} for the others.
        self.answers: dict[str, Any] = {}
        #: Answers that are no JSON, by path: (HTTP status, body).
        self.pages: dict[str, tuple[int, str]] = {}
        #: Paths Picnic sends elsewhere: the Location.
        self.redirects: dict[str, str] = {}
        #: Paths Picnic takes the request for, but never answers.
        self.silent: set[str] = set()
        #: Paths whose host can't be reached.
        self.unreachable: set[str] = set()
        self.dead_tokens: set[str] = set()
        #: The token a login gets, and the login paths that answer without one.
        self.fresh_token = "fresh"
        self.tokenless: set[str] = set()
        #: Lets go of what waits without a timeout, once the test is over.
        self.over = threading.Event()

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        path = urlsplit(request.url).path.removeprefix("/api/15")
        self.paths.append(path)
        self.timeouts.append(timeout)
        # The texts are requests' own.
        if path in self.unreachable:
            raise requests.ConnectTimeout(
                f"HTTPSConnectionPool(host='picnic.app', port=443): Max retries exceeded with url: {path} "
                "(Caused by ConnectTimeoutError('Connection to picnic.app timed out.'))", request=request)
        if path in self.silent:
            if timeout is None:
                self.over.wait()
            raise requests.ReadTimeout(
                "HTTPSConnectionPool(host='picnic.app', port=443): Read timed out.", request=request)
        response = requests.Response()
        response.status_code, response.url, response.request = 200, request.url, request
        dead = request.headers.get("x-picnic-auth") in self.dead_tokens
        response._content = json.dumps(AUTH_ERROR if dead else self.answers.get(path, {})).encode()
        if path in self.pages:
            response.status_code, body = self.pages[path]
            response._content = body.encode()
        if path in self.redirects:
            response.status_code, response.headers["Location"] = 302, self.redirects[path]
        if path in ("/user/login", "/user/2fa/verify") and path not in self.tokenless and path not in self.pages:
            response.headers["x-picnic-auth"] = self.fresh_token
        return response

    def close(self) -> None:
        pass
