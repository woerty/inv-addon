"""The assistant's Picnic tools: cart, orders, delivery archive and search, and how they spare Picnic.

Picnic is a fake that writes down what it is asked, the clocks are moved by
hand. Nothing waits, nothing leaves the machine.
"""

import asyncio
import gc
import json
import math
import threading
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
import python_picnic_api2
from python_picnic_api2.session import PicnicAuthError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.config import get_settings
from app.models import InventoryItem, StorageLocation
from app.models.picnic import (
    PicnicDelivery,
    PicnicDeliveryImport,
    PicnicEanLink,
    PicnicProduct,
)
from app.models.tracked_product import TrackedProduct
from app.services import assistant
from app.services.assistant import picnic_archive, picnic_reads
from app.services.assistant.args import HistoryArgs, NoArgs, SearchArgs
from app.services.assistant.context import ToolContext, ToolError, TurnBudget
from app.services.assistant.limits import (
    CART_TTL_S,
    HISTORY_FETCH_PER_TURN,
    MAX_ALL_SEARCHES_PER_WINDOW,
    MAX_OWN_SEARCHES_PER_WINDOW,
    MAX_PICNIC_READS_PER_TURN,
    MAX_SEARCHES_PER_TURN,
    ORDERS_TTL_S,
    PICNIC_REST_S,
    SEARCH_TTL_S,
)
from app.services.assistant.picnic_reads import (
    UNAVAILABLE_PRICE_CENTS,
    AssistantPicnic,
    CartBusy,
    PicnicResting,
    archive_delivery,
    get_assistant_picnic,
    get_cart,
    get_delivery_history,
    get_orders,
    is_available,
    picnic_error_text,
    places_by_picnic_id,
    rest,
    resting_for,
    search_picnic,
)
from app.services.groomer import limits as groomer_limits
from app.services.picnic import catalog
from app.services.picnic import client as picnic_client_module
from app.services.picnic.client import (
    PicnicAPIError,
    PicnicClient,
    PicnicNotConfigured,
    PicnicReauthRequired,
)
from app.services.picnic.login import PicnicLoginInvalidCode, PicnicLoginSession
from app.services.picnic.pacing import GAP_S, SEARCH_WINDOW_S, PicnicPacer, pacer
from app.services.restock import restock_lock
from tests.conftest import TestingSessionLocal
from tests.fixtures.picnic.fake_client import FakePicnicClient
from tests.fixtures.picnic.sample_deliveries import SAMPLE_DELIVERY_DETAIL
from tests.services.picnic.test_login import _FakePicnicAPI

#: 13:00 in Berlin.
NOW = datetime(2026, 12, 21, 12, 0)
NEW_LOGIN = "Picnic verlangt eine neue Anmeldung. Bitte auf der Picnic-Seite anmelden."


