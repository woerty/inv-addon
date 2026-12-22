from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from pathlib import Path
from collections.abc import Callable
from functools import partial
from typing import Any, Protocol, TypeGuard
from urllib.parse import urlsplit

import requests  # what python-picnic-api2 sends with
from urllib3.exceptions import NewConnectionError

from app.config import get_settings

log = logging.getLogger("picnic.client")

#: Seconds a request waits for the connection, and then for the answer. The
#: library sets no limit: one lost answer would hold its caller, and the
#: restock_lock with it, until the add-on restarts.
REQUEST_TIMEOUT_S = (10, 30)
#: How long no automatic login follows one that did not help: the first in a
#: row, the second, and every further one.
LOGIN_PAUSES_S = (10 * 60, 60 * 60, 6 * 60 * 60)
#: A token rejected this soon after its login was never any good.
FRESH_TOKEN_S = 10 * 60


def _token_path() -> Path:
    """Resolve the Picnic token cache location.

    Defaults to the HA addon's persistent /data dir; PICNIC_TOKEN_PATH (read
    from .env via Settings) overrides it for local dev, where /data is not
    writable. Resolved per-call so tests/env changes take effect immediately.
    """
    return Path(get_settings().picnic_token_path)


class PicnicClientProtocol(Protocol):
    """Minimal interface we use. Lets tests swap in a FakePicnicClient."""

    async def search(self, query: str) -> list[dict[str, Any]]: ...
    async def get_article_by_gtin(self, ean: str) -> dict[str, Any] | None: ...
    async def gtin_picnic_id(self, ean: str) -> str | None: ...
    async def get_deliveries(self) -> list[dict[str, Any]]: ...
    async def get_delivery(self, delivery_id: str) -> dict[str, Any]: ...
    async def get_cart(self) -> dict[str, Any]: ...
    async def add_product(self, picnic_id: str, count: int = 1) -> dict[str, Any]: ...
    async def get_user(self) -> dict[str, Any]: ...
    async def remove_product(self, picnic_id: str, count: int = 1) -> dict[str, Any]: ...
    async def clear_cart(self) -> dict[str, Any]: ...
    async def get_categories(self, depth: int = 0) -> list[dict[str, Any]]: ...
    async def get_article(self, article_id: str) -> dict[str, Any]: ...
    async def get_product_page(self, picnic_id: str) -> dict[str, Any]: ...
    async def get_promo_page(self) -> dict[str, Any]: ...
    async def get_delivery_slots(self) -> dict[str, Any]: ...
    async def set_delivery_slot(self, slot_id: str) -> dict[str, Any]: ...
    async def checkout_start(self, mts: int, resolve_key: str | None = None) -> dict[str, Any]: ...
    async def initiate_payment(self, order_id: str) -> dict[str, Any]: ...
    async def get_checkout_status(self, order_id: str) -> dict[str, Any]: ...


class PicnicNotConfigured(Exception):
    """Raised when credentials are absent from addon config."""


class PicnicReauthRequired(Exception):
    """Raised when the cached token is invalid/missing and a fresh login
    triggers 2FA or did not help (see PicnicClient).

    Recovery paths:
      - The web UI login flow (POST /api/picnic/login/start -> send-code -> verify),
        which drives app.services.picnic.login.PicnicLoginSession.
      - The CLI bootstrap `python -m app.services.picnic.setup` as a fallback for
        headless environments.

    The HTTP layer surfaces this on the runtime code paths as a 503 with
    {"error": "picnic_reauth_required"}, and on /status it sets
    needs_login=True so the frontend can render the login screen.
    """


class PicnicAPIError(Exception):
    """Picnic answered with an error payload ({"error": {"code": ...}}), or
    with JSON and an HTTP status of 400 or more.

    The library returns both like any other response instead of raising, so
    a rejected cart write used to look like a success.
    """

    def __init__(
        self, code: str, message: str, *, status_code: int | None = None, answer: Any = None
    ) -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message
        #: Picnic's HTTP status, where that is what the error is about.
        self.status_code = status_code
        #: The JSON it came with, where the status made it an error.
        self.answer = answer


