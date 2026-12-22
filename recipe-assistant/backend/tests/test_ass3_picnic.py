"""Picnic over the ass3 link: delivery windows, orders and above all the cart: the cart as the apps get it, setting a product to
a count and emptying it without buying twice or undoing what somebody else has just done,
the time limit of everything that asks Picnic, and the search's memory.

The link itself is covered in test_ass3_link.py, the waiting for a slot in
test_ass3_link_pace.py, lists for the cart in test_cart_fill.py.
"""

import asyncio
import copy
import logging
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import requests
from sqlalchemy import select

from app.main import app
from app.models.inventory import InventoryItem, StorageLocation
from app.models.log import InventoryLog
from app.models.picnic import PicnicDeliveryImport, PicnicEanLink, PicnicProduct
from app.models.tracked_product import TrackedProduct
from app.services import ass3_essen, ass3_link, ass3_picnic, plan_ops, restock, restock_queue
from app.services.ass3_link import Ass3Link
from app.services.ass3_picnic import cart_counts, cart_payload
from app.services.cart_claim import claim_cart
from app.services.picnic import searches
from app.services.picnic.client import PicnicClient, PicnicReauthRequired, get_picnic_client
from app.services.picnic.pacing import PacedPicnic, pacer
from tests.conftest import TestingSessionLocal
from tests.fixtures.picnic.fake_client import FakePicnicClient
from tests.test_ass3_link import Ass3Stub, _cmd, _seed_milk, _settings

BARCODE = "4014400900057"
#: Every command that changes the cart, on the cart {"s100": 2}: the method, and what is in it then.
CHANGES = {
    "cart_set": ({"picnic_id": "s100", "count": 5, "seen": 2}, "add_product", {"s100": 5}),
    "cart_clear": ({"seen": [{"picnic_id": "s100", "count": 2}]}, "clear_cart", {}),
    "cart_add": ({"picnic_id": "s100", "count": 1}, "add_product", {"s100": 3}),
    "cart_remove": ({"picnic_id": "s100", "count": 1}, "remove_product", {"s100": 1}),
}
changes = pytest.mark.parametrize("action", CHANGES)


@pytest.fixture
def picnic() -> FakePicnicClient:
    return FakePicnicClient()


@pytest.fixture
def stub() -> Ass3Stub:
    return Ass3Stub()


@pytest.fixture
async def cart_link(stub, picnic, monkeypatch):
    for name in ("RESTOCK_SETTLE_S", "RESTOCK_PAUSE_S", "RESTOCK_BUSY_PAUSE_S"):
        monkeypatch.setattr(restock_queue, name, 0)
    monkeypatch.setattr(ass3_essen, "CART_JOB_PAUSE_S", 0)
    monkeypatch.setattr(pacer, "gap_s", 0)
    # Fresh: a lock that somebody has waited for belongs to its event loop.
    lock = asyncio.Lock()
    monkeypatch.setattr(restock, "restock_lock", lock)
    monkeypatch.setattr(ass3_essen, "restock_lock", lock)
    plan_ops.forget_live_cart()
    link = Ass3Link(
        _settings(),
        session_factory=TestingSessionLocal,
        picnic_factory=lambda: PacedPicnic(picnic, "link"),
        transport=httpx.MockTransport(stub.handler),
        today=lambda: date(2026, 12, 21),
    )
    yield link
    await link.aclose()
    plan_ops.forget_live_cart()


@pytest.fixture
async def page(client, picnic, monkeypatch):
    """The page of the add-on, with the same Picnic."""
    from app.config import get_settings

    monkeypatch.setenv("PICNIC_MAIL", "test@example.com")
    monkeypatch.setenv("PICNIC_PASSWORD", "secret")
    get_settings.cache_clear()
    monkeypatch.setitem(app.dependency_overrides, get_picnic_client, lambda: picnic)
    return client


async def _data(link: Ass3Link, action: str, args: dict | None = None) -> dict:
    result = await link.execute(_cmd(action, args))
    assert result["ok"], result
    return result["data"]


async def _error(link: Ass3Link, action: str, args: dict | None = None, **kwargs) -> str:
    result = await link.execute(_cmd(action, args, **kwargs))
    assert not result["ok"], result
    return result["error"]


def _set(count: int, seen: int, picnic_id: str = "s100") -> dict:
    return {"picnic_id": picnic_id, "count": count, "seen": seen}


def _seen(**counts: int) -> dict:
    return {"seen": [{"picnic_id": picnic_id, "count": count} for picnic_id, count in counts.items()]}


def _count_calls(picnic, method: str) -> list[tuple]:
    calls, answer = [], getattr(picnic, method)

    async def counted(*args, **kwargs):
        calls.append(args)
        return await answer(*args, **kwargs)

    setattr(picnic, method, counted)
    return calls


class Held:
    """A method of Picnic that is asked, and answers only when `go_on` is set."""

    def __init__(self, picnic, method: str) -> None:
        self.asked, self.go_on = asyncio.Event(), asyncio.Event()
        answer = getattr(picnic, method)

        async def held(*args, **kwargs):
            self.asked.set()
            await self.go_on.wait()
            return await answer(*args, **kwargs)

        setattr(picnic, method, held)


@asynccontextmanager
async def _slot_taken():
    """Somebody else is at Picnic meanwhile."""
    async def hold() -> None:
        async with pacer.slot("groomer.search"):
            taken.set()
            await free.wait()

    taken, free = asyncio.Event(), asyncio.Event()
    holding = asyncio.create_task(hold())
    await taken.wait()
    try:
        yield
    finally:
        free.set()
        await holding


def _nothing_changed(picnic) -> bool:
    return (picnic.added_products, picnic.removed_products) == ([], [])


# ── The cart as the apps get it ──


def _raw(*lines: tuple[str, int, int | None], **more) -> dict:
    return {"items": [
        {"items": [{
            "id": picnic_id, "name": picnic_id.upper(), "price": price, "unit_quantity": "1 L", "image_ids": ["abc"],
            "decorators": [{"type": "QUANTITY", "quantity": count}],
        }]} for picnic_id, count, price in lines
    ]} | more


async def test_undeliverable_lines_have_no_price_and_do_not_count():
    cart = cart_payload(_raw(("s1", 2, 199), ("s2", 3, 99999), ("s3", 1, None)))
    image = "https://storefront-prod.de.picnicinternational.com/static/images/abc/small.png"
    assert cart == {
        "items": [
            {"picnic_id": "s1", "name": "S1", "unit_quantity": "1 L", "count": 2, "price_cents": 199,
             "image_url": image, "deliverable": True},
            {"picnic_id": "s2", "name": "S2", "unit_quantity": "1 L", "count": 3, "price_cents": None,
             "image_url": image, "deliverable": False},
            {"picnic_id": "s3", "name": "S3", "unit_quantity": "1 L", "count": 1, "price_cents": None,
             "image_url": image, "deliverable": True},
        ],
        "total_cents": 398,
        "slot": None,
    }
    assert ass3_picnic.UNDELIVERABLE_CENTS == 99999


async def test_cart_total_prefers_picnics_own():
    lines = [("s1", 2, 199)]
    assert cart_payload(_raw(*lines, checkout_total_price=350, total_price=380))["total_cents"] == 350
    assert cart_payload(_raw(*lines, total_price=380))["total_cents"] == 380
    for nothing in (0, -1, None, "350", 350.0, True):
        raw = _raw(*lines, checkout_total_price=nothing, total_price=nothing)
        assert cart_payload(raw)["total_cents"] == 398, nothing
    assert cart_payload({"items": [], "checkout_total_price": 0})["total_cents"] == 0


async def test_a_line_of_the_older_form():
    raw = {"items": [{"id": "s1", "name": "Milch", "count": 2, "price": 99, "image_id": "old"}]}
    [line] = cart_payload(raw)["items"]
    assert (line["count"], line["price_cents"], line["unit_quantity"]) == (2, 99, None)
    assert line["image_url"].endswith("/old/small.png")