class Clock:
    """A clock moved by hand; its sleep moves it and writes down how long."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class Picnic(FakePicnicClient):
    """The fake client, writing down each read; `error` makes the reads fail."""

    def __init__(self) -> None:
        super().__init__()
        self.deliveries_summary = []
        self.delivery_details = {}
        self.calls: list[str] = []
        self.error: Exception | None = None
        self.unreadable: dict[str, Exception] = {}     # delivery -> what asking for it raises

    def _asked(self, call: str) -> None:
        self.calls.append(call)
        if self.error is not None:
            raise self.error

    async def search(self, query):
        self._asked(f"search {query}")
        return await super().search(query)

    async def get_cart(self):
        self._asked("cart")
        return await super().get_cart()

    async def get_deliveries(self):
        self._asked("deliveries")
        return await super().get_deliveries()

    async def get_delivery(self, delivery_id):
        self._asked(f"delivery {delivery_id}")
        if delivery_id in self.unreadable:
            raise self.unreadable[delivery_id]
        return await super().get_delivery(delivery_id)

    def deliver(self, delivery_id: str, status: str, start: str, *, arrived: str | None = None,
                eta: str | None = None, lines: list[dict] | None = None) -> None:
        """A delivery with a two-hour window from `start`: the overview and its detail."""
        begins = datetime.fromisoformat(start)
        summary = {
            "delivery_id": delivery_id,
            "status": status,
            "slot": {"window_start": start, "window_end": (begins + timedelta(hours=2)).isoformat()},
        }
        if eta:
            shown = datetime.fromisoformat(eta)
            summary["eta2"] = {"start": eta, "end": (shown + timedelta(minutes=20)).isoformat()}
        if arrived:
            summary["delivery_time"] = {"start": arrived, "end": arrived}
        orders = deepcopy(SAMPLE_DELIVERY_DETAIL["orders"])
        if lines is not None:
            orders = [{"items": lines}]
        self.deliveries_summary.append(summary)
        self.delivery_details[delivery_id] = {**summary, "orders": orders}


def _line(picnic_id: str, name: str, quantity: int, total: int, *, discounted: int | None = None) -> dict:
    """An order line as Picnic sends it: the price is the line's, the article's is a sentinel."""
    line = {
        "price": total,
        "items": [{
            "id": picnic_id, "name": name, "unit_quantity": "1 L", "image_ids": ["img"],
            "price": 432199, "decorators": [{"type": "QUANTITY", "quantity": quantity}],
        }],
    }
    if discounted is not None:
        line["decorators"] = [{"type": "PRICE", "display_price": discounted}]
    return line


@pytest.fixture
def clock(monkeypatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(picnic_reads, "_clock", clock)
    return clock


@pytest.fixture
def shop() -> Picnic:
    return Picnic()


@pytest.fixture
def own_pacer(clock) -> PicnicPacer:
    return PicnicPacer(clock=clock, sleep=clock.sleep)


@pytest.fixture
def picnic(shop, clock, own_pacer) -> AssistantPicnic:
    return AssistantPicnic(shop, pacer=own_pacer, clock=clock)


@pytest_asyncio.fixture
async def db():
    async with TestingSessionLocal() as session:
        yield session


@pytest.fixture
def ctx(db, picnic) -> ToolContext:
    return ToolContext(
        db=db, thread_id=1, turn_id=1, tool_use_id="toolu_01", picnic=picnic, readonly=None,
        budget=TurnBudget(), now=NOW, emit=lambda kind, data: None,
    )


def _next_turn(ctx: ToolContext) -> ToolContext:
    return replace(ctx, budget=TurnBudget())


async def _error(call) -> str:
    with pytest.raises(ToolError) as raised:
        await call
    return str(raised.value)


async def _stock(db, barcode: str, place: str | None, *, quantity: int = 1) -> None:
    location = None
    if place is not None:
        location = await db.scalar(select(StorageLocation).where(StorageLocation.name == place))
        location = location or StorageLocation(name=place)
    db.add(InventoryItem(barcode=barcode, name=barcode, quantity=quantity, storage_location=location))
    await db.commit()


# ── The cart ─────────────────────────────────────────────────────────


async def test_cart_is_read_once_within_its_ttl(ctx, shop, clock):
    shop.cart_items = {"s1": 2}

    first = await get_cart(ctx, NoArgs())
    clock.now += CART_TTL_S - 1
    assert await get_cart(ctx, NoArgs()) == first
    assert shop.calls == ["cart"]
    assert ctx.budget.picnic_reads == 1         # what comes from the cache costs nothing

    clock.now += 2
    await get_cart(ctx, NoArgs())
    assert shop.calls == ["cart", "cart"]


async def test_cart_lists_lines_total_and_the_chosen_window(ctx, shop):
    shop.cart = {
        "items": [
            {"items": [{"id": "s1", "name": "Vollmilch", "unit_quantity": "1 L", "price": 119,
                        "image_id": "img1", "decorators": [{"type": "QUANTITY", "quantity": 2}]}]},
            {"items": [{"id": "s2", "name": "Tahini", "unit_quantity": "300 g",
                        "price": UNAVAILABLE_PRICE_CENTS}]},
        ],
        "selected_slot": {"slot_id": "a"},
        "delivery_slots": [{"slot_id": "a", "window_start": "2026-12-22T17:00:00.000+00:00",
                            "window_end": "2026-12-22T18:00:00.000+00:00"}],
    }

    cart = await get_cart(ctx, NoArgs())

    assert cart["items"] == [
        {"picnic_id": "s1", "name": "Vollmilch", "unit_quantity": "1 L", "quantity": 2,
         "price_cents": 119, "available": True},
        {"picnic_id": "s2", "name": "Tahini", "unit_quantity": "300 g", "quantity": 1,
         "price_cents": None, "available": False},
    ]
    assert cart["total_items"] == 3
    assert cart["total_price_cents"] == 238     # not 99999 more for what cannot be had
    assert (cart["slot_start"], cart["slot_end"]) == ("2026-12-22T18:00+01:00", "2026-12-22T19:00+01:00")
    fetched_at = datetime.fromisoformat(cart["fetched_at"])
    assert abs(datetime.now(UTC) - fetched_at) < timedelta(minutes=2)


async def test_what_is_seen_goes_into_the_catalog_without_overwriting_it(ctx, shop, db):
    """propose_cart takes only products of the catalog cache, so the cart, orders and history feed it."""
    db.add(PicnicProduct(picnic_id="s1", name="Hafermilch", unit_quantity="1 L", last_price_cents=179))
    await db.commit()
    shop.cart_items = {"s1": 1, "s2": 1}
    shop.deliver("open", "CURRENT", "2026-12-22T18:00:00+01:00", lines=[_line("s3", "Tofu", 1, 199)])
    shop.deliver("old", "COMPLETED", "2026-12-01T18:00:00+01:00", lines=[_line("s4", "Reis", 1, 249)])

    await get_cart(ctx, NoArgs())
    await get_orders(ctx, NoArgs())
    await get_delivery_history(ctx, HistoryArgs())

    async with TestingSessionLocal() as other:  # committed
        rows = (await other.scalars(select(PicnicProduct).order_by(PicnicProduct.picnic_id))).all()
    assert [(r.picnic_id, r.name, r.last_price_cents) for r in rows] == [
        ("s1", "Hafermilch", 179), ("s2", "s2", None), ("s3", "Tofu", 199), ("s4", "Reis", 249),
    ]


# ── Orders ───────────────────────────────────────────────────────────


async def test_orders_lists_open_and_todays_deliveries_with_places(ctx, shop, db):
    shop.deliver("open", "CURRENT", "2026-12-23T18:00:00+01:00")
    shop.deliver("today", "COMPLETED", "2026-12-21T08:00:00+01:00", arrived="2026-12-21T08:41:12+01:00")
    shop.deliver("yesterday", "COMPLETED", "2026-12-20T18:00:00+01:00")
    shop.deliver("cancelled", "CANCELLED", "2026-12-21T18:00:00+01:00")
    db.add(PicnicEanLink(ean="4014400900057", picnic_id="s100"))
    await _stock(db, "4014400900057", "Kühlschrank", quantity=0)

    orders = (await get_orders(ctx, NoArgs()))["orders"]

    assert [(o["delivery_id"], o["is_today"]) for o in orders] == [("today", True), ("open", False)]
    for order in orders:
        assert order["total_items"] == 3
        assert order["total_price_cents"] == 347
        assert order["items"] == [
            {"picnic_id": "s100", "name": "Ja! Vollmilch 1 L", "unit_quantity": "1 L", "quantity": 2,
             "price_cents": 99, "available": True, "place": "Kühlschrank"},
            {"picnic_id": "s200", "name": "Barilla Spaghetti Nr. 5 500 g", "unit_quantity": "500 g",
             "quantity": 1, "price_cents": 149, "available": True, "place": None},
        ]
    assert shop.calls == ["deliveries", "delivery today", "delivery open"]
    json.dumps(orders)


async def test_orders_carry_window_arrival_estimate_and_arrival(ctx, shop):
    shop.deliver("done", "COMPLETED", "2026-12-21T07:00:00+00:00", arrived="2026-12-21T07:41:12.524+00:00")
    shop.deliver("open", "CURRENT", "2026-12-21T19:00:00+01:00", eta="2026-12-21T20:19:37.273+01:00")

    done, coming = (await get_orders(ctx, NoArgs()))["orders"]

    times = ("status", "slot_start", "slot_end", "eta_start", "eta_end", "delivered_at")
    assert [done[key] for key in times] == [
        "COMPLETED", "2026-12-21T08:00+01:00", "2026-12-21T10:00+01:00", None, None, "2026-12-21T08:41+01:00",
    ]
    assert [coming[key] for key in times] == [
        "CURRENT", "2026-12-21T19:00+01:00", "2026-12-21T21:00+01:00",
        "2026-12-21T20:19+01:00", "2026-12-21T20:39+01:00", None,
    ]


async def test_today_is_the_day_in_berlin(ctx, shop):
    shop.deliver("late", "CURRENT", "2026-12-21T22:30:00+00:00")        # 23:30 in Berlin
    shop.deliver("after", "CURRENT", "2026-12-21T23:30:00+00:00")       # 00:30 the day after
    late_evening = replace(ctx, now=datetime(2026, 12, 20, 23, 30))     # 00:30 on the 21st

    orders = (await get_orders(late_evening, NoArgs()))["orders"]

    assert [(o["delivery_id"], o["is_today"]) for o in orders] == [("late", True), ("after", False)]


async def test_lines_of_one_product_are_one_line(ctx, shop, db):
    """Picnic sends one line per piece for some products."""
    shop.deliver("d1", "COMPLETED", "2026-12-21T08:00:00+01:00", lines=[
        _line("s1", "Milch", 1, 100), _line("s2", "Reis", 3, 500),
        _line("s1", "Milch", 1, 100, discounted=60),
    ])

    order = (await get_orders(ctx, NoArgs()))["orders"][0]

    assert [(i["picnic_id"], i["quantity"], i["price_cents"]) for i in order["items"]] == [
        ("s1", 2, 100), ("s2", 3, 167),
    ]
    assert order["total_price_cents"] == 660    # no total from Picnic: what the lines cost
    kept = await db.get(PicnicDelivery, "d1")
    assert [(line.position, line.line_total_cents) for line in kept.lines] == [(0, 160), (1, 500)]


async def test_places_come_from_the_strongest_link_and_the_most_rows(db):
    """A barcode is one product, as for the need: what is linked to another one says
    nothing about this one's place, also when only this one is asked about."""
    db.add_all([
        PicnicEanLink(ean="e1", picnic_id="s1"),
        PicnicProduct(picnic_id="s2", ean="e1", name="B"),              # the link says s1
        PicnicEanLink(ean="e2", picnic_id="s1"), PicnicEanLink(ean="e3", picnic_id="s1"),
        PicnicProduct(picnic_id="s3", ean="e4", name="C", last_seen=datetime(2026, 12, 2)),
        PicnicProduct(picnic_id="s4", ean="e4", name="C, sechs Stück", last_seen=datetime(2026, 12, 1)),
        TrackedProduct(barcode="e5", picnic_id="s5", name="D", min_quantity=1, target_quantity=2),
        PicnicEanLink(ean="e6", picnic_id="s5"),
        PicnicEanLink(ean="e7", picnic_id="s6"),
    ])
    for barcode, place in [("e1", "Vorrat"), ("e2", "Keller"), ("e3", "Keller"), ("e4", "Bad"),
                           ("e5", "Vorrat"), ("e6", "Keller"), ("e7", None)]:
        await _stock(db, barcode, place)

    assert await places_by_picnic_id(db, ["s1", "s2", "s3", "s4", "s5", "s6", "s7"]) == {
        "s1": "Keller", "s3": "Bad", "s5": "Keller",       # a tie: by name
    }
    assert await places_by_picnic_id(db, ["s2", "s4"]) == {}
    assert await places_by_picnic_id(db, []) == {}