def save_token(token: str) -> None:
    """Persist the auth token to the token cache path with chmod 600.

    Shared between the runtime PicnicClient (after a successful silent
    re-login) and the web-based PicnicLoginSession (after a successful
    interactive 2FA handshake).
    """
    try:
        path = _token_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"token": token}))
        path.chmod(0o600)
    except Exception as e:
        log.warning("could not persist picnic token: %s", e)


def reset_picnic_client() -> None:
    """Force the runtime PicnicClient singleton to rebuild on next use.

    Called after a successful fresh login (web flow) so the next
    /api/picnic/* call picks up the new token instead of the stale
    in-memory instance.
    """
    global _client_singleton
    _client_singleton = None


def new_picnic_api(country_code: str, auth_token: str | None = None) -> Any:
    """The library's client, for everything that talks to Picnic. Its requests
    end after REQUEST_TIMEOUT_S unless a call brings its own timeout, and raise
    PicnicAPIError for a refusal the library would hand on like an answer."""
    from python_picnic_api2 import PicnicAPI

    api = PicnicAPI(country_code=country_code, auth_token=auth_token)
    api.session.request = partial(_request, api.session.request)
    return api


def _request(send: Callable[..., requests.Response], *args: Any, **kwargs: Any) -> requests.Response:
    response = send(*args, **{"timeout": REQUEST_TIMEOUT_S, **kwargs})
    _raise_for_refusal(response)
    return response


#: Rejected tokens: the library raises PicnicAuthError for these codes.
_AUTH_CODES = ("AUTH_ERROR", "AUTH_INVALID_CRED")


def _raise_for_refusal(response: requests.Response) -> None:
    """Raise PicnicAPIError for JSON with an HTTP status of 400 or more.

    The library drops the status of any JSON answer, so a block
    (403 {"message": "Forbidden"}) read as an empty cart or an add that worked.
    Left to the library, which raises for them itself: rejected tokens, answers
    that are no JSON, and signing in, where a refusal may ask for the second
    factor or be about the code.
    """
    if response.status_code < 400 or urlsplit(response.url).path.endswith(
        ("/user/login", "/user/2fa/generate", "/user/2fa/verify")
    ):
        return
    try:
        answer = response.json()
    except ValueError:
        return
    code = _error_code(answer)
    if code in _AUTH_CODES:
        return
    raise PicnicAPIError(
        code or f"HTTP_{response.status_code}",
        _error_message(answer),
        status_code=response.status_code,
        answer=answer,
    )


def _error_code(answer: Any) -> str | None:
    """The code of an error payload: {"error": {"code": ...}}."""
    error = answer.get("error") if isinstance(answer, dict) else None
    return str(error["code"]) if isinstance(error, dict) and error.get("code") else None


def _error_message(answer: Any) -> str:
    """What an error answer says: {"error": {"message": ...}}, {"message": ...} or {"error": "..."}."""
    if not isinstance(answer, dict):
        return ""
    error = answer.get("error")
    message = error.get("message") if isinstance(error, dict) else answer.get("message") or error
    return str(message or "")


def _http_status(exc: Exception) -> int | None:
    """The HTTP status Picnic answered with, if that is what the error is about:
    PicnicAPIError has it, ours and the library's (an answer that is no JSON).

    Never look for it in the text: that holds URLs, EANs and delivery ids. A
    "401" in one of those would cost the token and send a password login, of
    all times while Picnic is blocking.
    """
    return getattr(exc, "status_code", None)


def _never_sent(exc: Exception) -> bool:
    """No connection came about (timeout, unknown host, refused). For the last
    two requests has no type of its own, only urllib3's reason inside."""
    reason = getattr(exc.args[0] if exc.args else None, "reason", None)
    return isinstance(exc, requests.ConnectTimeout) or isinstance(reason, NewConnectionError)