async def test_a_product_in_two_lines_counts_once():
    assert cart_counts(cart_payload(_raw(("s1", 2, 199), ("s2", 1, 99), ("s1", 1, 150)))) == {"s1": 3, "s2": 1}


async def test_an_answer_without_a_cart_is_no_empty_cart(cart_link, picnic):
    """The app would show an empty one, and somebody would fill it again."""
    async def nonsense():
        return {"message": "Bitte später noch einmal"}

    picnic.get_cart = nonsense
    assert await _error(cart_link, "cart_get") == "picnic_error"
    assert await _error(cart_link, "cart_set", _set(2, 0)) == "picnic_error"
    assert _nothing_changed(picnic)


# ── cart_get ──


async def test_cart_get_is_cached_until_the_cart_changes(cart_link, picnic, monkeypatch):
    now = 1000.0
    cart_link._clock = lambda: now
    picnic.cart_items = {"s100": 2}
    reads = _count_calls(picnic, "get_cart")

    before = datetime.now(UTC)
    first = await _data(cart_link, "cart_get")
    assert cart_counts(first["cart"]) == {"s100": 2}
    read_at = datetime.fromisoformat(first["read_at"])
    assert read_at.utcoffset() == timedelta(0)
    assert before - timedelta(seconds=1) <= read_at <= datetime.now(UTC)
    assert (len(reads), len(cart_link._picnic_commands)) == (1, 1)

    now += 59
    async with _slot_taken():                               # it doesn't even wait for one
        assert await _data(cart_link, "cart_get") == first
    assert (len(reads), len(cart_link._picnic_commands)) == (1, 1)
    now += 1
    await _data(cart_link, "cart_get")
    assert len(reads) == 2

    await _data(cart_link, "cart_set", _set(3, 2))          # read, and read back
    assert len(reads) == 4
    assert cart_counts((await _data(cart_link, "cart_get"))["cart"]) == {"s100": 3}
    assert len(reads) == 5
    plan_ops.forget_live_cart()                             # the page, say
    await _data(cart_link, "cart_get")
    await _data(cart_link, "cart_get")
    assert len(reads) == 6


@changes
async def test_a_lost_answer_drops_the_cached_cart(cart_link, picnic, action):
    """It may have worked: what the app sees next is Picnic's word."""
    args, method, after = CHANGES[action]
    picnic.cart_items = {"s100": 2}
    await _data(cart_link, "cart_get")
    work = getattr(picnic, method)

    async def answer_lost(*args, **kwargs):
        await work(*args, **kwargs)
        raise requests.ReadTimeout("Read timed out.")

    setattr(picnic, method, answer_lost)
    assert await _error(cart_link, action, args) == "picnic_error"
    assert cart_counts((await _data(cart_link, "cart_get"))["cart"]) == after


async def test_no_cached_cart_while_a_change_is_on_its_way(cart_link, picnic, page):
    """Nobody knows whether it is in the cart already."""
    picnic.cart_items = {"s100": 2}
    await _data(cart_link, "cart_get")
    held = Held(picnic, "add_product")
    adding = asyncio.create_task(page.post("/api/picnic/cart/add", json={"picnic_id": "s200", "count": 1}))
    await held.asked.wait()
    asking = asyncio.create_task(_data(cart_link, "cart_get"))
    await asyncio.sleep(0.02)
    assert not asking.done()                                # it queues up behind the change
    held.go_on.set()
    assert cart_counts((await asking)["cart"]) == {"s100": 2, "s200": 1}
    assert (await adding).status_code == 200


@pytest.mark.parametrize("use", ["fill", "checkout"])
async def test_no_cached_cart_while_somebody_fills_or_orders_it(cart_link, picnic, use):
    reads = _count_calls(picnic, "get_cart")
    await _data(cart_link, "cart_get")
    with claim_cart(use):
        await _data(cart_link, "cart_get")
        await _data(cart_link, "cart_get")
    assert len(reads) == 3


async def test_a_cart_from_before_a_change_is_not_cached(cart_link, picnic):
    """The page changes it while the answer of the read is under way."""
    held = Held(picnic, "get_cart")
    reading = asyncio.create_task(_data(cart_link, "cart_get"))
    await held.asked.wait()
    plan_ops.forget_live_cart()
    held.go_on.set()
    await reading
    picnic.cart_items = {"s100": 1}
    assert cart_counts((await _data(cart_link, "cart_get"))["cart"]) == {"s100": 1}


# ── cart_set ──


async def test_cart_set_adds_and_removes_the_difference(cart_link, picnic):
    picnic.cart_items = {"s100": 2, "s200": 1}
    data = await _data(cart_link, "cart_set", _set(5, 2))
    assert (cart_counts(data["cart"]), data["changed"]) == ({"s100": 5, "s200": 1}, True)
    assert (picnic.added_products, picnic.removed_products) == ([("s100", 3)], [])
    data = await _data(cart_link, "cart_set", _set(0, 5))
    assert (cart_counts(data["cart"]), data["changed"]) == ({"s200": 1}, True)
    assert (picnic.added_products, picnic.removed_products) == ([("s100", 3)], [("s100", 5)])


async def test_cart_set_twice_buys_once(cart_link, picnic):
    assert (await _data(cart_link, "cart_set", _set(2, 0)))["changed"] is True
    again = await _data(cart_link, "cart_set", _set(2, 0))
    assert (cart_counts(again["cart"]), again["changed"]) == ({"s100": 2}, False)
    assert picnic.added_products == [("s100", 2)]


async def test_cart_set_refuses_when_somebody_else_changed_it(cart_link, picnic):
    picnic.cart_items = {"s100": 1}
    assert await _error(cart_link, "cart_set", _set(3, 2)) == "changed_meanwhile"
    assert await _error(cart_link, "cart_set", _set(0, 0, "s100")) == "changed_meanwhile"
    assert _nothing_changed(picnic)
    # What it is not about may have changed.
    picnic.cart_items["s200"] = 4
    assert (await _data(cart_link, "cart_set", _set(3, 1)))["changed"] is True


async def test_cart_set_reads_live_not_the_cache(cart_link, picnic, stub):
    """Somebody uses Picnic's own app, which the add-on can't know of."""
    picnic.cart_items = {"s100": 2}
    await _data(cart_link, "cart_get")
    async with TestingSessionLocal() as db:
        await plan_ops.cart_and_orders(db, picnic, enabled=True)
    picnic.cart_items = {"s100": 3}
    assert cart_counts((await _data(cart_link, "cart_get"))["cart"]) == {"s100": 2}
    assert await _error(cart_link, "cart_set", _set(4, 2)) == "changed_meanwhile"
    assert _nothing_changed(picnic)

    # Now nobody goes on with the old number: not the reload, not the need, not the mirror.
    assert cart_counts((await _data(cart_link, "cart_get"))["cart"]) == {"s100": 3}
    assert not plan_ops.live_cart_fresh()
    await cart_link.push_snapshot()
    assert cart_counts(stub.snapshots[-1]["cart"]) == {"s100": 3}

    assert (await _data(cart_link, "cart_set", _set(4, 3)))["changed"] is True
    assert picnic.added_products == [("s100", 1)]


async def test_nothing_to_do_but_not_what_was_seen(cart_link, picnic):
    """Somebody has done just that in Picnic's own app; the reload must not take it back."""
    async def reload() -> dict[str, int]:
        return cart_counts((await _data(cart_link, "cart_get"))["cart"])

    async with TestingSessionLocal() as db:
        await plan_ops.cart_and_orders(db, picnic, enabled=True)
    picnic.cart_items = {"s100": 2}
    assert await reload() == {"s100": 2}
    picnic.cart_items = {"s100": 3, "s200": 1}
    assert (await _data(cart_link, "cart_set", _set(3, 2)))["changed"] is False
    assert await reload() == {"s100": 3, "s200": 1}
    assert not plan_ops.live_cart_fresh()

    picnic.cart_items = {"s100": 3}                         # another product this time
    assert (await _data(cart_link, "cart_set", _set(3, 3)))["changed"] is False
    assert await reload() == {"s100": 3}

    picnic.cart_items = {}
    assert (await _data(cart_link, "cart_clear", _seen(s100=3)))["cart"]["items"] == []
    assert await reload() == {}