# ── The archive ──────────────────────────────────────────────────────


async def test_completed_deliveries_go_into_the_archive_and_are_not_fetched_again(ctx, shop, clock, db):
    shop.deliver("d1", "COMPLETED", "2026-12-21T08:00:00+01:00", arrived="2026-12-21T08:41:12+01:00")

    first = await get_orders(ctx, NoArgs())

    async with TestingSessionLocal() as other:  # committed
        kept = await other.get(PicnicDelivery, "d1")
    assert (kept.status, kept.total_price_cents) == ("COMPLETED", 347)
    assert kept.delivered_at == datetime(2026, 12, 21, 7, 41, 12)       # naive UTC
    assert kept.window_end == datetime(2026, 12, 21, 9, 0)
    assert [(li.position, li.picnic_id, li.name, li.unit_quantity, li.quantity, li.price_cents,
             li.line_total_cents) for li in kept.lines] == [
        (0, "s100", "Ja! Vollmilch 1 L", "1 L", 2, 99, 198),
        (1, "s200", "Barilla Spaghetti Nr. 5 500 g", "500 g", 1, 149, 149),
    ]

    clock.now += ORDERS_TTL_S + 1
    assert await get_orders(ctx, NoArgs()) == first
    assert (await get_delivery_history(ctx, HistoryArgs()))["deliveries"][0]["delivery_id"] == "d1"
    assert shop.calls == ["deliveries", "delivery d1", "deliveries"]


async def test_a_detail_from_before_the_delivery_answers_but_is_not_archived(ctx, shop, clock, db):
    """The overview can be ahead of the detail: each is kept for its own two minutes."""
    shop.deliver("d1", "COMPLETED", "2026-12-21T12:00:00+01:00", arrived="2026-12-21T12:30:00+01:00",
                 lines=[_line("s1", "Milch", 1, 100), _line("s2", "Reis", 1, 200)])
    delivered = shop.delivery_details["d1"]
    shop.delivery_details["d1"] = {**delivered, "status": "CURRENT"}

    (order,) = (await get_orders(ctx, NoArgs()))["orders"]
    (past,) = (await get_delivery_history(ctx, HistoryArgs()))["deliveries"]
    for answer in (order, past):
        assert (answer["status"], answer["delivered_at"]) == ("COMPLETED", "2026-12-21T12:30+01:00")
        assert [item["picnic_id"] for item in answer["items"]] == ["s1", "s2"]
    assert await db.scalar(select(func.count()).select_from(PicnicDelivery)) == 0

    shop.delivery_details["d1"] = {**delivered, "orders": [{"items": [_line("s1", "Milch", 1, 100)]}]}
    clock.now += ORDERS_TTL_S
    await get_orders(ctx, NoArgs())

    kept = await db.get(PicnicDelivery, "d1")
    assert (kept.status, [line.picnic_id for line in kept.lines]) == ("COMPLETED", ["s1"])


async def test_archiving_twice_keeps_one_delivery(db):
    first = await archive_delivery(db, SAMPLE_DELIVERY_DETAIL)
    assert await archive_delivery(db, SAMPLE_DELIVERY_DETAIL) is first
    await db.commit()
    assert await db.scalar(select(func.count()).select_from(PicnicDelivery)) == 1


async def test_a_row_somebody_else_wrote_meanwhile_costs_nothing(ctx, shop, monkeypatch):
    """The other answer or the groomer may add the same product between the look and the insert."""
    shop.cart_items = {"s1": 1}
    upsert, failures = picnic_archive.upsert_product, [IntegrityError("INSERT", {}, Exception("duplicate"))]

    async def upsert_after_somebody_else(db, data):
        if failures:
            raise failures.pop()
        return await upsert(db, data)

    monkeypatch.setattr(picnic_archive, "upsert_product", upsert_after_somebody_else)
    assert (await get_cart(ctx, NoArgs()))["total_items"] == 1
    assert await ctx.db.get(PicnicProduct, "s1") is not None


async def test_the_cart_knows_prices_better_than_the_catalog_and_an_order_does_not(ctx, shop, db):
    for picnic_id, price in [("s1", 179), ("s2", 249), ("s3", 199), ("s4", 99)]:
        db.add(PicnicProduct(picnic_id=picnic_id, name=f"Name {picnic_id}", unit_quantity="1 L",
                             last_price_cents=price))
    await db.commit()
    shop.cart = {"items": [
        {"id": "s1", "name": "Anders", "quantity": 1, "price": 189},
        {"id": "s2", "name": "Anders", "quantity": 1, "price": UNAVAILABLE_PRICE_CENTS},
        {"id": "s4", "name": "Anders", "quantity": 1},                  # no price says nothing
    ]}
    shop.deliver("open", "CURRENT", "2026-12-22T18:00:00+01:00", lines=[_line("s3", "Tofu", 1, 299)])

    await get_cart(ctx, NoArgs())
    await get_orders(ctx, NoArgs())

    async with TestingSessionLocal() as other:  # committed
        rows = (await other.scalars(select(PicnicProduct).order_by(PicnicProduct.picnic_id))).all()
    assert [(r.picnic_id, r.name, r.unit_quantity, r.last_price_cents) for r in rows] == [
        ("s1", "Name s1", "1 L", 189), ("s2", "Name s2", "1 L", UNAVAILABLE_PRICE_CENTS),
        ("s3", "Name s3", "1 L", 199), ("s4", "Name s4", "1 L", 99),
    ]


async def test_products_are_written_in_one_order(ctx, shop, monkeypatch):
    """Two answers adding the same products in different orders would wait for each other in Postgres."""
    written = []
    upsert = catalog.upsert_product

    async def upsert_product(db, data):
        written.append(data.picnic_id)
        return await upsert(db, data)

    monkeypatch.setattr(picnic_archive, "upsert_product", upsert_product)
    monkeypatch.setattr(catalog, "upsert_product", upsert_product)
    shop.cart_items = {"s3": 1, "s1": 1, "s2": 1}
    shop.deliver("d1", "COMPLETED", "2026-12-21T08:00:00+01:00",
                 lines=[_line("s6", "Reis", 1, 100), _line("s5", "Mehl", 1, 100)])
    shop.search_results["tee"] = [{"items": [{"id": "s9", "name": "Grüntee"}, {"id": "s8", "name": "Tee"}]}]

    await get_cart(ctx, NoArgs())
    await get_orders(ctx, NoArgs())
    hits = (await search_picnic(ctx, SearchArgs(query="Tee")))["results"]

    assert written == ["s1", "s2", "s3", "s5", "s6", "s8", "s9"]
    assert [hit["picnic_id"] for hit in hits] == ["s9", "s8"]           # Picnic's order, best first


