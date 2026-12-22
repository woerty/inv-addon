"""Tests for the PicnicClient boundary over python-picnic-api2 2.x.

2.x returns pydantic models; the wrapper must hand callers the same raw dicts
the 1.x library returned (verified live against 1.3.4 on 2026-10-03), and must
raise -- not pass through -- when Picnic answers with an error payload.
The fake below stands in for the library's HTTP layer only: the model
classes and their parsing are the real ones.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from python_picnic_api2 import Cart, Delivery, DeliverySummary, SearchResult, User
from python_picnic_api2.session import PicnicAuthError

from app.config import get_settings
from app.services.picnic import setup
from app.services.picnic.client import (
    PicnicAPIError,
    PicnicClient,
    PicnicReauthRequired,
    _is_auth_error,
    get_picnic_client,
)
from app.services.picnic.login import PicnicLoginSession
from tests.groomer_fakes import blocked_picnic

CART = {
    "type": "ORDER",
    "id": "shopping_cart",
    "items": [
        {
            "type": "ORDER_LINE",
            "id": "line-1",
            "items": [{"type": "ORDER_ARTICLE", "id": "s1172792", "name": "Weidemilch"}],
        }
    ],
    "total_count": 4,
}
PICNIC_ERROR = {
    "error": {
        "code": "UNPROCESSABLE_CONTENT",
        "message": "Client version is required to preview the cart page.",
        "details": {},
    }
}
SEARCH_PAGE = {
    "body": {
        "child": {
            "children": [
                {
                    "type": "SELLING_UNIT_TILE",
                    "sellingUnit": {"id": "s1028032", "name": "Schlagsahne", "display_price": 89},
                }
            ]
        }
    }
}


class FakeLibrary:
    """Answers like python-picnic-api2 2.x, with canned payloads."""

    _picnic_headers = {"x-picnic-agent": "a", "x-picnic-did": "d"}

    def __init__(self, cart: dict = CART) -> None:
        self.cart = cart

    def get_cart(self):
        return Cart.from_api(self.cart)

    def add_product(self, product_id, count=1):
        return Cart.from_api(self.cart)

    def get_user(self):
        return User.from_api({"user_id": "u1", "firstname": "Chris"})

    def get_deliveries(self):
        return [DeliverySummary.from_api({"delivery_id": "d1", "status": "COMPLETED"})]

    def get_delivery(self, delivery_id):
        return Delivery.from_api({"delivery_id": delivery_id, "orders": []})

    def search(self, term):
        return SearchResult.from_page(SEARCH_PAGE)


def _client(library: FakeLibrary) -> PicnicClient:
    client = PicnicClient()
    client._inner = library  # skip login; _ensure_ready returns early
    return client


async def test_models_are_unwrapped_to_the_raw_payload():
    client = _client(FakeLibrary())

    assert await client.get_cart() == CART
    assert await client.add_product("s1172792") == CART
    assert (await client.get_user())["firstname"] == "Chris"
    assert await client.get_deliveries() == [{"delivery_id": "d1", "status": "COMPLETED"}]
    assert await client.get_delivery("d1") == {"delivery_id": "d1", "orders": []}


async def test_search_keeps_the_1x_group_shape():
    client = _client(FakeLibrary())

    groups = await client.search("sahne")

    assert groups == [
        {
            "items": [
                {
                    "id": "s1028032",
                    "name": "Schlagsahne",
                    "display_price": 89,
                    # None on every live hit, in 1.3.4 and 2.x alike.
                    "sole_article_id": None,
                }
            ]
        }
    ]


@pytest.mark.parametrize("status, body, message", [
    (429, {"error": {"code": "TOO_MANY_REQUESTS", "message": "Too many requests"}}, "Too many requests"),
    (403, {"message": "Forbidden"}, "Forbidden"),
    (500, {"error": {"code": "INTERNAL_SERVER_ERROR", "message": ""}}, "INTERNAL_SERVER_ERROR"),
    (500, {}, "NO_SEARCH_PAGE"),
    (429, "slow down", "NO_SEARCH_PAGE"),
])
async def test_a_blocked_search_raises_instead_of_finding_nothing(status, body, message):
    """The library ignores the HTTP status: a 429 used to read as "no hits"."""
    client, session = blocked_picnic(status, body)

    with pytest.raises(PicnicAPIError, match=message):
        await client.search("sahne")
    assert len(session.urls) == 1


async def test_a_search_without_hits_is_no_error():
    client, _ = blocked_picnic(200, {"id": "search-page-results", "body": {"child": {"children": []}}})

    assert await client.search("gibt es nicht") == [{"items": []}]


@pytest.mark.parametrize("path, call", [
    ("/cart/delivery_slots", lambda c: c.get_delivery_slots()),
    ("/cart/set_delivery_slot", lambda c: c.set_delivery_slot("slot-1")),
])
async def test_slot_calls_raise_on_an_error_payload(picnic_wire, path, call):
    picnic_wire.answers = {path: {"error": {"code": "SLOT_UNAVAILABLE", "message": "Nicht mehr frei"}}}
    with pytest.raises(PicnicAPIError) as raised:
        await call(PicnicClient())
    assert (raised.value.code, raised.value.message) == ("SLOT_UNAVAILABLE", "Nicht mehr frei")


async def test_error_payload_on_cart_read_raises():
    client = _client(FakeLibrary(cart=PICNIC_ERROR))

    with pytest.raises(PicnicAPIError, match="Client version is required"):
        await client.get_cart()


async def test_error_payload_on_cart_write_raises():
    """A rejected add must not look like a success: restock logged
    'cart delta=N' for adds Picnic had refused."""
    client = _client(FakeLibrary(cart=PICNIC_ERROR))

    with pytest.raises(PicnicAPIError):
        await client.add_product("s1172792", count=2)


def test_library_auth_error_counts_as_auth_error():
    assert _is_auth_error(PicnicAuthError("Picnic authentication error"))
    assert not _is_auth_error(ValueError("boom"))


async def test_article_keeps_the_1x_name_and_adds_parsed_fields():
    from python_picnic_api2 import Article

    class Library(FakeLibrary):
        def get_article(self, article_id, add_category=False):
            return Article(
                id=article_id, name="Gut&Günstig Schlagsahne", unit_quantity="200 ml",
                image_id="img1", description="Sahne",
            )

    article = await _client(Library()).get_article("s1028032")

    assert article == {
        "id": "s1028032", "name": "Gut&Günstig Schlagsahne",
        "unit_quantity": "200 ml", "image_id": "img1", "description": "Sahne",
    }


async def test_unparseable_article_stays_none():
    class Library(FakeLibrary):
        def get_article(self, article_id, add_category=False):
            return None

    assert await _client(Library()).get_article("s1") is None


class _Response:
    def __init__(self, status: int, location: str | None = None) -> None:
        self.status_code = status
        self.headers = {"Location": location} if location else {}


class _Session:
    """Replays Picnic's GTIN redirect chain as observed live."""

    def __init__(self, *responses: _Response) -> None:
        self.responses = list(responses)
        self.urls: list[str] = []
        self.headers: list[dict | None] = []

    def get(self, url, **kwargs):
        self.urls.append(url)
        self.headers.append(kwargs.get("headers"))
        return self.responses.pop(0)