def surely_refused(exc: Exception) -> bool:
    """Picnic certainly did not do what it was asked: the request never went
    out, there was no login for it, or Picnic said no with an error code or a
    4xx. After any other error it may have: a lost answer, a 5xx from something
    in between, an answer nobody can read."""
    status = _http_status(exc)
    if status is not None:
        return 400 <= status < 500
    return (
        _never_sent(exc)
        or _is_auth_error(exc)
        or isinstance(exc, (PicnicAPIError, PicnicReauthRequired, PicnicNotConfigured))
    )


def is_block(exc: Exception) -> bool:
    """Picnic refuses everything just now (403, 429, a 401 no login followed),
    or has trouble itself (5xx): asking on makes it worse. Decided by the
    status, never by the text."""
    status = _http_status(exc)
    return status is not None and (status in (401, 403, 429) or status >= 500)


def is_about_the_product(exc: Exception) -> TypeGuard[PicnicAPIError]:
    """Picnic refused this one product, so the next may be asked for. After
    anything else (no answer, a block, no login) whoever works through a list
    stops."""
    return isinstance(exc, PicnicAPIError) and not is_block(exc)


def _is_auth_error(exc: Exception) -> bool:
    """Picnic rejected the token: one of _AUTH_CODES, for which the library
    raises PicnicAuthError, or a 401 that names no code. A 401 with another
    code is not recognised: it may be about something else, like the payment."""
    if type(exc).__name__ == "PicnicAuthError":
        return True
    return _http_status(exc) == 401 and _error_code(getattr(exc, "answer", None)) is None


# python-picnic-api2 >= 2.0 returns pydantic models instead of the raw
# dicts this codebase parses (cart decorators, order lines, PML pages ...).
# Every model keeps the verbatim payload on `.raw`; unwrap at this boundary
# so callers keep receiving exactly what the Picnic API sent.

def _raw(value: Any) -> Any:
    raw = getattr(value, "raw", None)
    return raw if isinstance(raw, dict) else value


def _checked(value: Any) -> dict[str, Any]:
    """Unwrap a response; raise if Picnic answered with an error payload."""
    raw = _raw(value)
    if code := _error_code(raw):
        raise PicnicAPIError(code, _error_message(raw))
    return raw


def _explains_checkout(answer: Any) -> bool:
    """Whether place_order can tell from it why Picnic refused: an error code,
    the key to try again with, or the page of the 3-D Secure confirmation."""
    if not isinstance(answer, dict):
        return False
    error = answer.get("error") if isinstance(answer.get("error"), dict) else {}
    return bool(
        error.get("code")
        or error.get("resolve_key")
        or answer.get("resolve_key")
        or answer.get("issuer_authentication_url")
    )


def _search_groups(result: Any) -> list[dict[str, Any]]:
    """SearchResult -> the 1.x shape: [{"items": [sellingUnit + sole_article_id]}].

    Raises unless Picnic sent a search page: the library finds no tiles in
    any other answer, so being blocked would read as "no hits".
    """
    page = _checked(result)
    if not isinstance(page, dict) or "body" not in page:
        message = page.get("message") if isinstance(page, dict) else None
        raise PicnicAPIError("NO_SEARCH_PAGE", str(message or ""))
    hits = []
    for item in result.items:
        node = item.raw if isinstance(item.raw, dict) else {}
        hits.append({**node.get("sellingUnit", {}), "sole_article_id": item.sole_article_id})
    return [{"items": hits}]


def _article_dict(article: Any) -> dict[str, Any] | None:
    """Article -> the 1.x shape {"id", "name"} (name "<producer> <title>"),
    plus the fields 2.x parses that callers read when present."""
    if article is None or isinstance(article, dict):
        return article
    return {
        "id": article.id,
        "name": article.name,
        "unit_quantity": article.unit_quantity,
        "image_id": article.image_id,
        "description": article.description,
    }