async def test_history_fetches_at_most_four_new_deliveries_per_turn(ctx, shop):
    for day in range(1, 7):
        shop.deliver(f"d{day}", "COMPLETED", f"2026-12-0{day}T18:00:00+01:00")
    shop.deliver("open", "CURRENT", "2026-12-23T18:00:00+01:00")

    history = await get_delivery_history(ctx, HistoryArgs(count=6))

    assert shop.calls == ["deliveries", *(f"delivery d{day}" for day in (6, 5, 4, 3))]  # newest first
    assert len(shop.calls) - 1 == HISTORY_FETCH_PER_TURN
    assert [d["delivery_id"] for d in history["deliveries"]] == ["d6", "d5", "d4", "d3"]
    assert history["deliveries"][0]["slot_start"] == "2026-12-06T18:00+01:00"
    assert history["deliveries"][0]["items"][0] == {
        "picnic_id": "s100", "name": "Ja! Vollmilch 1 L", "unit_quantity": "1 L", "price_cents": 99,
        "quantity": 2,
    }
    assert history["completed_total"] == 6
    assert history["note"] == (
        "Noch 2 ältere Lieferungen nicht im Archiv; frag noch einmal, um sie zu holen."
    )

    # Asked again in the same answer: nothing more from Picnic.
    assert await get_delivery_history(ctx, HistoryArgs(count=6)) == history
    assert len(shop.calls) == 5

    history = await get_delivery_history(_next_turn(ctx), HistoryArgs(count=5))
    assert [d["delivery_id"] for d in history["deliveries"]] == ["d6", "d5", "d4", "d3", "d2"]
    assert history["note"] == ""
    assert shop.calls[5:] == ["delivery d2"]


async def test_history_names_a_single_missing_delivery(ctx, shop):
    for day in range(1, 6):
        shop.deliver(f"d{day}", "COMPLETED", f"2026-12-0{day}T18:00:00+01:00")
    history = await get_delivery_history(ctx, HistoryArgs(count=5))
    assert history["note"] == "Noch 1 ältere Lieferung nicht im Archiv; frag noch einmal, um sie zu holen."


REFUSED = PicnicAPIError("DELIVERY_NOT_FOUND", "Delivery not found")


async def test_one_unreadable_delivery_does_not_hide_the_others(ctx, shop):
    for day in (1, 5, 9):
        shop.deliver(f"d{day}", "COMPLETED", f"2026-12-0{day}T18:00:00+01:00")
    shop.unreadable["d5"] = REFUSED

    for turn in (ctx, _next_turn(ctx)):
        history = await get_delivery_history(turn, HistoryArgs())
        assert [d["delivery_id"] for d in history["deliveries"]] == ["d9", "d1"]
        assert history["note"] == (
            "Lieferung vom 05.12.2026 nicht lesbar (Picnic hat abgelehnt: Delivery not found)."
        )
        assert resting_for() == 0
    # Only the unreadable one is asked for again.
    assert shop.calls == ["deliveries", "delivery d9", "delivery d5", "delivery d1", "delivery d5"]


@pytest.mark.parametrize("error", [
    PicnicAPIError("DELIVERY_NOT_FOUND", ""),
    PicnicAPIError("NO_DELIVERY", "Delivery not found"),
    PicnicAPIError("X", "Delivery is no longer available"),
    PicnicAPIError("DELIVERY_NOT_AVAILABLE", ""),
    PicnicAPIError("HTTP_404", ""),
    PicnicAPIError("X", "Lieferung nicht gefunden"),
])
async def test_a_refusal_of_one_delivery_is_recognised(picnic, shop, error):
    shop.unreadable["d5"] = error
    with pytest.raises(PicnicAPIError):
        await picnic.delivery(None, "d5")
    assert resting_for() == 0


async def test_unreadable_deliveries_count_towards_the_four_of_an_answer(ctx, shop):
    for day in range(1, 7):
        shop.deliver(f"d{day}", "COMPLETED", f"2026-12-0{day}T18:00:00+01:00")
        shop.unreadable[f"d{day}"] = REFUSED
    del shop.unreadable["d3"]

    history = await get_delivery_history(ctx, HistoryArgs(count=6))

    assert [d["delivery_id"] for d in history["deliveries"]] == ["d3"]
    assert len(shop.calls) == 1 + HISTORY_FETCH_PER_TURN
    assert history["note"].count("nicht lesbar") == 3
    assert history["note"].endswith(
        "Noch 2 ältere Lieferungen nicht im Archiv; frag noch einmal, um sie zu holen."
    )


@pytest.mark.parametrize(("error", "says"), [
    (RuntimeError("boom"), "Picnic hat nicht geantwortet"),
    (PicnicAPIError("HTTP_429", ""), "Picnic hat abgelehnt: HTTP_429"),
    (PicnicAPIError("NO_DELIVERY", "Too many requests"), "Picnic hat abgelehnt: Too many requests"),
    (PicnicAPIError("NO_DELIVERY", "Forbidden"), "Picnic hat abgelehnt: Forbidden"),
    (PicnicAPIError("AUTH_ERROR", ""), "Picnic hat abgelehnt: AUTH_ERROR"),
    (PicnicAPIError("NO_DELIVERY", ""), "Picnic hat abgelehnt: NO_DELIVERY"),    # a 429 with an empty body
    (PicnicAPIError("NO_DELIVERY", "Internal Server Error"), "Picnic hat abgelehnt: Internal Server Error"),
    (PicnicAPIError("NO_DELIVERY", "Service not available"), "Picnic hat abgelehnt: Service not available"),
    (PicnicAPIError("THROTTLED", ""), "Picnic hat abgelehnt: THROTTLED"),
    (PicnicAPIError("HTTP_503", "Not available"), "Picnic hat abgelehnt: Not available"),
    (PicnicReauthRequired("2FA"), NEW_LOGIN.rstrip(".")),
])
async def test_an_outage_ends_the_fetching_but_not_the_answer(ctx, shop, error, says):
    for day in (1, 5, 9):
        shop.deliver(f"d{day}", "COMPLETED", f"2026-12-0{day}T18:00:00+01:00")
    shop.unreadable["d5"] = error

    history = await get_delivery_history(ctx, HistoryArgs())
    assert [d["delivery_id"] for d in history["deliveries"]] == ["d9"]
    assert history["note"] == (
        f"Lieferung vom 05.12.2026 nicht lesbar ({says}). "
        "Noch 1 ältere Lieferung nicht im Archiv; frag in 10 min noch einmal, um sie zu holen."
    )
    assert resting_for() > 0

    # While the assistant rests, what is there is still told.
    history = await get_delivery_history(_next_turn(ctx), HistoryArgs())
    assert [d["delivery_id"] for d in history["deliveries"]] == ["d9"]
    assert history["note"] == (
        "Picnic macht gerade Pause (noch 10 min), weil eben etwas schiefging. "
        "Noch 2 ältere Lieferungen nicht im Archiv; frag in 10 min noch einmal, um sie zu holen."
    )
    assert shop.calls == ["deliveries", "delivery d9", "delivery d5"]