def _gtin_client(*responses: _Response) -> tuple[PicnicClient, _Session]:
    library = FakeLibrary()
    library.session = _Session(*responses)
    return _client(library), library.session


async def test_gtin_lookup_reads_the_id_from_the_resolver_redirect():
    client, session = _gtin_client(
        _Response(301, "https://gtin-resolver-prod.de.picnicinternational.com/qr/gtin/4311501490426"),
        _Response(302, "https://picnic.app/link/store/storefront/product-detail;id=s1028032"),
    )

    assert await client.gtin_picnic_id("4311501490426") == "s1028032"
    assert len(session.urls) == 2  # no product page fetch
    assert session.headers == [FakeLibrary._picnic_headers] * 2


def test_picnic_library_still_carries_the_agent_headers():
    """gtin_picnic_id sends the instance's private _picnic_headers; a library
    update that renames them must fail here, not in production."""
    import python_picnic_api2

    headers = python_picnic_api2.PicnicAPI(auth_token="x")._picnic_headers
    assert {"x-picnic-agent", "x-picnic-did"} <= set(headers)


async def test_gtin_lookup_unknown_ean_is_a_miss():
    client, _ = _gtin_client(
        _Response(301, "https://gtin-resolver-prod.de.picnicinternational.com/qr/gtin/4337256386500"),
        _Response(302, "https://picnic.app/link/store/storefront"),
    )

    assert await client.gtin_picnic_id("4337256386500") is None