class PicnicClient:
    """Thin async wrapper around python-picnic-api2 (which is sync).

    Token lifecycle:
      1. On first call, loads cached token from /data/picnic_token.json if present.
      2. If token works (any API call returns cleanly), keep using it.
      3. If token is missing or rejected, attempt a username+password login.
      4. If that login fails, or its token is rejected as well, raise
         PicnicReauthRequired for every call of the next 10 minutes without
         asking Picnic: a block must not turn into one login per call. The
         pause grows with every further login that doesn't help
         (LOGIN_PAUSES_S), until a call gets through again. After a 2FA wall
         there is no next attempt at all; we never try the SMS flow from the
         HTTP path.
    The login on the page (login.py) is not held up by this, and ends it: it
    has reset_picnic_client() put a new client in this one's place.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._inner = None
        self._lock = asyncio.Lock()
        self._clock = clock
        self._logged_in_at = -math.inf      # the last automatic login, whatever came of it
        self._useless_logins = 0            # automatic ones in a row that did not help
        self._paused_until = -math.inf

    def _load_token(self) -> str | None:
        path = _token_path()
        if path.exists():
            try:
                return json.loads(path.read_text()).get("token")
            except Exception:
                return None
        return None

    def _pause(self) -> None:
        """The last automatic login did not help: none for a while, longer each time."""
        if self._clock() < self._paused_until:
            return  # another call has found out with the same token
        pause = LOGIN_PAUSES_S[min(self._useless_logins, len(LOGIN_PAUSES_S) - 1)]
        self._useless_logins += 1
        self._paused_until = self._clock() + pause
        log.warning("the automatic picnic login did not help, no other for %d min", pause // 60)

    def _refuse_while_paused(self) -> None:
        if self._clock() < self._paused_until:
            raise PicnicReauthRequired("the last automatic login did not help; log in on the Picnic page")

    async def _ensure_ready(self) -> None:
        self._refuse_while_paused()
        if self._inner is not None:
            return
        async with self._lock:
            self._refuse_while_paused()  # the call we waited for may have tried
            if self._inner is not None:
                return
            if token := self._load_token():
                country = get_settings().picnic_country_code or "DE"
                self._inner = await asyncio.to_thread(new_picnic_api, country, token)
            else:
                await self._log_in()

    async def _replace_rejected(self, inner: Any, rejection: Exception) -> None:
        """Picnic rejected the token of `inner`: log in again, unless another
        call has done so meanwhile, or that token is from a login just now."""
        async with self._lock:
            self._refuse_while_paused()
            if self._inner is not inner:
                return
            if self._clock() - self._logged_in_at < FRESH_TOKEN_S:
                self._pause()
                raise PicnicReauthRequired("the token of the last automatic login was rejected") from rejection
            log.info("picnic token rejected, attempting fresh login: %s", rejection)
            try:
                # Not a newer one: somebody may have logged in on the page meanwhile.
                if self._load_token() == inner.session.auth_token:
                    _token_path().unlink(missing_ok=True)
            except Exception:
                pass
            await self._log_in()

    async def _log_in(self) -> None:
        """The automatic password login; the caller holds the lock."""
        from python_picnic_api2 import Picnic2FARequired

        settings = get_settings()
        if not settings.picnic_email or not settings.picnic_password:
            raise PicnicNotConfigured("PICNIC_MAIL / PICNIC_PASSWORD not set")

        def _do() -> Any:
            api = new_picnic_api(settings.picnic_country_code or "DE")
            api.login(settings.picnic_email, settings.picnic_password)
            if not api.session.auth_token:
                # The library hands on most error payloads like any other answer.
                raise RuntimeError("Picnic answered the login without a token")
            return api

        self._logged_in_at = self._clock()
        try:
            self._inner = await asyncio.to_thread(_do)
        except Picnic2FARequired as e:
            self._paused_until = math.inf
            raise PicnicReauthRequired(
                "2FA required - run `python -m app.services.picnic.setup` once"
            ) from e
        except Exception as e:
            log.warning("automatic picnic login failed: %s", e)
            self._pause()
            raise PicnicReauthRequired("the automatic login failed") from e
        save_token(self._inner.session.auth_token)

    async def _call(self, method_name: str, *args, **kwargs) -> Any:
        def _do():
            return getattr(self._inner, method_name)(*args, **kwargs)

        return await self._run(_do)

    async def _run(self, fn: Callable[[], Any]) -> Any:
        """Run a sync library call in a thread, re-logging in once on a rejected token."""
        await self._ensure_ready()
        inner = self._inner
        try:
            result = await asyncio.to_thread(fn)
        except Exception as e:
            if not _is_auth_error(e):
                raise
            await self._replace_rejected(inner, e)
            result = await self._run_with_new_token(fn)
        self._useless_logins = 0
        return result

    async def _run_with_new_token(self, fn: Callable[[], Any]) -> Any:
        try:
            return await asyncio.to_thread(fn)
        except Exception as e:
            if not _is_auth_error(e):
                raise
            self._pause()
            raise PicnicReauthRequired("a new token was rejected too") from e

    async def gtin_picnic_id(self, ean: str) -> str | None:
        """picnic_id for an EAN from Picnic's GTIN redirect alone.

        get_article_by_gtin follows the whole redirect chain and then loads
        and parses the product page; linking needs only the id, which is in
        the resolver's redirect (verified live 2026-10-03):
          picnic.app/<cc>/qr/gtin/<ean> -301-> gtin-resolver -302->
          .../store/storefront/product-detail;id=<picnic_id>  (known EAN)
          .../store/storefront                                (unknown EAN)
        Anything else (429, 5xx, no redirect) raises instead of reading as
        "not on Picnic" -- the library returns None for those.
        The request carries the library's agent/device headers, which since
        2.0.3 live on the instance (`_picnic_headers`), not in a module
        constant; the pin in pyproject.toml and a contract test guard that.
        """
        country = (get_settings().picnic_country_code or "DE").lower()

        def _resolve() -> str | None:
            headers = self._inner._picnic_headers
            url = f"https://picnic.app/{country}/qr/gtin/{ean}"
            for _ in range(4):
                r = self._inner.session.get(
                    url, headers=headers, allow_redirects=False, timeout=15
                )
                location = r.headers.get("Location")
                if not (300 <= r.status_code < 400 and location):
                    raise PicnicAPIError(
                        f"HTTP_{r.status_code}", f"GTIN lookup for {ean}", status_code=r.status_code
                    )
                if ";id=" in location:
                    return location.split(";id=", 1)[1].split("&", 1)[0]
                if location.rstrip("/").endswith("/store/storefront"):
                    return None
                url = location
            raise PicnicAPIError("TOO_MANY_REDIRECTS", f"GTIN lookup for {ean}")

        return await self._run(_resolve)

    async def search(self, query: str) -> list[dict[str, Any]]:
        return _search_groups(await self._call("search", query))

    async def get_article_by_gtin(self, ean: str) -> dict[str, Any] | None:
        """Look up a Picnic product by EAN/GTIN.

        Returns a dict with at least {"id", "name"} on hit, or None on miss.
        The library returns None on a miss, or raises when the product page
        behind the lookup is a 404; both are None here.
        """
        try:
            result = await self._call("get_article_by_gtin", ean)
        except Exception as e:
            if _http_status(e) == 404:
                log.debug("get_article_by_gtin miss for %s: %s", ean, e)
                return None
            raise
        result = _article_dict(result)
        if not result:
            return None
        if isinstance(result, dict) and result.get("id") and result.get("name"):
            return result
        return None

    async def get_deliveries(self) -> list[dict[str, Any]]:
        return [_raw(d) for d in await self._call("get_deliveries")]

    async def get_delivery(self, delivery_id: str) -> dict[str, Any]:
        return _checked(await self._call("get_delivery", delivery_id))

    async def get_cart(self) -> dict[str, Any]:
        return _checked(await self._call("get_cart"))

    async def add_product(self, picnic_id: str, count: int = 1) -> dict[str, Any]:
        return _checked(await self._call("add_product", picnic_id, count=count))

    async def get_user(self) -> dict[str, Any]:
        return _raw(await self._call("get_user"))

    async def remove_product(self, picnic_id: str, count: int = 1) -> dict[str, Any]:
        return _checked(await self._call("remove_product", picnic_id, count=count))

    async def clear_cart(self) -> dict[str, Any]:
        return _checked(await self._call("clear_cart"))

    async def get_categories(self, depth: int = 0) -> list[dict[str, Any]]:
        return await self._call("get_categories", depth=depth)

    async def get_article(self, article_id: str) -> dict[str, Any]:
        return _article_dict(await self._call("get_article", article_id))

    async def get_product_page(self, picnic_id: str) -> dict[str, Any]:
        """Fetch the raw product-details PML page.

        Mirrors the library's get_article request (Picnic headers +
        show_category_action), but returns the full unparsed page so callers
        can extract data the library drops — e.g. the Bündel-Bonus tiers.
        """
        path = (
            f"/pages/product-details-page-root?id={picnic_id}"
            "&show_category_action=true"
        )
        return await self._call("_get", path, add_picnic_headers=True)

    async def get_promo_page(self) -> dict[str, Any]:
        """Fetch the raw 'Diese Woche im Angebot' PML page (all current offers).

        The library has no offers endpoint; this is the page the app's promo
        section links to. Parsed by app.services.picnic.offers.
        """
        return await self._call("_get", "/pages/promo-page-root", add_picnic_headers=True)

    # ── Slot selection / checkout ──
    # The library has none of these; call the raw Picnic endpoints directly.
    # The flow is set_delivery_slot -> checkout_start -> initiate_payment -> poll
    # get_checkout_status; orchestrated by app.services.picnic.checkout.place_order.

    async def _ask_checkout(self, *request: Any) -> dict[str, Any]:
        """place_order reads Picnic's refusals itself, so a sure one that
        explains itself is handed on like an answer."""
        try:
            return await self._call(*request)
        except PicnicAPIError as e:
            if surely_refused(e) and _explains_checkout(e.answer):
                return e.answer
            raise

    async def get_delivery_slots(self) -> dict[str, Any]:
        return _checked(await self._call("get_delivery_slots"))

    async def set_delivery_slot(self, slot_id: str) -> dict[str, Any]:
        return _checked(await self._call("_post", "/cart/set_delivery_slot", {"slot_id": slot_id}))

    async def checkout_start(self, mts: int, resolve_key: str | None = None) -> dict[str, Any]:
        data: dict[str, Any] = {"mts": mts, "oos_article_ids": None}
        if resolve_key:
            data["resolve_key"] = resolve_key
        return await self._ask_checkout("_post", "/cart/checkout/start", data)

    async def initiate_payment(self, order_id: str) -> dict[str, Any]:
        data = {"order_id": order_id, "app_return_url": "nl.picnic-supermarkt://payment"}
        return await self._ask_checkout("_post", "/cart/checkout/initiate_payment", data)

    async def get_checkout_status(self, order_id: str) -> dict[str, Any]:
        # Verified live: status is keyed by order_id (the dashed "200-371-1144"
        # form from checkout/start), NOT the payment transaction_id — the latter
        # 404s. Shape: {"checkout_status": "FINISHED", "error": {}}.
        try:
            return await self._call("_get", f"/cart/checkout/order/{order_id}/status")
        except PicnicAPIError as e:
            if is_block(e):
                raise  # don't keep polling
            return e.answer


# --- The shared client ---

_client_singleton: PicnicClient | None = None


def get_picnic_client() -> PicnicClientProtocol:
    """The client itself, for whoever makes each request in a slot of the pacer
    (the groomer, the assistant). Everybody else takes it from there:
    pacing.page_picnic, a dependency on this one, or pacing.picnic_for."""
    global _client_singleton
    if _client_singleton is None:
        _client_singleton = PicnicClient()
    return _client_singleton