async def test_history_fails_only_with_nothing_to_tell(ctx, shop):
    assert await get_delivery_history(ctx, HistoryArgs()) == {
        "deliveries": [], "completed_total": 0, "note": "",
    }
    shop.deliver("d5", "COMPLETED", "2026-12-05T18:00:00+01:00")
    shop.unreadable["d5"] = REFUSED
    fresh = replace(ctx, picnic=AssistantPicnic(shop, pacer=ctx.picnic._pacer, clock=ctx.picnic._clock))
    assert await _error(get_delivery_history(fresh, HistoryArgs())) == (
        "Lieferung vom 05.12.2026 nicht lesbar (Picnic hat abgelehnt: Delivery not found)."
    )


# ── Search ───────────────────────────────────────────────────────────


async def test_search_returns_hits_and_fills_the_catalog(ctx, shop, db):
    shop.search_results["tahini"] = [{"items": [
        {"id": "s7", "name": "Tahini", "unit_quantity": "300 g", "display_price": UNAVAILABLE_PRICE_CENTS},
    ]}]

    found = await search_picnic(ctx, SearchArgs(query="Milch", limit=1))
    assert found == {"results": [
        {"picnic_id": "s100", "name": "Ja! Vollmilch 1 L", "unit_quantity": "1 L", "price_cents": 99,
         "available": True},
    ]}
    assert (await search_picnic(ctx, SearchArgs(query="Tahini")))["results"] == [
        {"picnic_id": "s7", "name": "Tahini", "unit_quantity": "300 g", "price_cents": None,
         "available": False},
    ]
    async with TestingSessionLocal() as other:  # committed
        assert set(await other.scalars(select(PicnicProduct.picnic_id))) == {"s100", "s7"}


async def test_search_budget_per_turn(ctx, shop, clock, own_pacer):
    for i in range(MAX_SEARCHES_PER_TURN):
        await search_picnic(ctx, SearchArgs(query=f"Milch {i}"))
    assert await _error(search_picnic(ctx, SearchArgs(query="Reis"))) == (
        "Budget für Picnic-Suchen in dieser Antwort aufgebraucht."
    )
    # The same search again comes from the cache: no request, no note, no cost.
    await search_picnic(ctx, SearchArgs(query="MILCH 0"))
    assert len(shop.calls) == own_pacer.search_count() == ctx.budget.searches == MAX_SEARCHES_PER_TURN

    clock.now += SEARCH_TTL_S
    await search_picnic(_next_turn(ctx), SearchArgs(query="Milch 0"))
    assert len(shop.calls) == MAX_SEARCHES_PER_TURN + 1


async def test_own_searches_are_capped_per_window(ctx, shop, clock):
    first = clock.now
    for i in range(MAX_OWN_SEARCHES_PER_WINDOW):
        await search_picnic(_next_turn(ctx), SearchArgs(query=f"Milch {i}"))

    clock.now = first + SEARCH_WINDOW_S - 61
    sixteenth = _next_turn(ctx)
    assert await _error(search_picnic(sixteenth, SearchArgs(query="Reis"))) == (
        "Suchbudget aufgebraucht; in 2 min wieder."
    )
    assert len(shop.calls) == MAX_OWN_SEARCHES_PER_WINDOW
    assert sixteenth.budget.searches == 0

    clock.now = first + SEARCH_WINDOW_S
    await search_picnic(sixteenth, SearchArgs(query="Reis"))
    assert shop.calls[-1] == "search Reis"


async def test_groomer_searches_count_towards_the_assistants_cap(ctx, shop, own_pacer):
    for _ in range(MAX_ALL_SEARCHES_PER_WINDOW - 1):
        own_pacer.note_search("groomer.search")
    await search_picnic(ctx, SearchArgs(query="Reis"))
    assert shop.calls == ["search Reis"]

    # That was the 80th.
    assert await _error(search_picnic(ctx, SearchArgs(query="Mehl"))) == (
        "Picnic hatte gerade viele Suchen; in 30 min wieder."
    )
    assert shop.calls == ["search Reis"]


async def test_assistant_searches_are_noted_in_the_shared_log(ctx, shop, monkeypatch):
    slept = []

    async def sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    shared = replace(ctx, picnic=AssistantPicnic(shop))

    await search_picnic(shared, SearchArgs(query="Reis"))
    await search_picnic(shared, SearchArgs(query="Mehl"))

    assert pacer.search_count(caller_prefix="assistant") == 2
    assert groomer_limits.picnic_searches() == 2
    assert len(slept) == 1 and 0 < slept[0] <= GAP_S


async def test_a_failed_search_is_noted_too(ctx, shop, own_pacer):
    shop.error = PicnicAPIError("HTTP_429", "Too many requests")
    assert await _error(search_picnic(ctx, SearchArgs(query="Reis"))) == (
        "Picnic hat abgelehnt: Too many requests"
    )
    assert own_pacer.search_count(caller_prefix="assistant") == 1


# ── Sparing Picnic ───────────────────────────────────────────────────


def test_price_99999_means_not_available():
    assert UNAVAILABLE_PRICE_CENTS == 99999
    assert not is_available(99999)
    assert is_available(99998)
    assert is_available(None)


async def test_a_failed_new_login_becomes_a_german_sentence_and_rests(ctx, shop):
    shop.error = PicnicReauthRequired("2FA login required")

    assert await _error(get_cart(ctx, NoArgs())) == NEW_LOGIN
    assert resting_for() > 0

    shop.error = None
    for call in (get_orders(ctx, NoArgs()), get_delivery_history(ctx, HistoryArgs()),
                 search_picnic(ctx, SearchArgs(query="Reis")), get_cart(ctx, NoArgs())):
        assert "Pause" in await _error(call)
    assert shop.calls == ["cart"]


async def test_a_failed_read_rests_the_assistants_picnic(ctx, shop, clock, own_pacer):
    shop.cart_items = {"s1": 1}
    await get_cart(ctx, NoArgs())
    shop.error = RuntimeError("boom")

    assert await _error(get_orders(ctx, NoArgs())) == "Picnic hat nicht geantwortet."
    assert resting_for() == PICNIC_REST_S

    shop.error = None
    clock.now += 30
    assert await _error(search_picnic(ctx, SearchArgs(query="Reis"))) == (
        "Picnic macht gerade Pause (noch 10 min), weil eben etwas schiefging."
    )
    assert (ctx.budget.searches, own_pacer.search_count()) == (0, 0)
    assert (await get_cart(ctx, NoArgs()))["total_items"] == 1      # the kept cart still answers
    assert shop.calls == ["cart", "deliveries"]
    async with own_pacer.slot("groomer.search", self_paced=True):   # the groomer goes on
        pass

    clock.now += PICNIC_REST_S - 30
    assert resting_for() == 0
    await search_picnic(ctx, SearchArgs(query="Reis"))
    assert shop.calls[-1] == "search Reis"


async def test_a_request_already_waiting_is_not_sent_after_a_failure(picnic, shop, clock):
    """Two answers at once: the second waits for its slot while the first one's request fails."""
    shop.error = RuntimeError("boom")
    outcomes = await asyncio.gather(
        picnic.cart(TurnBudget()), picnic.deliveries(TurnBudget()), return_exceptions=True,
    )
    assert [type(outcome) for outcome in outcomes] == [RuntimeError, PicnicResting]
    assert shop.calls == ["cart"]


@pytest.mark.parametrize(("read", "answer"), [
    (lambda picnic: picnic.cart(None), "cart"),
    (lambda picnic: picnic.delivery(None, "d1"), "delivery"),
])
async def test_an_answer_that_is_none_counts_as_a_failure(picnic, shop, read, answer):
    """The library ignores the HTTP status: a refusal without an error code would
    read as an empty cart, or stay in the archive as an empty delivery."""
    shop.cart = shop.delivery_details["d1"] = {"message": "Too many requests"}
    with pytest.raises(PicnicAPIError, match="Too many requests"):
        await read(picnic)
    assert resting_for() > 0