async def test_gtin_lookup_throttled_raises_instead_of_missing():
    client, _ = _gtin_client(_Response(429))

    with pytest.raises(PicnicAPIError, match="HTTP_429"):
        await client.gtin_picnic_id("4311501490426")


async def test_after_a_2fa_wall_calls_stop_logging_in(monkeypatch, tmp_path):
    """A dead token on a 2FA account: re-login once, then stop -- every call
    used to try the password login again."""
    import python_picnic_api2

    from app.config import get_settings

    monkeypatch.setenv("PICNIC_MAIL", "test@example.com")
    monkeypatch.setenv("PICNIC_PASSWORD", "secret")
    monkeypatch.setenv("PICNIC_TOKEN_PATH", str(tmp_path / "token.json"))
    get_settings.cache_clear()
    logins = []

    class TwoFactorWall:
        def __init__(self, **kwargs):
            self.session = SimpleNamespace(request=lambda *args, **kwargs: None)

        def login(self, username, password):
            logins.append(username)
            raise python_picnic_api2.Picnic2FARequired("2FA")

    monkeypatch.setattr(python_picnic_api2, "PicnicAPI", TwoFactorWall)

    class DeadToken(FakeLibrary):
        def get_cart(self):
            raise PicnicAuthError("Picnic authentication error")

    client = _client(DeadToken())

    with pytest.raises(PicnicReauthRequired):
        await client.get_cart()
    with pytest.raises(PicnicReauthRequired):
        await client.get_cart()
    assert logins == ["test@example.com"]


# --- Requests without an answer ---

TIMEOUT = (10, 30)  # connect, read


async def test_every_request_has_a_timeout_also_after_a_new_login(picnic_wire):
    picnic_wire.dead_tokens = {"old"}
    client = PicnicClient()
    await client.get_cart()
    await client.add_product("s1", count=2)
    await client.set_delivery_slot("slot-1")

    assert picnic_wire.paths == [
        "/cart", "/user/login", "/cart", "/cart/add_product", "/cart/set_delivery_slot"]
    assert picnic_wire.timeouts == [TIMEOUT] * 5


async def test_a_callers_own_timeout_wins(picnic_wire):
    with pytest.raises(PicnicAPIError):  # an answer without a redirect
        await PicnicClient().gtin_picnic_id("4311501490426")
    assert picnic_wire.timeouts == [15]


async def test_both_login_flows_have_the_timeout_too(picnic_wire, monkeypatch, capsys):
    picnic_wire.answers = {"/user/login": {"second_factor_authentication_required": True}}
    session = PicnicLoginSession()
    assert await session.start() == "awaiting_2fa"
    await session.send_code("SMS")
    await session.verify("123456")
    await get_picnic_client().get_cart()  # the client rebuilt after it

    answers = iter(["SMS", "123456"])
    monkeypatch.setattr("builtins.input", lambda: next(answers))
    assert setup.main() == 0

    login = ["/user/login", "/user/2fa/generate", "/user/2fa/verify"]
    assert picnic_wire.paths == [*login, "/cart", *login, "/user"]
    assert picnic_wire.timeouts == [TIMEOUT] * 8


async def test_an_add_without_an_answer_is_asked_once_and_keeps_the_login(picnic_wire):
    picnic_wire.silent = {"/cart/add_product"}
    with pytest.raises(requests.ReadTimeout):
        async with asyncio.timeout(5):  # it would wait forever
            await PicnicClient().add_product("s1")
    assert picnic_wire.paths == ["/cart/add_product"]
    assert _stored_token() == "old"