@pytest.mark.parametrize("action, args", [
    ("cart_set", _set(51, 0)), ("cart_set", _set(-1, 0)), ("cart_set", _set(1, -1)), ("cart_set", _set(1, 1000)),
    ("cart_set", _set(1, 0) | {"count": True}), ("cart_set", {"picnic_id": "s100", "count": 1}),
    ("cart_set", _set(1, 0, "")), ("cart_set", _set(1, 0) | {"more": 1}),
    ("cart_clear", {}), ("cart_clear", {"seen": []}), ("cart_clear", _seen(s1=1000)),
    ("cart_clear", _seen(**{f"s{n}": 1 for n in range(101)})), ("cart_get", {"fresh": True}),
])
async def test_bad_args(cart_link, picnic, action, args):
    reads = _count_calls(picnic, "get_cart")
    assert await _error(cart_link, action, args) == "bad_args"
    assert reads == []


async def test_more_than_can_be_set_may_have_been_seen(cart_link, picnic):
    picnic.cart_items = {"s100": 120}
    await _data(cart_link, "cart_set", _set(50, 120))
    assert picnic.removed_products == [("s100", 70)]


async def test_cart_commands_without_picnic(stub, picnic):
    link = Ass3Link(
        _settings(picnic=False), session_factory=TestingSessionLocal, picnic_factory=lambda: picnic,
        transport=httpx.MockTransport(stub.handler),
    )
    for action, args in [("cart_get", {}), ("picnic_search", {"q": "milch"})] + [
        (action, args) for action, (args, *_) in CHANGES.items()
    ]:
        assert await _error(link, action, args) == "picnic_not_configured"
    await link.aclose()


# ── cart_clear ──


async def test_cart_clear_needs_what_was_seen(cart_link, picnic):
    clears = _count_calls(picnic, "clear_cart")
    picnic.cart_items = {"s100": 2, "s200": 1}
    for seen in (_seen(s100=2), _seen(s100=2, s200=2), _seen(s100=2, s200=1, s300=1)):
        assert await _error(cart_link, "cart_clear", seen) == "changed_meanwhile"
    assert picnic.cart_items == {"s100": 2, "s200": 1}

    with claim_cart("fill"):                                # a cart job, or the planner
        assert await _error(cart_link, "cart_clear", _seen(s100=2, s200=1)) == "busy"
    assert clears == []

    data = await _data(cart_link, "cart_clear", _seen(s200=1, s100=2))
    assert (data["cart"]["items"], picnic.cart_items) == ([], {})
    data = await _data(cart_link, "cart_clear", _seen(s200=1, s100=2))      # sent once more
    assert data["cart"]["items"] == []
    assert len(clears) == 1


async def test_cart_clear_has_the_cart_to_itself(cart_link, picnic, page):
    """No list and no order starts while it is emptied."""
    picnic.cart_items = {"s100": 2}
    await _data(cart_link, "needs_get", {"start": "2026-12-21", "end": "2026-12-27"})
    held = Held(picnic, "clear_cart")
    clearing = asyncio.create_task(_data(cart_link, "cart_clear", _seen(s100=2)))
    await held.asked.wait()
    assert (await page.post("/api/picnic/cart/checkout")).status_code == 409
    filled = await page.post("/api/planner/needs/to-cart", json={"items": [{"picnic_id": "s1", "count": 1}]})
    assert filled.status_code == 409
    held.go_on.set()
    await clearing
    claim_cart("fill").release()
    assert (picnic.added_products, picnic.checkout_start_calls) == ([], [])


# ── Who excludes whom ──


@changes
@pytest.mark.parametrize("use", ["fill", "checkout"])
async def test_a_cart_that_is_filled_or_ordered_is_left_alone(cart_link, picnic, action, use):
    picnic.cart_items = {"s100": 2}
    reads = _count_calls(picnic, "get_cart")
    with claim_cart(use):
        assert await _error(cart_link, action, CHANGES[action][0]) == "busy"
    assert picnic.cart_items == {"s100": 2}
    assert (reads, len(cart_link._picnic_commands)) == ([], 0)          # and it cost no place


@pytest.mark.parametrize("action", ["cart_set", "cart_add", "cart_remove"])
async def test_a_checkout_that_starts_during_the_wait(cart_link, picnic, page, action):
    """It was free when the command came, and is being ordered when it has its turn."""
    picnic.cart_items = {"s100": 2}
    picnic.checkout_start_results = [{"order_id": "o1", "total_price": 5000}]
    held = Held(picnic, "checkout_start")
    async with _slot_taken():
        changing = asyncio.create_task(cart_link.execute(_cmd(action, CHANGES[action][0])))
        await asyncio.sleep(0.02)
        ordering = asyncio.create_task(page.post("/api/picnic/cart/checkout"))
        await asyncio.sleep(0.02)
    assert (await changing)["error"] == "busy"
    held.go_on.set()
    assert (await ordering).json()["status"] == "FINISHED"
    assert _nothing_changed(picnic)


async def test_cart_set_waits_for_a_top_up(cart_link, picnic):
    """That is one product, and over in a moment; it is no reason to send the person away."""
    await _seed_milk(0)
    held = Held(picnic, "add_product")
    cart_link._restock.note("b1")
    await held.asked.wait()
    setting = asyncio.create_task(cart_link.execute(_cmd("cart_set", _set(2, 0, "s200"))))
    await asyncio.sleep(0.02)
    assert not setting.done()
    held.go_on.set()
    assert (await setting)["ok"]
    assert picnic.cart_items == {"s100": 5, "s200": 2}
    await cart_link.restock_idle()


async def test_what_a_top_up_added_was_not_seen(cart_link, picnic):
    """The same product: the app's number is from before the top-up."""
    await _seed_milk(0)
    held = Held(picnic, "add_product")
    cart_link._restock.note("b1")
    await held.asked.wait()
    setting = asyncio.create_task(cart_link.execute(_cmd("cart_set", _set(5, 0))))
    clearing_seen = _seen(s100=1)
    await asyncio.sleep(0.02)
    held.go_on.set()
    assert (await setting)["data"]["changed"] is False      # it is five already
    assert picnic.added_products == [("s100", 5)]
    assert await _error(cart_link, "cart_clear", clearing_seen) == "changed_meanwhile"
    await cart_link.restock_idle()


async def test_no_list_goes_in_while_a_change_is_on_its_way(cart_link, picnic, page):
    """It was counted without that change, so it would buy the same again."""
    await _data(cart_link, "needs_get", {"start": "2026-12-21", "end": "2026-12-27"})
    held = Held(picnic, "add_product")
    adding = asyncio.create_task(page.post("/api/picnic/cart/add", json={"picnic_id": "s1", "count": 2}))
    await held.asked.wait()
    lines = {"items": [{"picnic_id": "s1", "count": 2}]}
    assert await _error(cart_link, "needs_to_cart", lines) == "changed_meanwhile"
    held.go_on.set()
    await adding
    assert picnic.added_products == [("s1", 2)]


# ── The time limit ──


def test_the_limit_is_shorter_than_ass3s():
    assert ass3_link.PICNIC_LIMIT_S == 16