async def test_a_picnic_that_never_answers_is_given_up(picnic, shop, own_pacer, monkeypatch):
    async def never():
        await asyncio.Event().wait()

    monkeypatch.setattr(picnic_reads, "PICNIC_TIMEOUT_S", 0.01)
    monkeypatch.setattr(picnic_reads, "PICNIC_DEAD_S", 0.01)
    monkeypatch.setattr(shop, "get_cart", never)
    with pytest.raises(TimeoutError) as raised:
        await picnic.cart(None)
    assert picnic_error_text(raised.value) == "Picnic hat nicht geantwortet."
    assert resting_for() > 0
    async with asyncio.timeout(1), own_pacer.slot("groomer.search", self_paced=True):
        pass                                    # a dead connection does not stop the groomer for good


@pytest.mark.parametrize("fails", [False, True])
async def test_an_unanswered_request_keeps_the_slot_until_it_ends(picnic, shop, clock, own_pacer,
                                                                  monkeypatch, caplog, fails):
    answer = asyncio.Event()

    async def late_cart():
        await answer.wait()
        shop.calls.append("cart answered")
        if fails:
            raise RuntimeError("boom")
        return {"items": []}

    monkeypatch.setattr(picnic_reads, "PICNIC_TIMEOUT_S", 0.01)
    monkeypatch.setattr(shop, "get_cart", late_cart)
    with pytest.raises(TimeoutError):
        await picnic.cart(None)                 # the answer goes on without it ...

    async def groomer_search():
        async with own_pacer.slot("groomer.search", self_paced=True):
            shop.calls.append("groomer")

    groomer = asyncio.create_task(groomer_search())
    await asyncio.sleep(0.03)
    assert shop.calls == []                     # ... but nobody starts a request beside it
    answer.set()
    await groomer
    assert shop.calls == ["cart answered", "groomer"]
    assert clock.sleeps == [GAP_S]
    gc.collect()
    assert not [record for record in caplog.records if record.name == "asyncio"]


async def test_waiting_for_a_slot_has_an_end(picnic, shop, own_pacer, monkeypatch):
    monkeypatch.setattr(picnic_reads, "PICNIC_TIMEOUT_S", 0.01)
    async with own_pacer.slot("groomer.search", self_paced=True):
        with pytest.raises(TimeoutError):
            await picnic.cart(None)
        assert resting_for() == 0               # nothing was sent, so nothing failed
        waiting = asyncio.create_task(picnic.cart(None))
        await asyncio.sleep(0)
        rest()
        with pytest.raises(PicnicResting):
            await waiting
    assert shop.calls == []


@pytest.mark.parametrize("two_factor", [True, False])
async def test_a_sign_in_under_way_is_not_cut_off(clock, own_pacer, monkeypatch, tmp_path, two_factor):
    """The shared client signs in again by itself when its token is refused. Cut off, it
    would forget the outcome, and the next request would sign in once more."""
    logins, let_go = [], threading.Event()

    class RefusedToken:
        def get_cart(self):
            raise PicnicAuthError("Picnic authentication error")

    class SlowSignIn:
        def __init__(self, **kwargs):
            self.session = SimpleNamespace(auth_token=None, request=lambda *a, **k: None)

        def login(self, username, password):
            logins.append(username)
            assert let_go.wait(5)
            if two_factor:
                raise python_picnic_api2.Picnic2FARequired("2FA")
            self.session.auth_token = "new-token"

        def get_cart(self):
            return {"items": []}

        def get_deliveries(self):
            return []

    monkeypatch.setattr(python_picnic_api2, "PicnicAPI", SlowSignIn)
    monkeypatch.setenv("PICNIC_MAIL", "test@example.com")
    monkeypatch.setenv("PICNIC_PASSWORD", "x")
    monkeypatch.setenv("PICNIC_TOKEN_PATH", str(tmp_path / "token.json"))
    get_settings.cache_clear()
    client = PicnicClient()
    client._inner = RefusedToken()
    picnic = AssistantPicnic(client, pacer=own_pacer, clock=clock)

    monkeypatch.setattr(picnic_reads, "PICNIC_TIMEOUT_S", 0.05)
    with pytest.raises(TimeoutError):
        await picnic.cart(None)
    monkeypatch.setattr(picnic_reads, "PICNIC_TIMEOUT_S", 5)
    picnic_reads.forget_rest()
    following = asyncio.create_task(picnic.deliveries(None))
    await asyncio.sleep(0.05)
    assert logins == ["test@example.com"]
    let_go.set()

    if two_factor:
        with pytest.raises((PicnicReauthRequired, PicnicResting)):
            await following
    else:
        assert await following == []
        assert json.loads((tmp_path / "token.json").read_text()) == {"token": "new-token"}
    assert (client._paused_until == math.inf) is two_factor
    assert logins == ["test@example.com"]


async def test_requests_keep_the_shared_gap(ctx, shop, clock, own_pacer):
    shop.deliver("d1", "CURRENT", "2026-12-23T18:00:00+01:00")

    await get_cart(ctx, NoArgs())
    assert clock.sleeps == []
    await get_orders(ctx, NoArgs())
    assert clock.sleeps == [GAP_S, GAP_S]
    async with own_pacer.slot("groomer.search", self_paced=True):
        pass
    await search_picnic(ctx, SearchArgs(query="Reis"))
    assert clock.sleeps == [GAP_S] * 4          # also between the assistant and the groomer


async def test_a_stopped_turn_holds_the_slot_until_picnic_has_answered(picnic, shop, clock, own_pacer):
    """A sent request runs on in its thread; the next one may not start beside it."""
    sent, answer = asyncio.Event(), asyncio.Event()
    get_cart_now = shop.get_cart

    async def slow_cart():
        sent.set()
        await answer.wait()
        return await get_cart_now()

    shop.get_cart = slow_cart
    turn = asyncio.create_task(picnic.cart(None))
    await sent.wait()
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn                              # the turn stops at once ...

    async def groomer_search():
        async with own_pacer.slot("groomer.search", self_paced=True):
            shop.calls.append("groomer")

    groomer = asyncio.create_task(groomer_search())
    for _ in range(10):
        await asyncio.sleep(0)
    assert shop.calls == [] and clock.sleeps == []

    clock.now += 7
    answer.set()
    await groomer
    assert shop.calls == ["cart", "groomer"]
    assert clock.sleeps == [GAP_S]              # ... and the gap counts from the answer
    await picnic.cart(None)
    assert shop.calls == ["cart", "groomer"]    # which was kept


async def test_a_failure_after_the_turn_was_stopped_still_rests(picnic, shop, caplog):
    sent, answer = asyncio.Event(), asyncio.Event()

    async def failing_cart():
        sent.set()
        await answer.wait()
        raise RuntimeError("boom")

    shop.get_cart = failing_cart
    turn = asyncio.create_task(picnic.cart(None))
    await sent.wait()
    turn.cancel()
    await asyncio.wait([turn])
    answer.set()
    while picnic._tasks:
        await asyncio.sleep(0)
    assert resting_for() > 0
    del turn
    gc.collect()                                # asyncio complains about an error nobody took
    assert not [record for record in caplog.records if record.name == "asyncio"]