async def test_an_unreachable_picnic_is_no_answer_whatever_the_ean(picnic_wire):
    """The error carries the URL. "401" in an EAN is no rejected token, and
    "404" does not mean that Picnic doesn't know it."""
    ean = "4014404900057"
    picnic_wire.unreachable = {f"/de/qr/gtin/{ean}"}
    client = PicnicClient()
    for look_up in (client.gtin_picnic_id, client.get_article_by_gtin):
        with pytest.raises(requests.ConnectTimeout, match=ean):
            await look_up(ean)
    assert picnic_wire.paths == [f"/de/qr/gtin/{ean}"] * 2
    assert _stored_token() == "old"


# --- Rejected token or not: by the status, never by the text ---

EAN = "4014404900057"  # holds a "401" and a "404"
GTIN = f"/de/qr/gtin/{EAN}"
PRODUCT_PAGE = "/pages/product-details-page-root"
BLOCKED = "<html><title>Access denied</title>401 404 unauthorized, not found</html>"


@pytest.mark.parametrize("status", [429, 403, 404, 500])
async def test_a_refused_gtin_lookup_never_logs_in(picnic_wire, status):
    picnic_wire.pages = {GTIN: (status, BLOCKED)}
    with pytest.raises(PicnicAPIError, match=f"HTTP_{status}"):
        await PicnicClient().gtin_picnic_id(EAN)
    assert picnic_wire.paths == [GTIN]
    assert _stored_token() == "old"


@pytest.mark.parametrize("status", [403, 429, 502])
async def test_a_blocked_page_never_logs_in(picnic_wire, status):
    path = "/deliveries/200-401-1144"
    picnic_wire.pages = {path: (status, BLOCKED)}
    with pytest.raises(ValueError, match=f"HTTP {status}.*200-401-1144"):  # the library's error
        await PicnicClient().get_delivery("200-401-1144")
    assert picnic_wire.paths == [path]
    assert _stored_token() == "old"


@pytest.mark.parametrize("look_up", ["gtin_picnic_id", "get_cart"])
@pytest.mark.parametrize("body", ["", "<html>Unauthorized</html>", "nope"])
async def test_a_401_logs_in_once_and_asks_again(picnic_wire, look_up, body):
    path, args = (GTIN, [EAN]) if look_up == "gtin_picnic_id" else ("/cart", [])
    picnic_wire.pages = {path: (401, body)}
    client = PicnicClient()
    for _ in range(2):  # it stays: one login, no more, also not with the next call
        with pytest.raises(PicnicReauthRequired):
            await getattr(client, look_up)(*args)
    assert picnic_wire.paths == [path, "/user/login", path]
    assert _stored_token() == "fresh"


@pytest.mark.parametrize("code", ["AUTH_ERROR", "AUTH_INVALID_CRED"])
async def test_an_auth_error_payload_logs_in_once(picnic_wire, code):
    picnic_wire.answers = {"/cart": {"error": {"code": code, "message": "token expired"}}}
    with pytest.raises(PicnicReauthRequired):
        await PicnicClient().get_cart()
    assert picnic_wire.paths == ["/cart", "/user/login", "/cart"]
    assert _stored_token() == "fresh"


# --- A refusal in JSON is no answer ---

#: The library drops the HTTP status of anything that is JSON.
JSON_REFUSALS = {
    "forbidden": (403, '{"message": "Forbidden"}', "Forbidden"),
    "too many": (429, '{"message": "Too Many Requests"}', "Too Many Requests"),
    "internal": (500, '{"error": "Internal Server Error"}', "Internal Server Error"),
    "nothing": (503, "{}", ""),
    "with a code": (404, '{"error": {"code": "NOT_FOUND", "message": "gone"}}', "gone"),
}