@changes
async def test_a_slow_cart_change_says_the_outcome_is_open(cart_link, picnic, monkeypatch, action, caplog):
    monkeypatch.setattr(ass3_link, "PICNIC_LIMIT_S", 0.05)
    args, method, after = CHANGES[action]
    picnic.cart_items = {"s100": 2}
    held = Held(picnic, method)
    assert await _error(cart_link, action, args) == "outcome_unknown"
    assert picnic.cart_items == {"s100": 2}
    if action in ("cart_set", "cart_clear"):
        assert restock.restock_lock.locked()                # no top-up reckons with half of it
    with caplog.at_level(logging.INFO, logger="ass3_link"):
        held.go_on.set()
        await cart_link.picnic_idle()
        await asyncio.sleep(0)
    assert "answered after all" in caplog.text
    assert picnic.cart_items == after
    assert not restock.restock_lock.locked()
    claim_cart("fill").release()
    monkeypatch.setattr(ass3_link, "PICNIC_LIMIT_S", 5)
    assert cart_counts((await _data(cart_link, "cart_get"))["cart"]) == after
    if action != "cart_add" and action != "cart_remove":    # sent once more, as the apps do
        assert (await _data(cart_link, action, args))["cart"]["items"] == cart_link._kept["cart"][2].cart["items"]
        assert picnic.cart_items == after


async def test_a_late_cart_change_is_not_sent_any_more(cart_link, picnic, monkeypatch):
    """The restock had the cart for longer than ass3 waits."""
    monkeypatch.setattr(ass3_link, "PICNIC_LIMIT_S", 0.05)
    picnic.cart_items = {"s100": 2}
    reads = _count_calls(picnic, "get_cart")
    async with restock.restock_lock:
        assert await _error(cart_link, "cart_set", _set(5, 2)) == "picnic_timeout"
        assert await _error(cart_link, "cart_clear", _seen(s100=2)) == "picnic_timeout"
    await cart_link.picnic_idle()
    assert (picnic.cart_items, reads) == ({"s100": 2}, [])
    assert not cart_link._picnic_commands                   # and nothing was asked, so nothing counts
    assert not restock.restock_lock.locked()
    claim_cart("fill").release()


@pytest.mark.parametrize("action, args", [
    ("cart_get", {}), ("picnic_search", {"q": "milch"}),
    ("rule_put", {"barcode": BARCODE, "min_quantity": 1, "target_quantity": 2}),
    *((action, args) for action, (args, *_) in CHANGES.items()),
])
async def test_the_wait_for_the_turn_counts(cart_link, picnic, monkeypatch, action, args):
    monkeypatch.setattr(ass3_link, "PICNIC_LIMIT_S", 0.05)
    picnic.cart_items = {"s100": 2}
    asked = [_count_calls(picnic, name) for name in (
        "get_cart", "search", "get_article_by_gtin", "add_product", "remove_product", "clear_cart")]
    async with _slot_taken():
        assert await _error(cart_link, action, args) == "picnic_timeout"
    await cart_link.picnic_idle()                           # now it has its turn, too late
    assert asked == [[]] * 6
    assert not cart_link._picnic_commands


@pytest.mark.parametrize("action", ["cart_set", "cart_clear"])
@pytest.mark.parametrize("limit, expires_in, says", [(0.05, 60, "picnic_timeout"), (5, 0.05, "expired")])
async def test_nothing_is_changed_after_a_slow_look(cart_link, picnic, monkeypatch, action, limit, expires_in, says):
    """The cart was asked for in time; when it comes, nobody waits for the change any more."""
    monkeypatch.setattr(ass3_link, "PICNIC_LIMIT_S", limit)
    picnic.cart_items = {"s100": 2}
    look, changed = picnic.get_cart, _count_calls(picnic, CHANGES[action][1])

    async def slow():
        await asyncio.sleep(0.1)
        return await look()

    picnic.get_cart = slow
    assert await _error(cart_link, action, CHANGES[action][0], expires_in=expires_in) == says
    await cart_link.picnic_idle()
    assert (picnic.cart_items, changed) == ({"s100": 2}, [])


async def test_a_slow_read_is_a_timeout_and_the_loop_goes_on(cart_link, picnic, stub, monkeypatch):
    monkeypatch.setattr(ass3_link, "PICNIC_LIMIT_S", 0.05)
    await _seed_milk(3)
    held = Held(picnic, "get_cart")
    stub.commands = [_cmd("cart_get", cmd_id="c1"), _cmd("item_get", {"barcode": "b1"}, cmd_id="c2")]
    async with asyncio.timeout(2):
        await cart_link.poll_once()
    assert [(r["id"], r.get("error")) for r in stub.results] == [("c1", "picnic_timeout"), ("c2", None)]
    assert not held.go_on.is_set()
    held.go_on.set()
    await cart_link.picnic_idle()
    # The late answer is as good as another; the next one who asks gets it.
    reads = _count_calls(picnic, "get_cart")
    await _data(cart_link, "cart_get")
    assert reads == []


async def test_a_slow_lookup_makes_no_rule(cart_link, picnic, monkeypatch):
    monkeypatch.setattr(ass3_link, "PICNIC_LIMIT_S", 0.05)
    held = Held(picnic, "get_article_by_gtin")
    rule = {"barcode": BARCODE, "min_quantity": 1, "target_quantity": 2}
    assert await _error(cart_link, "rule_put", rule) == "picnic_timeout"
    held.go_on.set()
    await cart_link.picnic_idle()
    async with TestingSessionLocal() as db:
        assert (await db.scalars(select(TrackedProduct))).all() == []
        # What Picnic said is kept, so the next try needs no Picnic.
        assert (await db.scalar(select(PicnicEanLink.picnic_id))) == "s100"
        assert (await db.scalar(select(PicnicProduct.name))) == "Ja! Vollmilch 1 L"
    assert (await _data(cart_link, "rule_put", rule))["rule"]["picnic_id"] == "s100"
    assert picnic.gtin_calls == [BARCODE]


async def test_what_goes_wrong_late_is_only_logged(cart_link, picnic, monkeypatch, caplog):
    monkeypatch.setattr(ass3_link, "PICNIC_LIMIT_S", 0.05)

    async def fails(*args, **kwargs):
        await asyncio.sleep(0.1)
        raise requests.ReadTimeout("Read timed out.")

    picnic.add_product = fails
    assert await _error(cart_link, "cart_set", _set(1, 0)) == "outcome_unknown"
    with caplog.at_level(logging.INFO, logger="ass3_link"):
        await cart_link.picnic_idle()
        await asyncio.sleep(0)
    assert "ended late with picnic_error" in caplog.text
    assert not restock.restock_lock.locked()


async def test_the_end_of_the_link_ends_what_goes_on_behind(cart_link, picnic, monkeypatch):
    monkeypatch.setattr(ass3_link, "PICNIC_LIMIT_S", 0.05)
    Held(picnic, "add_product")
    assert await _error(cart_link, "cart_set", _set(1, 0)) == "outcome_unknown"
    async with asyncio.timeout(1):
        await cart_link.aclose()
    assert not cart_link._at_picnic
    assert not restock.restock_lock.locked()


# ── What Picnic says ──


@changes
async def test_a_change_with_a_failed_read_back(cart_link, picnic, action):
    args, method, after = CHANGES[action]
    picnic.cart_items = {"s100": 2}
    change, look = getattr(picnic, method), picnic.get_cart

    async def and_then_nothing(*args, **kwargs):
        picnic.get_cart = down
        return await change(*args, **kwargs)

    async def down():
        raise RuntimeError("no answer")

    setattr(picnic, method, and_then_nothing)
    assert await _error(cart_link, action, args) == "cart_changed_but_unreadable"
    assert picnic.cart_items == after
    assert cart_link._cart_outdated
    picnic.get_cart = look
    assert cart_counts((await _data(cart_link, "cart_get"))["cart"]) == after


