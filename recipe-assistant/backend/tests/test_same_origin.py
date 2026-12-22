"""The guard in front of every route: a page from elsewhere cannot change anything here."""

import logging
import re

import pytest

from app.main import app
from app.same_origin import FOREIGN, SameOriginOnly
from tests.test_picnic_router import override_picnic_client  # noqa: F401 - a Picnic in memory

CHECKOUT = "/api/picnic/cart/checkout"
HERE = "192.168.178.25:8099"
ELSEWHERE = "https://boese.example"


@pytest.fixture
def shop(override_picnic_client):  # noqa: F811
    override_picnic_client.checkout_start_results = [{"order_id": "ord-9", "total_price": 5000}]
    return override_picnic_client


@pytest.mark.parametrize("host, origin", [
    (HERE, ELSEWHERE),
    (HERE, "http://192.168.178.25:8123"),               # another service of the same machine
    (HERE, "http://192.168.178.25"),
    (HERE, "null"),                                     # a sandboxed frame, a local file
    (HERE, ""),
    ("", "null"),
    ("", ""),
    ("", "http://"),
    (HERE, f"http://{HERE}.boese.example"),
    (HERE, f"http://boese.example/{HERE}"),
    (HERE, f"http://x@{HERE}"),
    ("inventar", "http://inventar:443"),
    ("inventar:80", "https://inventar"),
    ("[fd00::25]:8099", "http://[fd00::26]:8099"),
    ("[fd00::80]", "http://[fd00:"),
])
async def test_a_page_from_elsewhere_cannot_order(client, shop, caplog, host, origin):
    response = await client.post(CHECKOUT, headers={"Host": host, "Origin": origin})
    assert (response.status_code, response.json()) == (403, {"detail": {"error": FOREIGN}})
    assert shop.checkout_start_calls == [] and shop.initiate_payment_calls == []
    assert "/api/picnic/cart/checkout" in caplog.text    # so that somebody can find out why


@pytest.mark.parametrize("host, origin", [
    (HERE, f"http://{HERE}"),
    ("inventar", "http://inventar"),
    ("inventar:80", "http://inventar"),
    ("inventar", "https://inventar"),                   # something in between speaks TLS
    ("inventar:443", "https://inventar"),
    ("Inventar.Local:8099", "http://inventar.local:8099"),
    ("[fd00::25]:8099", "http://[fd00::25]:8099"),
    ("[fd00::80]", "http://[fd00::80]"),
])
async def test_the_own_page_can(client, shop, host, origin):
    response = await client.post(CHECKOUT, headers={"Host": host, "Origin": origin})
    assert response.status_code == 200 and len(shop.checkout_start_calls) == 1


async def test_without_an_origin_nothing_changes(client, shop):
    """The scanner, Home Assistant's rest commands, curl."""
    assert (await client.post(CHECKOUT, headers={"Host": HERE})).status_code == 200


async def test_ingress_passes_whatever_name_home_assistant_goes_by(client, shop):
    """Behind a proxy of its own the host it was asked for is not the one of the page."""
    response = await client.post(CHECKOUT, headers={
        "Host": "homeassistant:8123", "Origin": "https://zuhause.example",
        "X-Ingress-Path": "/api/hassio_ingress/abc"})
    assert response.status_code == 200


async def test_a_page_from_elsewhere_gets_no_leave_to_say_it_is_ingress(client):
    """For a header of its own the browser asks first, and is not told yes."""
    response = await client.options(CHECKOUT, headers={
        "Host": HERE, "Origin": ELSEWHERE, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "x-ingress-path"})
    assert response.status_code >= 400
    assert not [name for name in response.headers if name.startswith("access-control")]


async def test_reading_is_not_the_guards_business(client):
    """The browser keeps the answer from the page, as before."""
    for method in ("GET", "HEAD"):
        response = await client.request(method, "/api/persons/", headers={"Host": HERE, "Origin": ELSEWHERE})
        assert response.status_code != 403
        assert "access-control-allow-origin" not in response.headers


async def test_every_route_that_changes_something_is_guarded(client):
    refused = 0
    for path, methods in app.openapi()["paths"].items():
        for method in methods.keys() - {"get"}:
            url = re.sub(r"{\w+}", "1", path)
            response = await client.request(method, url, headers={"Host": HERE, "Origin": ELSEWHERE})
            assert response.status_code == 403, (method, path)
            refused += 1
    assert refused > 40


async def test_only_the_own_page_can_have_images_looked_up(client, images):
    """The run goes on in the background, so a refusal has to come before it starts."""
    path = "/api/inventory/backfill-images"
    assert (await client.post(path, headers={"Host": HERE, "Origin": ELSEWHERE})).status_code == 403
    assert images._task is None
    answer = await client.post(path, headers={"Host": HERE, "Origin": f"http://{HERE}"})
    assert (answer.status_code, images._task.done()) == (200, True), answer.text


@pytest.mark.parametrize("method, headers, passes", [
    ("POST", [(b"host", b"a"), (b"origin", b"http://b")], False),
    ("DELETE", [(b"host", b"a"), (b"origin", b"http://a"), (b"origin", b"http://b")], False),
    ("PATCH", [(b"host", b"a"), (b"host", b"b"), (b"origin", b"http://a")], False),
    ("PUT", [(b"host", b"a"), (b"origin", "http://ä".encode())], False),
    ("ANYTHING", [(b"origin", b"http://a")], False),
    ("POST", [(b"host", b"a"), (b"origin", b"http://a")], True),
    ("GET", [(b"host", b"a"), (b"origin", b"http://b")], True),
])
async def test_the_guard_answers_before_anything_is_read(caplog, method, headers, passes):
    caplog.set_level(logging.ERROR)
    reached, sent = [], []

    async def inner(scope, receive, send):
        reached.append((scope, receive, send))

    async def receive():
        raise AssertionError("the body is nobody's business")

    async def send(message):
        sent.append(message)
    scope = {"type": "http", "method": method, "path": "/", "headers": headers}
    await SameOriginOnly(inner)(scope, receive, send)
    assert reached == ([(scope, receive, send)] if passes else [])      # handed on as they are
    assert [m.get("status") for m in sent if m["type"] == "http.response.start"] == ([] if passes else [403])


async def test_the_guard_leaves_everything_but_requests_alone():
    reached = []

    async def inner(scope, receive, send):
        reached.append(scope["type"])
    await SameOriginOnly(inner)({"type": "lifespan"}, None, None)
    assert reached == ["lifespan"]