@pytest.mark.parametrize("status, body, message", JSON_REFUSALS.values(), ids=JSON_REFUSALS)
@pytest.mark.parametrize("path, call", [
    ("/cart", lambda c: c.get_cart()),
    ("/cart/add_product", lambda c: c.add_product("s1")),
    ("/cart/remove_product", lambda c: c.remove_product("s1")),
    ("/cart/clear", lambda c: c.clear_cart()),
    ("/deliveries/d1", lambda c: c.get_delivery("d1")),
    ("/cart/delivery_slots", lambda c: c.get_delivery_slots()),
], ids=lambda v: v if isinstance(v, str) else "")
async def test_a_refusal_in_json_raises_with_its_status(picnic_wire, path, call, status, body, message):
    picnic_wire.pages = {path: (status, body)}
    with pytest.raises(PicnicAPIError) as e:
        await call(PicnicClient())
    assert (e.value.status_code, e.value.message) == (status, message)
    assert picnic_wire.paths == [path]      # asked once, and no login
    assert _stored_token() == "old"


async def test_a_json_401_is_a_rejected_token_unless_it_names_something_else(picnic_wire):
    picnic_wire.pages = {"/cart": (401, '{"message": "Unauthorized"}')}
    with pytest.raises(PicnicReauthRequired):
        await PicnicClient().get_cart()
    assert picnic_wire.paths == ["/cart", "/user/login", "/cart"]

    picnic_wire.paths.clear()
    picnic_wire.pages = {"/cart": (401, '{"error": {"code": "PAYMENT_METHOD_INVALID", "message": "no"}}')}
    with pytest.raises(PicnicAPIError, match="PAYMENT_METHOD_INVALID"):
        await PicnicClient().get_cart()
    assert picnic_wire.paths == ["/cart"]


@pytest.mark.parametrize("status", [401, 400])
async def test_an_auth_code_logs_in_whatever_its_status(picnic_wire, status):
    picnic_wire.pages = {"/cart": (status, json.dumps({"error": {"code": "AUTH_ERROR", "message": "expired"}}))}
    with pytest.raises(PicnicReauthRequired):
        await PicnicClient().get_cart()
    assert picnic_wire.paths == ["/cart", "/user/login", "/cart"]


async def test_the_second_factor_is_asked_for_whatever_the_status(picnic_wire):
    """Signing in is left to the library, also when Picnic words it as a refusal."""
    picnic_wire.dead_tokens = {"old"}
    picnic_wire.pages = {"/user/login": (403, '{"second_factor_authentication_required": true}')}
    with pytest.raises(PicnicReauthRequired, match="2FA"):
        await PicnicClient().get_cart()


def _known_to_picnic(picnic_wire) -> None:
    """The GTIN lookup leads to a product page."""
    picnic_wire.redirects = {GTIN: "https://picnic.app/link/store/storefront/product-detail;id=s401404"}


@pytest.mark.parametrize("page", [(404, ""), (404, "<html>Not found</html>")])
async def test_a_404_behind_the_gtin_lookup_is_a_miss(picnic_wire, page):
    _known_to_picnic(picnic_wire)
    picnic_wire.pages = {PRODUCT_PAGE: page}
    assert await PicnicClient().get_article_by_gtin(EAN) is None
    assert picnic_wire.paths[-1] == PRODUCT_PAGE
    assert _stored_token() == "old"


@pytest.mark.parametrize("status", [403, 429, 500])
async def test_a_block_behind_the_gtin_lookup_is_no_miss_and_no_login(picnic_wire, status):
    _known_to_picnic(picnic_wire)
    picnic_wire.pages = {PRODUCT_PAGE: (status, BLOCKED)}
    with pytest.raises(ValueError, match=f"HTTP {status}"):
        await PicnicClient().get_article_by_gtin(EAN)
    assert picnic_wire.paths.count(PRODUCT_PAGE) == 1 and "/user/login" not in picnic_wire.paths
    assert _stored_token() == "old"


async def test_a_401_behind_the_gtin_lookup_logs_in(picnic_wire):
    _known_to_picnic(picnic_wire)
    picnic_wire.pages = {PRODUCT_PAGE: (401, "")}
    with pytest.raises(PicnicReauthRequired):
        await PicnicClient().get_article_by_gtin(EAN)
    assert picnic_wire.paths.count("/user/login") == 1
    assert _stored_token() == "fresh"


# --- A login that does not help is not repeated ---

LOGIN = "/user/login"
MINUTE = 60


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