async def test_cart_changed_but_unreadable(cart_link, picnic):
    """And the same command once more finds it done."""
    look, reads = picnic.get_cart, []

    async def every_second_fails():
        reads.append(1)
        if len(reads) == 2:
            raise RuntimeError("no answer")
        return await look()

    picnic.get_cart = every_second_fails
    assert await _error(cart_link, "cart_set", _set(2, 0)) == "cart_changed_but_unreadable"
    assert (await _data(cart_link, "cart_set", _set(2, 0)))["changed"] is False
    assert picnic.added_products == [("s100", 2)]


@changes
@pytest.mark.parametrize("status, body, says", [
    (500, '{"error": {"code": "INTERNAL", "message": "Etwas ging schief"}}', "picnic_error"),
    (503, "<html>Service Unavailable</html>", "picnic_error"),
    (200, "<html>?</html>", "picnic_error"),
    (400, '{"error": {"code": "GONE", "message": "Gibt es nicht"}}', "picnic_rejected: Gibt es nicht"),
], ids=["5xx in JSON", "5xx page", "no JSON", "refused"])
async def test_a_change_that_picnic_answers_badly(cart_link, picnic_wire, action, status, body, says):
    """Through the real client. Only a refusal says for certain that nothing was done."""
    args = CHANGES[action][0]
    cart_link._picnic_factory = lambda: PacedPicnic(PicnicClient(), "link")
    picnic_wire.answers = {"/cart": _raw(("s100", 2, 99))}
    path = {"cart_clear": "/cart/clear", "cart_remove": "/cart/remove_product"}.get(action, "/cart/add_product")
    picnic_wire.pages = {path: (status, body)}
    assert await _error(cart_link, action, args) == says
    assert picnic_wire.paths.count(path) == 1               # never sent again
    assert cart_link._cart_outdated


@pytest.mark.parametrize("error, says", [
    (PicnicReauthRequired("2FA"), "picnic_login_required"), (requests.ReadTimeout("Read timed out."), "picnic_error"),
])
async def test_a_cart_that_cant_be_read_is_not_changed(cart_link, picnic, error, says):
    async def fails():
        raise error

    picnic.get_cart = fails
    for action in ("cart_get", "cart_set", "cart_clear"):
        assert await _error(cart_link, action, CHANGES.get(action, ({},))[0]) == says
    assert _nothing_changed(picnic)


async def test_the_cart_commands_share_the_window(cart_link, picnic, monkeypatch):
    monkeypatch.setattr(ass3_link, "PICNIC_COMMANDS_PER_WINDOW", 2)
    await _data(cart_link, "cart_set", _set(2, 0))          # one each, however often it asks
    await _data(cart_link, "cart_clear", _seen(s100=2))
    for action in ("cart_get", "cart_set"):
        assert await _error(cart_link, action, _set(1, 0) if action == "cart_set" else {}) == "rate_limited"
    assert picnic.added_products == [("s100", 2)]


# ── The cart in the mirror ──


@pytest.mark.parametrize("action", ["cart_set", "cart_clear"])
async def test_a_changed_cart_is_pushed_at_once(cart_link, picnic, stub, action):
    args, _, after = CHANGES[action]
    picnic.cart_items = {"s100": 2}
    stub.commands = [_cmd(action, args)]
    await cart_link.poll_once()
    [snapshot] = stub.snapshots
    assert cart_counts(snapshot["cart"]) == after
    assert "orders" in snapshot


async def test_the_mirrors_cart_is_outdated_by_whoever_changes_it(cart_link, picnic, stub, page):
    now = 1000.0
    cart_link._clock = lambda: now
    picnic.deliveries_summary = []

    async def is_up_to_date() -> bool:
        """What the snapshot loop thinks a minute after its last read; if not, it reads."""
        nonlocal now
        now = cart_link._last_picnic_fetch + ass3_link.PICNIC_FETCH_MIN_GAP_S - 1
        assert not cart_link._picnic_push_due()             # Picnic is asked once a minute at most
        now += 1
        if not cart_link._picnic_push_due():
            return True
        await cart_link.push_snapshot(picnic=True)
        assert cart_counts(stub.snapshots[-1]["cart"]) == picnic.cart_items
        return False

    await cart_link.push_snapshot(picnic=True)
    assert await is_up_to_date()

    await page.post("/api/picnic/cart/add", json={"picnic_id": "s1", "count": 1})
    assert not await is_up_to_date()
    assert await is_up_to_date()

    await page.get("/api/planner/needs", params={"start": "2026-12-21", "end": "2026-12-27"})
    filled = await page.post("/api/planner/needs/to-cart", json={"items": [{"picnic_id": "s2", "count": 1}]})
    assert filled.status_code == 200
    assert not await is_up_to_date()

    await _seed_milk(0)
    async with TestingSessionLocal() as db:
        await restock.reconcile_all(db, picnic, lookup_delay_s=0)
    assert picnic.cart_items["s100"] == 5
    assert not await is_up_to_date()

    # The command's own read-back goes with the next push, so nothing is missing.
    await _data(cart_link, "cart_set", _set(4, 5))
    assert await is_up_to_date()
    await cart_link.push_snapshot()
    assert cart_counts(stub.snapshots[-1]["cart"]) == picnic.cart_items

    async def answer_lost(*args, **kwargs):
        picnic.cart_items.clear()
        raise requests.ReadTimeout("Read timed out.")

    picnic.clear_cart = answer_lost
    seen = _seen(**picnic.cart_items)
    assert await _error(cart_link, "cart_clear", seen) == "picnic_error"
    assert not await is_up_to_date()
    assert await is_up_to_date()


async def test_after_an_order_the_orders_are_read_as_well(cart_link, picnic, stub, page):
    """A command right after it brings the new cart, but the order is still missing."""
    picnic.checkout_start_results = [{"order_id": "o1", "total_price": 5000}]
    await cart_link.push_snapshot(picnic=True)
    assert (await page.post("/api/picnic/cart/checkout")).json()["status"] == "FINISHED"
    stub.commands = [_cmd("cart_set", _set(1, 0))]
    await cart_link.poll_once()
    assert cart_counts(stub.snapshots[-1]["cart"]) == {"s100": 1}
    assert "orders" not in stub.snapshots[-1]               # Picnic was asked less than a minute ago
    cart_link._last_picnic_fetch -= ass3_link.PICNIC_FETCH_MIN_GAP_S
    assert cart_link._picnic_push_due()


# ── The delivery windows ──


def _slot(slot_id: str, day: int, **more) -> dict:
    return {
        "slot_id": slot_id, "window_start": f"2026-12-{day}T18:00:00.000+01:00",
        "window_end": f"2026-12-{day}T19:00:00.000+01:00", "cut_off_time": f"2026-12-{day - 1}T22:00:00.000+01:00",
        "is_available": True, "minimum_order_value": 4500,
    } | more


@pytest.fixture
def slots(picnic) -> FakePicnicClient:
    picnic.delivery_slots_raw = {"delivery_slots": [
        _slot("slot-2", 24), _slot("slot-1", 23), _slot("slot-3", 28, is_available=False),
    ]}
    return picnic


def _slot_set(slot_id: str, seen: str | None = None) -> dict:
    return {"slot_id": slot_id, "seen": seen}


async def test_slots_get_lists_windows_and_the_chosen_one(cart_link, slots):
    slots.cart = {"items": [], "total_price": 1234}
    slots.selected_slot_id = "slot-2"
    reads = _count_calls(slots, "get_delivery_slots")
    data = await _data(cart_link, "slots_get")
    assert data["slots"][1] == {
        "id": "slot-2", "start": "2026-12-24T18:00:00+01:00", "end": "2026-12-24T19:00:00+01:00",
        "cut_off": "2026-12-23T22:00:00+01:00", "available": True, "selected": True, "minimum_order_cents": 4500,
    }
    assert [(s["id"], s["available"], s["selected"]) for s in data["slots"]] == [
        ("slot-1", True, False), ("slot-2", True, True), ("slot-3", False, False),
    ]
    assert (data["selected_id"], data["cart_total_cents"]) == ("slot-2", 1234)
    assert await _data(cart_link, "slots_get") == data
    assert (len(reads), len(cart_link._picnic_commands)) == (1, 1)
    plan_ops.forget_live_cart()
    await _data(cart_link, "slots_get")
    assert len(reads) == 2