async def test_a_turn_stopped_while_waiting_sends_nothing(picnic, shop, own_pacer):
    async with own_pacer.slot("groomer.search", self_paced=True):
        turn = asyncio.create_task(picnic.cart(None))
        for _ in range(3):
            await asyncio.sleep(0)
        turn.cancel()
        await asyncio.wait([turn])
    for _ in range(10):
        await asyncio.sleep(0)
    assert shop.calls == []
    await picnic.cart(None)                     # and the pace goes on
    assert shop.calls == ["cart"]


async def test_the_same_read_at_once_is_one_request(picnic, shop, clock, own_pacer):
    """Two people ask at the same time: the second gets the first one's answer."""
    first, second = TurnBudget(), TurnBudget()
    answers = await asyncio.gather(
        picnic.cart(first), picnic.cart(second),
        picnic.search(first, "Milch"), picnic.search(second, "milch"),
    )
    assert answers[0] is answers[1] and answers[2] is answers[3]
    assert sorted(shop.calls) == ["cart", "search Milch"]
    assert own_pacer.search_count() == 1
    assert (first.picnic_reads, first.searches) == (1, 1)
    assert (second.picnic_reads, second.searches) == (0, 0)
    assert clock.sleeps == [GAP_S]              # between the two requests; the hits did not wait

    await asyncio.gather(picnic.deliveries(first), picnic.cart(first, fresh=True),
                         picnic.cart(second, fresh=True))
    assert shop.calls.count("cart") == 3        # fresh is fresh


async def test_a_waiting_reader_takes_over_from_a_stopped_one(picnic, shop, own_pacer):
    async with own_pacer.slot("groomer.search", self_paced=True):
        stopped = asyncio.create_task(picnic.cart(None))
        waiting = asyncio.create_task(picnic.cart(None))
        for _ in range(3):
            await asyncio.sleep(0)
        stopped.cancel()
        await asyncio.wait([stopped])
        assert shop.calls == []
    assert (await waiting)["items"] == []
    assert shop.calls == ["cart"]


async def test_other_reads_are_capped_per_turn(picnic, shop):
    budget = TurnBudget()
    for _ in range(MAX_PICNIC_READS_PER_TURN):
        await picnic.cart(budget, fresh=True)
    assert await _error(picnic.cart(budget, fresh=True)) == (
        "Budget für Picnic-Abfragen in dieser Antwort aufgebraucht."
    )
    assert len(shop.calls) == MAX_PICNIC_READS_PER_TURN
    await picnic.cart(None, fresh=True)         # the cart job has no turn


# ── What the other tools use ─────────────────────────────────────────


async def test_quantities_are_what_is_in_the_cart_and_on_its_way(picnic, shop, db):
    now = datetime.now(UTC)
    shop.cart_items = {"s100": 1}
    shop.deliver("open", "CURRENT", (now + timedelta(days=1)).isoformat())
    for delivery_id, age in [("booked", 1), ("fresh", 2), ("old", 30)]:
        at = (now - timedelta(hours=age)).isoformat()
        shop.deliver(delivery_id, "COMPLETED", at, arrived=at, lines=[_line("s1", "Milch", age, 100)])
    db.add(PicnicDeliveryImport(delivery_id="booked", item_count=1))
    await db.commit()

    budget = TurnBudget()
    assert await picnic.quantities(budget, db) == ({"s100": 1}, {"s100": 2, "s200": 1, "s1": 2})
    assert budget.picnic_reads == 4
    assert await picnic.quantities(budget, db) == ({"s100": 1}, {"s100": 2, "s200": 1, "s1": 2})
    assert budget.picnic_reads == 4


async def test_cached_orders_never_asks_picnic(ctx, picnic, shop, clock):
    shop.deliver("open", "CURRENT", "2026-12-23T18:00:00+01:00")
    shop.deliver("today", "COMPLETED", "2026-12-21T08:00:00+01:00")
    assert picnic.cached_orders() == []

    await get_orders(ctx, NoArgs())
    asked = list(shop.calls)

    (order,) = picnic.cached_orders()
    assert (order["delivery_id"], order["slot_start"]) == ("open", "2026-12-23T18:00+01:00")
    assert [(i["name"], i["quantity"]) for i in order["items"]][0] == ("Ja! Vollmilch 1 L", 2)
    clock.now += ORDERS_TTL_S + 1
    assert picnic.cached_orders() == []
    assert shop.calls == asked


async def test_add_product_takes_the_slot_then_the_restock_lock(shop, clock):
    locked = []

    async def sleep(seconds):
        locked.append(restock_lock.locked())
        await clock.sleep(seconds)

    async def add(picnic_id, count=1):
        locked.append(restock_lock.locked())
        return await FakePicnicClient.add_product(shop, picnic_id, count)

    shop.add_product = add
    picnic = AssistantPicnic(shop, pacer=PicnicPacer(clock=clock, sleep=sleep), clock=clock)

    assert (await picnic.cart(None))["items"] == []
    await picnic.add_product("s1", 2)

    assert locked == [False, True]              # free during the pause
    assert not restock_lock.locked()
    assert shop.added_products == [("s1", 2)]
    assert (await picnic.cart(None))["items"][0]["quantity"] == 2       # the kept cart was out of date


async def test_a_busy_cart_is_waited_for_only_briefly(picnic, shop, own_pacer, monkeypatch):
    """The household is waiting for its card."""
    lock = asyncio.Lock()
    monkeypatch.setattr(picnic_reads, "restock_lock", lock)
    monkeypatch.setattr(picnic_reads, "CART_LOCK_WAIT_S", 0.01)

    async with lock:
        with pytest.raises(CartBusy) as raised:
            await picnic.add_product("s1", 1)
    assert picnic_error_text(raised.value) == "Gerade wird der Korb gefüllt – gleich noch einmal."
    assert shop.added_products == []
    assert resting_for() == 0
    async with asyncio.timeout(1), own_pacer.slot("groomer.search", self_paced=True):
        pass

    await picnic.add_product("s1", 1)
    assert shop.added_products == [("s1", 1)]
    assert not lock.locked()


async def test_an_addition_lets_the_restock_through_that_has_the_lock(picnic, shop, own_pacer, monkeypatch):
    """The restock needs a slot for each request of its round. If the addition waited in
    the slot for the lock, both would wait for each other."""
    lock, round_goes_on = asyncio.Lock(), asyncio.Event()
    monkeypatch.setattr(picnic_reads, "restock_lock", lock)

    async def restock_round():
        async with lock:
            await round_goes_on.wait()
            for _ in range(3):
                async with own_pacer.slot("restock.add_product", self_paced=True):
                    shop.calls.append("restock")

    restocking = asyncio.create_task(restock_round())
    await asyncio.sleep(0)
    adding = asyncio.create_task(picnic.add_product("s1", 1))
    await asyncio.sleep(0.02)
    round_goes_on.set()
    async with asyncio.timeout(1):
        await asyncio.gather(restocking, adding)
    assert shop.calls == ["restock"] * 3
    assert shop.added_products == [("s1", 1)]
    assert not lock.locked()