def _no_login(picnic_wire, answer: str) -> None:
    """The stored token is rejected, and so is every login."""
    picnic_wire.dead_tokens = {"old"}
    if answer == "no answer":
        picnic_wire.silent = {LOGIN}
    elif answer == "unreachable":
        picnic_wire.unreachable = {LOGIN}
    elif answer == "wrong password":
        picnic_wire.answers = {LOGIN: {"error": {"code": "AUTH_INVALID_CRED", "message": "nope"}}}
    elif answer == "no token":  # an error the library hands on like an answer
        picnic_wire.answers = {LOGIN: {"error": {"code": "TOO_MANY_REQUESTS", "message": "slow down"}}}
        picnic_wire.tokenless = {LOGIN}
    else:
        picnic_wire.pages = {LOGIN: (int(answer), BLOCKED)}


NO_LOGIN = ["403", "429", "500", "no answer", "unreachable", "wrong password", "no token"]


@pytest.mark.parametrize("answer", NO_LOGIN)
async def test_a_failed_login_is_not_repeated_for_ten_minutes(picnic_wire, answer):
    _no_login(picnic_wire, answer)
    clock = Clock()
    client = PicnicClient(clock)

    for _ in range(4):
        with pytest.raises(PicnicReauthRequired):
            await client.get_cart()
    assert picnic_wire.paths == ["/cart", LOGIN]       # the other three asked nothing

    clock.now += 10 * MINUTE - 1
    with pytest.raises(PicnicReauthRequired):
        await client.get_cart()
    assert picnic_wire.paths.count(LOGIN) == 1
    clock.now += 1
    for _ in range(4):
        with pytest.raises(PicnicReauthRequired):
            await client.get_cart()
    assert picnic_wire.paths.count(LOGIN) == 2


async def _logins(picnic_wire, client: PicnicClient, clock: Clock, hours: float) -> list[float]:
    """Ask for the cart every ten minutes; after how many minutes there was a login."""
    start, at = clock.now, []
    while clock.now <= start + hours * 60 * MINUTE:
        before = picnic_wire.paths.count(LOGIN)
        with pytest.raises(PicnicReauthRequired):
            await client.get_cart()
        if picnic_wire.paths.count(LOGIN) > before:
            at.append((clock.now - start) / MINUTE)
        clock.now += 10 * MINUTE
    return at


@pytest.mark.parametrize("rejected", ["login", "token"])
async def test_the_wait_grows_while_logins_do_not_help(picnic_wire, rejected):
    """The mirror for ass3 reads the cart every half an hour, day and night."""
    if rejected == "login":
        _no_login(picnic_wire, "403")
    else:
        picnic_wire.dead_tokens = {"old", "fresh"}
    clock = Clock()
    client = PicnicClient(clock)
    assert await _logins(picnic_wire, client, clock, hours=14) == [0, 10, 70, 70 + 6 * 60, 70 + 12 * 60]

    picnic_wire.pages, picnic_wire.dead_tokens = {}, {"old"}    # the block is over
    clock.now += 6 * 60 * MINUTE
    await client.get_cart()

    picnic_wire.dead_tokens = {"old", "fresh"}
    clock.now += 60 * MINUTE
    assert await _logins(picnic_wire, client, clock, hours=2) == [0, 10, 70]


async def test_a_persons_login_starts_the_waits_anew(picnic_wire, client):
    clock = Clock()
    get_picnic_client()._clock = clock
    _no_login(picnic_wire, "403")
    assert await _logins(picnic_wire, get_picnic_client(), clock, hours=1.5) == [0, 10, 70]

    picnic_wire.pages = {}
    assert (await client.post("/api/picnic/login/start")).json() == {"status": "ok"}
    get_picnic_client()._clock = clock
    picnic_wire.dead_tokens = {"old", "fresh"}
    assert await _logins(picnic_wire, get_picnic_client(), clock, hours=1.5) == [0, 10, 70]


async def test_a_login_leaves_a_newer_token_on_the_disk(picnic_wire):
    """Somebody logged in on the page while a call with the old token was under way."""
    picnic_wire.dead_tokens = {"old"}
    client = PicnicClient()
    await client._ensure_ready()
    Path(get_settings().picnic_token_path).write_text(json.dumps({"token": "newer"}))
    picnic_wire.pages = {LOGIN: (403, BLOCKED)}
    with pytest.raises(PicnicReauthRequired):
        await client.get_cart()
    assert _stored_token() == "newer"