async def test_slot_set_chooses_and_never_orders(cart_link, slots, stub):
    slots.cart_items = {"s100": 2}
    stub.commands = [_cmd("slot_set", _slot_set("slot-2"))]
    await cart_link.poll_once()
    data = stub.results[0]["data"]
    assert (data["selected_id"], [s["id"] for s in data["slots"] if s["selected"]]) == ("slot-2", ["slot-2"])
    assert slots.set_slot_calls == ["slot-2"]
    assert (slots.checkout_start_calls, slots.initiate_payment_calls) == ([], [])
    assert len(cart_link._picnic_commands) == 2
    assert stub.snapshots[-1]["cart"]["slot"] == {
        "id": "slot-2", "start": "2026-12-24T18:00:00.000+01:00", "end": "2026-12-24T19:00:00.000+01:00",
    }


async def test_slot_set_when_the_other_person_chose(cart_link, slots):
    await _data(cart_link, "slots_get")
    slots.selected_slot_id = "slot-1"
    assert await _error(cart_link, "slot_set", _slot_set("slot-2")) == "changed_meanwhile"
    assert slots.set_slot_calls == []
    assert (await _data(cart_link, "slots_get"))["selected_id"] == "slot-1"     # not what was kept
    await _data(cart_link, "slot_set", _slot_set("slot-2", "slot-1"))
    assert slots.set_slot_calls == ["slot-2"]


async def test_slot_set_already_chosen_is_fine(cart_link, slots):
    slots.selected_slot_id = "slot-2"
    assert (await _data(cart_link, "slot_set", _slot_set("slot-2")))["selected_id"] == "slot-2"
    assert slots.set_slot_calls == []


async def test_slot_set_gone_or_unknown(cart_link, slots):
    for slot_id in ("slot-3", "slot-9"):
        assert await _error(cart_link, "slot_set", _slot_set(slot_id)) == "slot_gone"
    with claim_cart("checkout"):
        assert await _error(cart_link, "slot_set", _slot_set("slot-1")) == "busy"
    assert slots.set_slot_calls == []


async def test_slot_set_reads_back_what_picnic_took(cart_link, slots):
    slots.take_slots = False
    assert await _error(cart_link, "slot_set", _slot_set("slot-1")) == "slot_not_taken"
    assert slots.set_slot_calls == ["slot-1"]


@pytest.mark.parametrize("lost, says", [("answer", "picnic_error"), ("look", "outcome_unknown")])
async def test_slot_set_when_nobody_knows(cart_link, slots, lost, says):
    choose, look = slots.set_delivery_slot, slots.get_delivery_slots

    async def fails(*args):
        raise requests.ReadTimeout("Read timed out.")

    async def chosen(slot_id):
        await choose(slot_id)
        if lost == "answer":
            await fails()
        slots.get_delivery_slots = fails

    slots.set_delivery_slot = chosen
    assert await _error(cart_link, "slot_set", _slot_set("slot-1")) == says
    slots.get_delivery_slots = look
    assert (await _data(cart_link, "slots_get"))["selected_id"] == "slot-1"


# ── The orders ──


def _delivery(delivery_id: str, day: int, status: str = "COMPLETED", **more) -> dict:
    return {"delivery_id": delivery_id, "status": status, "slot": {
        "window_start": f"2026-12-{day:02}T18:00:00+01:00", "window_end": f"2026-12-{day:02}T20:00:00+01:00"}} | more


@pytest.fixture
def orders(picnic) -> FakePicnicClient:
    came = {"delivery_time": {"start": "2026-12-20T18:31:00+01:00", "end": "2026-12-20T18:35:00+01:00"}}
    picnic.deliveries_summary = [
        _delivery("d1", 1), _delivery("d2", 8), _delivery("d3", 15), _delivery("d4", 20, **came),
        _delivery("gone", 21, "CANCELLED"),
        _delivery("next", 22, "CURRENT", eta2={"start": "2026-12-22T18:40:00+01:00", "end": "2026-12-22T19:00:00+01:00"}),
    ]
    detail = {"orders": [{"total_price": 398, "items": [
        {"items": [{"id": "s1", "name": "Milch", "price": 432199, "image_ids": ["abc"],
                    "decorators": [{"type": "QUANTITY", "quantity": 2}]}], "price": 398, "display_price": 398},
    ]}]}
    picnic.delivery_details = {d: detail for d in ("d1", "d2", "d3", "d4", "next")}
    return picnic


async def test_orders_get_shape_and_arrival(cart_link, orders):
    async with TestingSessionLocal() as db:
        db.add(PicnicDeliveryImport(delivery_id="d3", item_count=2))
        await db.commit()
    found = (await _data(cart_link, "orders_get"))["orders"]
    assert [(o["id"], o["status"], o["imported"]) for o in found] == [
        ("next", "running", False), ("d4", "delivered", False), ("d3", "delivered", True), ("d2", "delivered", False),
    ]
    image = "https://storefront-prod.de.picnicinternational.com/static/images/abc/small.png"
    assert found[0] == {
        "id": "next", "status": "running",
        "slot_start": "2026-12-22T18:00:00+01:00", "slot_end": "2026-12-22T20:00:00+01:00",
        "eta_start": "2026-12-22T18:40:00+01:00", "eta_end": "2026-12-22T19:00:00+01:00",
        "delivered_at": None, "items_count": 2, "total_cents": 398, "imported": False,
        "items": [{"picnic_id": "s1", "name": "Milch", "count": 2, "image_url": image, "price_cents": 199}],
    }
    assert found[1]["delivered_at"] == "2026-12-20T18:31:00+01:00"


async def test_orders_are_cached_but_imported_is_fresh(cart_link, orders):
    asked = _count_calls(orders, "get_deliveries")
    assert (await _data(cart_link, "orders_get"))["orders"][1]["imported"] is False
    async with TestingSessionLocal() as db:
        db.add(PicnicDeliveryImport(delivery_id="d4", item_count=2))
        await db.commit()
    assert (await _data(cart_link, "orders_get"))["orders"][1]["imported"] is True
    assert (len(asked), len(cart_link._picnic_commands)) == (1, 1)


async def test_an_order_without_details_is_no_empty_one(cart_link, orders, page):
    del orders.delivery_details["next"]
    [first, *_] = (await _data(cart_link, "orders_get"))["orders"]
    assert (first["id"], first["items_count"], first["items"], first["total_cents"]) == ("next", None, [], None)
    assert first["slot_start"] == "2026-12-22T18:00:00+01:00"
    shown = (await page.get("/api/picnic/orders/recent")).json()["orders"]       # the page as before
    assert [o["delivery_id"] for o in shown] == ["d4", "d3"]
    assert "details_read" not in shown[0]


# ── A delivery that has come ──

MILK, PASTA = "4014400900057", "8000270013122"
CAME_AT = datetime(2026, 4, 4, 10, tzinfo=UTC)


async def _add(*rows) -> None:
    async with TestingSessionLocal() as db:
        db.add_all(rows)
        await db.commit()


async def _all(model) -> list:
    async with TestingSessionLocal() as db:
        return list(await db.scalars(select(model)))


def _item(barcode: str, name: str, quantity: int = 1) -> InventoryItem:
    return InventoryItem(barcode=barcode, name=name, quantity=quantity, category="x")


def _scan(barcode: str, before: int, after: int, at: datetime = CAME_AT + timedelta(hours=1), action="scan-in"):
    return InventoryLog(barcode=barcode, action=action, name="x", quantity_before=before, quantity_after=after,
                        timestamp=at.replace(tzinfo=None))


async def _lines(link: Ass3Link) -> dict[str, dict]:
    return {line["picnic_id"]: line for line in (await _data(link, "import_get", {"delivery_id": "del-1"}))["lines"]}