@pytest.mark.parametrize("stopped", [True, False])
async def test_an_unanswered_addition_keeps_the_restock_waiting(picnic, shop, monkeypatch, stopped):
    """The restock knows no slots: with the lock free it would read the cart without the
    product and add it a second time."""
    lock, answer = asyncio.Lock(), asyncio.Event()

    async def slow_add(picnic_id, count):
        await answer.wait()

    monkeypatch.setattr(picnic_reads, "restock_lock", lock)
    monkeypatch.setattr(picnic_reads, "PICNIC_TIMEOUT_S", 5 if stopped else 0.01)
    monkeypatch.setattr(shop, "add_product", slow_add)
    adding = asyncio.create_task(picnic.add_product("s1", 1))
    await asyncio.sleep(0.03)
    if stopped:
        adding.cancel()
    await asyncio.wait([adding])
    assert adding.cancelled() is stopped
    assert lock.locked()

    answer.set()
    async with asyncio.timeout(1), lock:
        pass


async def test_a_refused_line_does_not_rest_but_an_outage_does(picnic, shop):
    async def refuse(picnic_id, count=1):
        raise PicnicAPIError("X", "Nicht lieferbar")

    shop.add_product, add = refuse, shop.add_product
    with pytest.raises(PicnicAPIError):
        await picnic.add_product("s1", 1)
    assert resting_for() == 0

    shop.add_product = add
    shop.raise_on_add = {"s2": "boom"}
    with pytest.raises(RuntimeError):
        await picnic.add_product("s2", 1)
    assert resting_for() > 0
    with pytest.raises(PicnicResting):
        await picnic.add_product("s1", 1)
    assert shop.added_products == []


def test_errors_become_german_sentences():
    assert picnic_error_text(PicnicNotConfigured()) == "Picnic ist im Add-on nicht eingerichtet."
    assert picnic_error_text(PicnicReauthRequired("2FA")) == NEW_LOGIN
    assert picnic_error_text(PicnicResting(61)) == (
        "Picnic macht gerade Pause (noch 2 min), weil eben etwas schiefging."
    )
    assert picnic_error_text(PicnicAPIError("X", "Nicht lieferbar")) == (
        "Picnic hat abgelehnt: Nicht lieferbar"
    )
    assert picnic_error_text(PicnicAPIError("NO_CART", "")) == "Picnic hat abgelehnt: NO_CART"
    assert picnic_error_text(RuntimeError("boom")) == "Picnic hat nicht geantwortet."


async def test_without_an_account_the_tools_say_so(ctx):
    without = replace(ctx, picnic=None)
    for call in (get_cart(without, NoArgs()), get_orders(without, NoArgs()),
                 get_delivery_history(without, HistoryArgs()),
                 search_picnic(without, SearchArgs(query="Reis"))):
        assert await _error(call) == "Picnic ist im Add-on nicht eingerichtet."


def test_the_facade_follows_the_shared_client(monkeypatch):
    monkeypatch.setattr(picnic_reads, "_assistant_picnic", None)
    monkeypatch.setattr(picnic_client_module, "_client_singleton", None)
    assert get_assistant_picnic() is None

    monkeypatch.setenv("PICNIC_MAIL", "test@example.com")
    monkeypatch.setenv("PICNIC_PASSWORD", "x")
    get_settings.cache_clear()
    picnic = get_assistant_picnic()
    assert picnic is get_assistant_picnic()
    assert picnic._client is picnic_client_module.get_picnic_client()


async def test_a_request_still_waiting_goes_to_the_new_client(picnic, shop, own_pacer):
    signed_in_again = Picnic()
    async with own_pacer.slot("groomer.search", self_paced=True):
        waiting = asyncio.create_task(picnic.deliveries(None))
        await asyncio.sleep(0.01)
        picnic.use(signed_in_again)
    await waiting
    assert (shop.calls, signed_in_again.calls) == ([], ["deliveries"])


async def test_the_old_client_running_out_of_time_starts_no_rest(picnic, shop, monkeypatch):
    """Somebody signed in again while the old client's request got no answer."""
    async def never():
        await asyncio.Event().wait()

    monkeypatch.setattr(picnic_reads, "PICNIC_TIMEOUT_S", 0.03)
    monkeypatch.setattr(picnic_reads, "PICNIC_DEAD_S", 0.01)
    monkeypatch.setattr(shop, "get_cart", never)
    reading = asyncio.create_task(picnic.cart(None))
    await asyncio.sleep(0.01)
    picnic.use(Picnic())
    with pytest.raises(TimeoutError):
        await reading
    assert resting_for() == 0
    async with asyncio.timeout(1):
        assert await picnic.deliveries(None) == []      # the new client is asked right away


async def test_only_a_finished_sign_in_ends_the_rest(monkeypatch, tmp_path, clock, own_pacer):
    monkeypatch.setattr(python_picnic_api2, "PicnicAPI", _FakePicnicAPI)
    monkeypatch.setattr(_FakePicnicAPI, "require_2fa", True)
    monkeypatch.setattr(picnic_reads, "_assistant_picnic", None)
    monkeypatch.setattr(picnic_client_module, "_client_singleton", None)
    monkeypatch.setenv("PICNIC_MAIL", "test@example.com")
    monkeypatch.setenv("PICNIC_PASSWORD", "x")
    monkeypatch.setenv("PICNIC_TOKEN_PATH", str(tmp_path / "token.json"))
    get_settings.cache_clear()
    picnic = get_assistant_picnic()             # an answer under way holds this one
    picnic._pacer = own_pacer                   # else the sign-in would wait for the request below
    old_client = picnic._client
    fails = asyncio.Event()

    async def fail_late():
        await fails.wait()
        raise PicnicReauthRequired("2FA login required")

    monkeypatch.setattr(old_client, "get_deliveries", fail_late)
    late = asyncio.create_task(picnic.deliveries(None))
    await asyncio.sleep(0.01)
    rest()

    session = PicnicLoginSession()
    assert await session.start() == "awaiting_2fa"
    await session.send_code("SMS")
    with pytest.raises(PicnicLoginInvalidCode):
        await session.verify("000000")
    assert get_assistant_picnic() is picnic
    assert resting_for() == PICNIC_REST_S       # signed in halfway is not signed in

    await session.verify("123456")
    assert get_assistant_picnic() is picnic
    assert resting_for() == 0
    assert picnic._client is picnic_client_module.get_picnic_client() is not old_client

    fails.set()                                 # the old client's last word changes nothing
    with pytest.raises(PicnicReauthRequired):
        await late
    assert resting_for() == 0


# ── What the assistant must never do ─────────────────────────────────


async def test_picnic_tools_never_touch_slot_checkout_or_payment(ctx, shop):
    shop.deliver("open", "CURRENT", "2026-12-23T18:00:00+01:00")
    shop.deliver("today", "COMPLETED", "2026-12-21T08:00:00+01:00")

    await get_cart(ctx, NoArgs())
    await get_orders(ctx, NoArgs())
    await get_delivery_history(ctx, HistoryArgs())
    await search_picnic(ctx, SearchArgs(query="Milch"))

    assert shop.set_slot_calls == shop.checkout_start_calls == shop.initiate_payment_calls == []
    assert shop.added_products == shop.removed_products == []


def test_assistant_code_names_no_order_or_login_call():
    forbidden = ("checkout", "set_delivery_slot", "initiate_payment", "place_order", ".login(",
                 "picnic_email", "picnic_password")
    sources = sorted(Path(assistant.__file__).parent.rglob("*.py"))
    assert {"picnic_reads.py", "query.py"} <= {path.name for path in sources}
    for path in sources:
        source = path.read_text(encoding="utf-8")
        assert [word for word in forbidden if word in source] == [], path.name


def test_every_test_starts_without_a_rest():
    """conftest forgets the rest: this one would last for the tests after it."""
    assert resting_for() == 0
    rest()
    assert resting_for() > 0