async def test_a_failed_login_deletes_the_rejected_token(picnic_wire):
    _no_login(picnic_wire, "403")
    with pytest.raises(PicnicReauthRequired):
        await PicnicClient().get_cart()
    assert not Path(get_settings().picnic_token_path).exists()


async def test_a_failed_first_login_is_not_repeated_either(picnic_wire):
    """Without a stored token the first call logs in."""
    Path(get_settings().picnic_token_path).unlink()
    picnic_wire.pages = {LOGIN: (403, BLOCKED)}
    client = PicnicClient()
    for _ in range(4):
        with pytest.raises(PicnicReauthRequired):
            await client.get_cart()
    assert picnic_wire.paths == [LOGIN]


@pytest.mark.parametrize("stored", [True, False], ids=["stored token", "no token"])
async def test_a_fresh_token_that_is_rejected_too_ends_the_logins(picnic_wire, stored):
    if not stored:
        Path(get_settings().picnic_token_path).unlink()
    picnic_wire.dead_tokens = {"old", "fresh"}
    clock = Clock()
    client = PicnicClient(clock)

    for _ in range(4):
        with pytest.raises(PicnicReauthRequired):
            await client.get_cart()
    assert picnic_wire.paths == (["/cart", LOGIN, "/cart"] if stored else [LOGIN, "/cart"])

    clock.now += 10 * MINUTE
    picnic_wire.dead_tokens = {"old"}                  # the block is over
    await client.get_cart()
    assert picnic_wire.paths.count(LOGIN) == 1         # the token was good all along


async def test_calls_at_the_same_time_share_one_login(picnic_wire):
    """A page asks for the status, the cart and the orders at once."""
    picnic_wire.dead_tokens = {"old"}
    client = PicnicClient()
    await asyncio.gather(*(client.get_cart() for _ in range(4)))
    assert picnic_wire.paths.count(LOGIN) == 1
    assert _stored_token() == "fresh"

    _no_login(picnic_wire, "403")
    picnic_wire.dead_tokens = {"old", "fresh"}
    client = PicnicClient()
    results = await asyncio.gather(*(client.get_cart() for _ in range(4)), return_exceptions=True)
    assert {type(r) for r in results} == {PicnicReauthRequired}
    assert picnic_wire.paths.count(LOGIN) == 2


async def test_a_token_that_expires_later_logs_in_again(picnic_wire):
    picnic_wire.dead_tokens = {"old"}
    clock = Clock()
    client = PicnicClient(clock)
    await client.get_cart()
    clock.now += 10 * MINUTE
    picnic_wire.dead_tokens = {"old", "fresh"}
    picnic_wire.fresh_token = "fresher"
    await client.get_cart()
    assert picnic_wire.paths.count(LOGIN) == 2
    assert _stored_token() == "fresher"


async def test_a_persons_login_ends_the_wait(picnic_wire, client):
    """They can always log in on the page; the next call uses their token."""
    _no_login(picnic_wire, "403")
    for _ in range(2):
        r = await client.get("/api/picnic/cart")
        assert (r.status_code, r.json()) == (503, {"detail": {"error": "picnic_reauth_required"}})
    assert (await client.get("/api/picnic/status")).json()["needs_login"] is True
    assert picnic_wire.paths == ["/cart", LOGIN]

    assert (await client.post("/api/picnic/login/start")).status_code == 503   # theirs is refused too
    assert picnic_wire.paths.count(LOGIN) == 2
    assert (await client.get("/api/picnic/cart")).status_code == 503            # and doesn't end the wait
    assert picnic_wire.paths.count(LOGIN) == 2

    picnic_wire.pages = {}
    assert (await client.post("/api/picnic/login/start")).json() == {"status": "ok"}
    assert (await client.get("/api/picnic/cart")).status_code == 200
    assert picnic_wire.paths == ["/cart", LOGIN, LOGIN, LOGIN, "/cart"]


def _stored_token() -> str:
    return json.loads(Path(get_settings().picnic_token_path).read_text())["token"]