def _commit(*lines: dict) -> dict:
    return {"delivery_id": "del-1", "lines": list(lines)}


def _to(picnic_id: str, action: str, count: int = 1, **more) -> dict:
    return {"picnic_id": picnic_id, "action": action, "barcode": None, "count": count, "location_id": None} | more


async def test_import_get_reads_one_delivery(cart_link, picnic):
    await _add(StorageLocation(name="Keller"))
    lists, details = _count_calls(picnic, "get_deliveries"), _count_calls(picnic, "get_delivery")
    data = await _data(cart_link, "import_get", {"delivery_id": "del-1"})
    assert await _data(cart_link, "import_get", {"delivery_id": "del-1"}) == data
    assert (lists, details, len(cart_link._picnic_commands)) == ([], [("del-1",)], 1)
    assert (data["delivery_id"], data["delivered_at"]) == ("del-1", "2026-04-04T10:00:00+00:00")
    assert data["locations"] == [{"id": 1, "name": "Keller"}]
    assert data["lines"][0] == {
        "picnic_id": "s100", "name": "Ja! Vollmilch 1 L", "unit_quantity": "1 L", "count": 2,
        "image_url": "https://storefront-prod.de.picnicinternational.com/static/images/img-100/small.png",
        "scanned_in": 0, "suggestions": [], "proposal": {"action": "skip", "barcode": None, "count": 2},
    }
    assert await _error(cart_link, "import_get", {"delivery_id": "../cart"}) == "bad_args"


async def test_import_get_proposes_like_the_page(cart_link):
    await _add(
        _item("999", "Etwas ganz anderes", 3), PicnicProduct(picnic_id="s100", ean="999", name="Ja! Vollmilch 1 L"),
        *(_item(f"n{n}", f"Spaghetti {n}er Packung grob", n) for n in range(5)),
    )
    lines = await _lines(cart_link)
    assert lines["s100"]["suggestions"] == [
        {"barcode": "999", "name": "Etwas ganz anderes", "quantity": 3, "score": 100.0}]
    assert lines["s100"]["proposal"] == {"action": "match", "barcode": "999", "count": 2}
    assert len(lines["s200"]["suggestions"]) <= 3
    assert lines["s200"]["proposal"] == {"action": "skip", "barcode": None, "count": 1}


@pytest.mark.parametrize("link", [
    PicnicEanLink(ean=MILK, picnic_id="s100"), None,      # scanned for the first time: only the name tells
])
@pytest.mark.parametrize("scans, scanned_in, proposal", [
    ([_scan(MILK, 1, 2)], 1, ("match", MILK, 1)),
    ([_scan(MILK, 1, 2), _scan(MILK, 2, 3, action="add")], 2, ("skip", None, 1)),
    ([_scan(MILK, 1, 3, CAME_AT - timedelta(hours=1))], 0, ("match", MILK, 2)),
    ([_scan(MILK, 3, 2, action="scan-out"), _scan("999", 0, 2)], 0, ("match", MILK, 2)),
])
async def test_what_was_scanned_since_is_taken_off(cart_link, link, scans, scanned_in, proposal):
    rows = [_item(MILK, "Ja! Vollmilch 1 L"), *(InventoryLog(**{
        c.name: getattr(s, c.name) for c in InventoryLog.__table__.columns if c.name != "id"}) for s in scans)]
    if link is not None:
        rows.append(PicnicEanLink(ean=link.ean, picnic_id=link.picnic_id))
    await _add(*rows)
    line = (await _lines(cart_link))["s100"]
    assert line["scanned_in"] == scanned_in
    assert tuple(line["proposal"].values()) == proposal


async def test_only_what_was_delivered(cart_link, picnic):
    picnic.delivery_details["del-1"] = picnic.delivery_details["del-1"] | {"status": "CURRENT"}
    assert await _error(cart_link, "import_get", {"delivery_id": "del-1"}) == "delivery_not_delivered"
    assert await _error(cart_link, "import_commit", _commit(_to("s100", "new"))) == "delivery_not_delivered"
    assert await _all(InventoryItem) == []


@pytest.mark.parametrize("listed, times, came", [
    ("COMPLETED", {}, True),
    ("CURRENT", {"delivery_time": {"start": "2026-04-04T10:00:00+00:00"}}, False),     # the list says so
    (None, {"delivery_time": {"start": "2026-04-04T10:00:00+00:00"}}, True),
    (None, {"slot": {"window_end": "2026-04-04T10:30:00+00:00"}}, True),
    (None, {"slot": {"window_start": "2026-04-04T10:00:00+00:00", "window_end": "2099-04-04T10:30:00+00:00"}}, False),
    (None, {}, False),
])
async def test_a_detail_without_status(cart_link, picnic, listed, times, came):
    picnic.delivery_details["del-1"] = {"orders": picnic.delivery_details["del-1"]["orders"]} | times
    if listed is not None:
        picnic.deliveries_summary = [{"delivery_id": "del-1", "status": listed}]
        await _data(cart_link, "orders_get")
    lists = _count_calls(picnic, "get_deliveries")
    if came:
        assert len((await _data(cart_link, "import_get", {"delivery_id": "del-1"}))["lines"]) == 2
    else:
        assert await _error(cart_link, "import_get", {"delivery_id": "del-1"}) == "delivery_not_delivered"
    assert lists == []


async def test_import_commit_books_in_one_go(cart_link, picnic, stub, monkeypatch):
    woken = []
    monkeypatch.setattr(ass3_link.runner, "request_run", woken.append)
    detail = picnic.delivery_details["del-1"]
    third = {"items": [{"id": "s300", "name": "Brot"}], "price": 199}
    picnic.delivery_details["del-1"] = detail | {"orders": [*detail["orders"], {"items": [third]}]}
    await _add(_item(MILK, "Milch", 3), StorageLocation(name="Keller"))
    generation = plan_ops.cart_generation()
    stub.commands = [_cmd("import_commit", _commit(
        _to("s100", "match", 1, barcode=MILK), _to("s200", "new", 2, location_id=1), _to("s300", "skip")))]
    await cart_link.poll_once()
    assert stub.results[0]["data"] == {"delivery_id": "del-1", "booked": 3, "created": 1, "skipped": 1}
    milk, pasta = sorted(await _all(InventoryItem), key=lambda i: i.barcode)
    assert (milk.quantity, milk.storage_location_id) == (4, None)
    assert (pasta.barcode, pasta.name, pasta.quantity, pasta.category, pasta.storage_location_id) == (
        "picnic:s200", "Barilla Spaghetti Nr. 5 500 g", 2, "Unbekannt", 1)
    assert [(e.barcode, e.action, e.details, e.quantity_before, e.quantity_after) for e in await _all(InventoryLog)] == [
        (MILK, "import", "Picnic-Lieferung", 3, 4), ("picnic:s200", "import", "Picnic-Lieferung", 0, 2)]
    assert [(link.ean, link.picnic_id) for link in await _all(PicnicEanLink)] == [(MILK, "s100")]
    assert {p.picnic_id: p.ean for p in await _all(PicnicProduct)} == {"s100": MILK, "s200": None}
    assert woken == ["import"]
    assert plan_ops.cart_generation() > generation
    assert {i["barcode"]: i["quantity"] for i in stub.snapshots[-1]["inventory"]} == {MILK: 4, "picnic:s200": 2}


async def test_a_delivery_is_booked_once(cart_link, page):
    commit = _commit(_to("s100", "new", 2), _to("s200", "skip"))
    await _data(cart_link, "import_commit", commit)
    assert await _error(cart_link, "import_commit", commit) == "already_imported"
    assert await _error(cart_link, "import_get", {"delivery_id": "del-1"}) == "already_imported"
    by_page = await page.post("/api/picnic/import/commit", json={
        "delivery_id": "del-1", "decisions": [{"picnic_id": "s100", "action": "create_new"}]})
    assert by_page.status_code == 409
    assert [i.quantity for i in await _all(InventoryItem)] == [2]


async def test_the_page_was_faster(cart_link, monkeypatch):
    """Between the look and the booking: the key of the table decides."""
    await _add(PicnicDeliveryImport(delivery_id="del-1", item_count=2))

    async def not_yet(*_args):
        return False

    monkeypatch.setattr(ass3_link, "already_imported", not_yet)
    commit = _commit(_to("s100", "new", 2), _to("s200", "skip"))
    assert await _error(cart_link, "import_commit", commit) == "already_imported"
    assert await _all(InventoryItem) == []


@pytest.mark.parametrize("lines", [
    [_to("s100", "new")],
    [_to("s100", "new"), _to("s100", "new"), _to("s200", "skip")],
    [_to("s100", "new"), _to("s200", "skip"), _to("s9", "skip")],
])
async def test_import_commit_wants_every_line_once(cart_link, lines):
    assert await _error(cart_link, "import_commit", _commit(*lines)) == "delivery_changed"
    assert (await _all(InventoryItem), await _all(PicnicDeliveryImport)) == ([], [])


@pytest.mark.parametrize("line, says", [
    (_to("s200", "match", barcode=PASTA), "changed_meanwhile"),
    (_to("s200", "new", location_id=7), "location_not_found"),
    (_to("s200", "match"), "bad_args"),
    (_to("s200", "new", barcode=PASTA), "bad_args"),
])
async def test_import_commit_target_gone(cart_link, line, says):
    assert await _error(cart_link, "import_commit", _commit(_to("s100", "new"), line)) == says
    assert (await _all(InventoryItem), await _all(PicnicDeliveryImport)) == ([], [])


def test_the_link_cannot_order():
    for module in (ass3_link, ass3_picnic):
        source = Path(module.__file__).read_text(encoding="utf-8")
        for name in ("place_order", "checkout_start", "initiate_payment", "get_checkout_status"):
            assert name not in source


# ── The search ──


async def test_search_is_cached(cart_link, picnic):
    asked = _count_calls(picnic, "search")
    first = await _data(cart_link, "picnic_search", {"q": "Milch"})
    assert [hit["picnic_id"] for hit in first["results"]] == ["s100", "s101"]
    assert await _data(cart_link, "picnic_search", {"q": " milch "}) == first
    assert (len(asked), len(cart_link._picnic_commands)) == (1, 1)
    async with TestingSessionLocal() as db:                 # the hits are in the catalog
        assert await db.get(PicnicProduct, "s100") is not None

    answer = picnic.search

    async def down(query):
        raise RuntimeError("no answer")

    picnic.search = down
    assert await _error(cart_link, "picnic_search", {"q": "Hafer  Milch"}) == "picnic_error"
    picnic.search = answer
    picnic.search_results["hafer milch"] = picnic.search_results["milch"]
    assert (await _data(cart_link, "picnic_search", {"q": "hafer milch"}))["results"] == first["results"]
    # No hits are an answer as well.
    for _ in range(2):
        assert await _data(cart_link, "picnic_search", {"q": "Quittenbrot"}) == {"results": []}
    assert len(asked) == 3


async def test_a_search_is_kept_for_ten_minutes_and_fifty_at_once(cart_link, picnic, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(searches, "_clock", lambda: now)
    monkeypatch.setattr(ass3_link, "PICNIC_COMMANDS_PER_WINDOW", 1000)
    asked = _count_calls(picnic, "search")

    async def search(*texts: str) -> int:
        before = len(asked)
        for text in texts:
            await _data(cart_link, "picnic_search", {"q": text})
        return len(asked) - before

    assert await search("milch") == 1
    now += 599
    assert await search("milch") == 0
    now += 1
    assert await search("milch") == 1
    others = [f"suche {n}" for n in range(49)]
    assert await search(*others) == 49
    assert await search("milch", *others) == 0
    assert await search("eine mehr") == 1                   # "milch" is the oldest
    assert await search(*others) == 0
    assert await search("milch") == 1


async def test_the_page_and_the_apps_share_the_searches(cart_link, picnic, page):
    picnic.search_results["milch"] = [{"items": [
        {"id": f"s{n}", "name": f"Milch {n}", "display_price": 100 + n} for n in range(12)
    ]}]
    asked = _count_calls(picnic, "search")
    apps = (await _data(cart_link, "picnic_search", {"q": "milch"}))["results"]
    hits = (await page.get("/api/picnic/search", params={"q": "MILCH"})).json()["results"]
    assert ([hit["picnic_id"] for hit in apps], len(hits), len(asked)) == ([f"s{n}" for n in range(8)], 12, 1)

    picnic.search_results["brot"] = picnic.search_results["milch"]
    await page.get("/api/picnic/search", params={"q": "brot"})
    assert len((await _data(cart_link, "picnic_search", {"q": "Brot"}))["results"]) == 8
    assert len(asked) == 2


# --- a delivery goes to the right item, and packs scanned in are not booked again

def _items_of(picnic, *products, unit="1,5 l"):
    """The delivery has two packs of each of these (id, name)."""
    detail = copy.deepcopy(picnic.delivery_details["del-1"])
    first = detail["orders"][0]["items"][0]
    detail["orders"][0]["items"] = [copy.deepcopy(first) for _ in products]
    for line, (picnic_id, name) in zip(detail["orders"][0]["items"], products):
        line["items"][0] |= {"id": picnic_id, "name": name, "unit_quantity": unit}
    picnic.delivery_details["del-1"] = detail


async def test_a_line_is_not_proposed_for_the_item_of_another_product(cart_link, picnic):
    _items_of(picnic, ("cola", "Coca-Cola 1,5 l"), ("zero", "Coca-Cola Zero 1,5 l"))
    await _add(
        _item(MILK, "Coca-Cola Zero 1,5 l", 1),
        PicnicProduct(picnic_id="zero", ean=MILK, name="Coca-Cola Zero 1,5 l"),
        PicnicEanLink(ean=MILK, picnic_id="zero", source="gtin"),
    )
    lines = await _lines(cart_link)
    assert lines["zero"]["proposal"]["barcode"] == MILK
    assert lines["cola"]["proposal"]["barcode"] != MILK


async def test_packs_scanned_in_while_the_sheet_is_open_are_not_booked_again(cart_link, picnic):
    _items_of(picnic, ("s100", "Ja! Vollmilch 1 L"), unit="1 L")
    await _add(
        _item(MILK, "Ja! Vollmilch 1 L", 1),
        PicnicProduct(picnic_id="s100", ean=MILK, name="Ja! Vollmilch 1 L"),
        PicnicEanLink(ean=MILK, picnic_id="s100"),
    )
    proposal = (await _lines(cart_link))["s100"]["proposal"]
    await _data(cart_link, "scan_in", {"barcode": MILK, "count": 2, "location_id": None, "op": "abcdefgh1"})
    booking = _commit(_to("s100", proposal["action"], proposal["count"], barcode=proposal["barcode"]))
    assert await _error(cart_link, "import_commit", booking) == "changed_meanwhile"
    assert {i.barcode: i.quantity for i in await _all(InventoryItem)} == {MILK: 3}


async def test_packs_scanned_in_under_a_new_ean_are_taken_off(cart_link, picnic):
    new = "4099999999999"
    _items_of(picnic, ("s100", "Ja! Vollmilch 1 L"), unit="1 L")
    await _add(
        _item(MILK, "Ja! Vollmilch 1 L", 1), _item(new, "Ja! Vollmilch 1 L", 2), _scan(new, 0, 2),
        PicnicProduct(picnic_id="s100", ean=MILK, name="Ja! Vollmilch 1 L"),
        PicnicEanLink(ean=MILK, picnic_id="s100"),
    )
    assert (await _lines(cart_link))["s100"]["scanned_in"] == 2
