"""The household's stock over the ass3 link: scanning in and out, each act
booked exactly once, the restock check that follows a scan-out, and changing
items, places and rules without undoing what somebody else has just changed.

The link itself (poll, expiry, whitelist) is covered in test_ass3_link.py.
"""

import asyncio
import logging
import time
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import event, select
from sqlalchemy.exc import DBAPIError

from app.models.inventory import InventoryItem, StorageLocation
from app.models.link import LinkOperation
from app.models.log import InventoryLog
from app.models.picnic import PicnicEanLink, PicnicProduct
from app.models.tracked_product import TrackedProduct
from app.schemas.picnic import ImportDecision
from app.services import ass3_link, ass3_vorrat, inventory_ops, plan_ops, restock, restock_queue
from app.services.ass3_link import Ass3Link
from app.services.cart_claim import CartBusy, claim_cart
from app.services.groomer import runner
from app.services.groomer.inventory_prompt import CATEGORIES
from app.services.inventory_ops import item_for_update, scan_out_one
from app.services.link_base import Op, RowId
from app.services.picnic.catalog import picnic_image_url
from app.services.picnic.client import PicnicAPIError, PicnicReauthRequired
from app.services.picnic.ean_links import rule_stock
from app.services.picnic.import_flow import commit_import_decisions
from tests.conftest import TestingSessionLocal
from tests.fixtures.picnic.fake_client import FakePicnicClient
from tests.test_ass3_link import Ass3Stub, _cmd, _row, _seed_milk, _settings

OP = "0b5c1b0e-7d0c-4d5e-9d5b-2f6f3a1c9e77"
OTHER_OP = "5E8E6B1C-19C8-4D0B-8C55-0D5A51F0A1B2"
NEW = "4000000000001"


class Lookup:
    """Plays the barcode databases: one answer, and which barcodes were asked."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.answer = {"name": "Hafermilch", "category": "Getränke", "image_url": "https://off.test/h.jpg"}

    async def __call__(self, barcode: str) -> dict:
        self.asked.append(barcode)
        return dict(self.answer)


@pytest.fixture
def fake_picnic() -> FakePicnicClient:
    return FakePicnicClient()


@pytest.fixture
def stub() -> Ass3Stub:
    return Ass3Stub()


@pytest.fixture
def lookup() -> Lookup:
    return Lookup()


@pytest.fixture
async def stock_link(stub, fake_picnic, lookup, monkeypatch):
    for name in ("RESTOCK_SETTLE_S", "RESTOCK_PAUSE_S", "RESTOCK_BUSY_PAUSE_S"):
        monkeypatch.setattr(restock_queue, name, 0)
    link = Ass3Link(
        _settings(),
        session_factory=TestingSessionLocal,
        picnic_factory=lambda: fake_picnic,
        transport=httpx.MockTransport(stub.handler),
        lookup=lookup,
    )
    yield link
    await link.aclose()


@pytest.fixture(autouse=True)
def no_cached_cart():
    plan_ops.forget_live_cart()
    yield
    plan_ops.forget_live_cart()


@pytest.fixture(autouse=True)
def wakes(monkeypatch) -> list[str]:
    """Why the groomer was asked for a run, in order; nothing here reaches it."""
    reasons: list[str] = []
    monkeypatch.setattr(runner, "request_run", lambda reason="": reasons.append(reason))
    return reasons


async def _data(link: Ass3Link, action: str, args: dict) -> dict:
    result = await link.execute(_cmd(action, args))
    assert result["ok"], result
    return result["data"]


async def _error(link: Ass3Link, action: str, args: dict) -> str:
    result = await link.execute(_cmd(action, args))
    assert not result["ok"], result
    return result["error"]


async def _add(*rows) -> None:
    async with TestingSessionLocal() as db:
        db.add_all(rows)
        await db.commit()


async def _logs() -> list[tuple]:
    async with TestingSessionLocal() as db:
        logs = (await db.execute(select(InventoryLog).order_by(InventoryLog.id))).scalars().all()
    return [(e.action, e.details, e.quantity_before, e.quantity_after) for e in logs]


async def _operations() -> dict[str, dict]:
    async with TestingSessionLocal() as db:
        return {o.op: o.result for o in (await db.execute(select(LinkOperation))).scalars()}


def _in(barcode: str = "b1", count: int = 1, location_id: int | None = None, op: str = OP) -> dict:
    return {"barcode": barcode, "count": count, "location_id": location_id, "op": op}


def _out(barcode: str = "b1", count: int = 1, op: str = OP) -> dict:
    return {"barcode": barcode, "count": count, "op": op}


# ── Scanning in ──


async def test_scan_in_adds_and_keeps_the_place(stock_link, lookup, wakes):
    await _add(StorageLocation(id=1, name="Keller"), StorageLocation(id=2, name="Küche"))
    await _add(
        InventoryItem(
            barcode="b1", name="Milch", quantity=3, category="Milchprodukte", storage_location_id=1,
            image_url="https://off.test/m.jpg",
        ),
        PicnicProduct(picnic_id="s100", ean="b1", name="Ja! Vollmilch 1 L", image_id="img-100"),
    )

    data = await _data(stock_link, "scan_in", _in(count=2, location_id=2))

    assert data == {
        "item": {
            "barcode": "b1", "name": "Milch", "quantity": 5, "category": "Milchprodukte",
            "location_id": 1, "location": "Keller", "expiration_date": None,
            "image_url": picnic_image_url("img-100"),  # Picnic's wins, as in the snapshot
            "pinned": False, "own": False,
        },
        "added": 2, "created": False, "replayed": False,
    }
    row = await _row("b1")
    assert (row.quantity, row.storage_location_id) == (5, 1)
    assert await _logs() == [("scan-in", "qty → 5", 3, 5)]
    assert (lookup.asked, wakes) == ([], [])


async def test_scan_in_of_something_new_looks_it_up(stock_link, lookup, wakes):
    await _add(StorageLocation(id=7, name="Keller"))

    data = await _data(stock_link, "scan_in", _in(NEW, count=3, location_id=7))

    assert data == {
        "item": {
            "barcode": NEW, "name": "Hafermilch", "quantity": 3, "category": "Getränke",
            "location_id": 7, "location": "Keller", "expiration_date": None,
            "image_url": "https://off.test/h.jpg", "pinned": False, "own": False,
        },
        "added": 3, "created": True, "replayed": False,
    }
    row = await _row(NEW)
    assert (row.name, row.quantity, row.storage_location_id) == ("Hafermilch", 3, 7)
    assert await _logs() == [("scan-in", "new item", 0, 3)]
    assert (lookup.asked, wakes) == ([NEW], ["barcode"])


async def test_scan_in_does_not_need_a_place(stock_link):
    data = await _data(stock_link, "scan_in", {"barcode": NEW, "count": 1, "op": OP})
    assert (data["item"]["location_id"], data["item"]["location"]) == (None, None)


async def test_scan_in_of_an_own_product(stock_link, lookup):
    await _add(InventoryItem(barcode="EIGEN-1", name="Marmelade", quantity=0, is_pinned=True))
    data = await _data(stock_link, "scan_in", _in("EIGEN-1"))
    assert (data["item"]["quantity"], data["item"]["own"], data["item"]["pinned"]) == (1, True, True)
    assert lookup.asked == []


async def test_a_slow_lookup_is_cut_and_named_later(stock_link, monkeypatch, wakes):
    async def slow(barcode: str) -> dict:
        await asyncio.sleep(30)
        raise AssertionError("not cut")

    monkeypatch.setattr(ass3_vorrat, "LOOKUP_LIMIT_S", 0.01)
    monkeypatch.setattr(stock_link, "_lookup", slow)

    data = await _data(stock_link, "scan_in", _in(NEW))

    assert (data["item"]["name"], data["item"]["quantity"]) == ("Unbekanntes Produkt", 1)
    assert wakes == ["barcode"]  # the groomer names it


async def test_a_broken_lookup_does_not_stop_the_scan(stock_link, monkeypatch):
    async def broken(barcode: str) -> dict:
        raise ValueError("an HTML page instead of JSON")

    monkeypatch.setattr(stock_link, "_lookup", broken)
    assert (await _data(stock_link, "scan_in", _in(NEW)))["item"]["name"] == "Unbekanntes Produkt"


async def test_scan_in_unknown_place_and_unknown_own_code(stock_link, lookup, wakes):
    assert await _error(stock_link, "scan_in", _in(NEW, location_id=99)) == "location_not_found"
    assert await _error(stock_link, "scan_in", _in("EIGEN-DEADBEEF0000")) == "unknown_custom_product"

    assert (await _row(NEW), await _row("EIGEN-DEADBEEF0000")) == (None, None)
    assert (await _logs(), await _operations(), lookup.asked, wakes) == ([], {}, [], [])


@pytest.mark.parametrize(
    "action,args",
    [
        ("scan_in", {"barcode": NEW, "count": 1}),  # nothing would stop it from booking twice
        ("scan_in", {"barcode": NEW, "count": 1, "op": None}),
        ("scan_in", _in(NEW, count=21)),
        ("scan_in", _in(NEW, count=0)),
        ("scan_in", _in(NEW, location_id=0)),
        ("scan_in", _in(NEW, op="kurz")),
        ("scan_out", _out(op="kurz")),
    ],
)
async def test_bad_scans_are_refused(stock_link, action, args):
    await _seed_milk(3)
    assert await _error(stock_link, action, args) == "bad_args"
    assert (await _row(NEW), await _logs()) == (None, [])


async def test_a_row_below_zero_counts_as_empty(stock_link):
    """The page's scan-out used to count an empty, kept row down to -1."""
    await _seed_milk(-1)

    data = await _data(stock_link, "scan_out", _out())
    assert (data["quantity"], data["removed"]) == (0, 0)
    assert ((await _row("b1")).quantity, await _logs()) == (0, [])

    async with TestingSessionLocal() as db:
        (await db.scalar(select(InventoryItem))).quantity = -1
        await db.commit()
    data = await _data(stock_link, "scan_in", _in(count=2, op=OTHER_OP))
    assert (data["item"]["quantity"], data["added"]) == (2, 2)
    assert ((await _row("b1")).quantity, await _logs()) == (2, [("scan-in", "qty → 2", 0, 2)])


# ── Once per op ──


async def test_the_same_op_books_once(stock_link, wakes):
    await _seed_milk(3, tracked=False)

    first = await _data(stock_link, "scan_in", _in(count=2))
    again = await _data(stock_link, "scan_in", _in(count=2))
    assert (first["replayed"], again) == (False, first | {"replayed": True})
    assert (await _row("b1")).quantity == 5

    first = await _data(stock_link, "scan_out", _out(count=1, op=OTHER_OP))
    again = await _data(stock_link, "scan_out", _out(count=1, op=OTHER_OP))
    assert first == {
        "barcode": "b1", "name": "Milch", "quantity": 4, "removed": 1, "deleted": False, "replayed": False,
    }
    assert again == first | {"replayed": True}
    assert (await _row("b1")).quantity == 4
    assert [entry[0] for entry in await _logs()] == ["scan-in", "scan-out"]


async def test_a_new_product_is_reported_to_the_groomer_once(stock_link, wakes):
    for _ in range(2):
        assert (await _data(stock_link, "scan_in", _in(NEW)))["created"] is True
    assert wakes == ["barcode"]


async def test_scan_out_replay_after_the_row_is_gone(stock_link):
    await _seed_milk(1, tracked=False)

    first = await _data(stock_link, "scan_out", _out())
    assert (first["removed"], first["deleted"], first["quantity"]) == (1, True, 0)
    assert await _row("b1") is None

    assert await _data(stock_link, "scan_out", _out()) == first | {"replayed": True}
    assert await _error(stock_link, "scan_out", _out(op=OTHER_OP)) == "not_found"


async def test_an_op_belongs_to_its_action(stock_link):
    await _seed_milk(3)
    await _data(stock_link, "scan_in", _in())
    assert await _error(stock_link, "scan_out", _out()) == "bad_args"
    assert (await _row("b1")).quantity == 4


async def test_an_op_belongs_to_its_barcode(stock_link):
    """An app that uses an op twice must not be told the other product's answer."""
    await _seed_milk(3)
    await _add(InventoryItem(barcode="b2", name="Brot", quantity=3))
    await _data(stock_link, "scan_in", _in())
    await _data(stock_link, "scan_out", _out(op=OTHER_OP))

    assert await _error(stock_link, "scan_in", _in("b2")) == "bad_args"
    assert await _error(stock_link, "scan_out", _out("b2", op=OTHER_OP)) == "bad_args"

    assert ((await _row("b1")).quantity, (await _row("b2")).quantity) == (3, 3)
    assert len(await _logs()) == 2
    # Another count is the same act: its answer says what was booked.
    assert (await _data(stock_link, "scan_in", _in(count=2)))["added"] == 1


async def test_a_crash_before_the_commit_stores_neither(stock_link, monkeypatch):
    await _seed_milk(3)

    async def crash(*_args) -> None:
        raise RuntimeError("the power went")

    with monkeypatch.context() as patched:
        patched.setattr(ass3_vorrat, "keep_operation", crash)
        assert await _error(stock_link, "scan_in", _in()) == "internal_error"
        assert await _error(stock_link, "scan_out", _out()) == "internal_error"
    assert (await _row("b1")).quantity == 3
    assert (await _logs(), await _operations()) == ([], {})

    # So the same op still does its work.
    assert (await _data(stock_link, "scan_in", _in()))["replayed"] is False
    assert (await _row("b1")).quantity == 4


async def test_scan_out_without_op_still_works(stock_link):
    await _seed_milk(3)
    for left in (2, 1):
        data = await _data(stock_link, "scan_out", {"barcode": "b1", "count": 1})
        assert (data["quantity"], data["replayed"]) == (left, False)
    assert await _operations() == {}


@pytest.mark.parametrize(
    "stock,action,args,left,entries",
    [
        (3, "scan_in", _in(count=2), 5, 1),
        (None, "scan_in", _in(count=2), 2, 1),
        (3, "scan_out", _out(count=2), 1, 2),
        (1, "scan_out", _out(), None, 1),  # the other one took the last: nothing to find
    ],
)
async def test_two_deliveries_at_the_same_time_book_once(
    stock_link, monkeypatch, wakes, stock, action, args, left, entries
):
    """Both look for the op before either has stored it. The key lets one
    commit; the other books nothing and has the same answer."""
    if stock is not None:
        await _seed_milk(stock, tracked=False)
    look = ass3_vorrat.known_operation
    others: list[dict | None] = []

    async def overtaken(*look_for):
        known = await look(*look_for)
        if not others:  # the first look; the other delivery comes through here as well
            others.append(None)
            others[0] = await stock_link.execute(_cmd(action, args, cmd_id="c2"))
        return known

    monkeypatch.setattr(ass3_vorrat, "known_operation", overtaken)

    data = await _data(stock_link, action, args)

    assert others[0]["data"]["replayed"] is False
    assert data == others[0]["data"] | {"replayed": True}
    row = await _row("b1")
    assert (row.quantity if row else None) == left
    assert len(await _logs()) == entries
    assert list(await _operations()) == [OP]
    assert len(wakes) == (1 if stock is None else 0)


async def test_a_product_the_scanner_adds_meanwhile_is_not_lost(stock_link, monkeypatch, lookup, wakes):
    """While the name is looked up, the scanner books the same new product."""
    async def slow(barcode: str) -> dict:
        if not lookup.asked:
            await _add(InventoryItem(barcode=barcode, name="Vom Scanner", quantity=1))
        return await lookup(barcode)

    monkeypatch.setattr(stock_link, "_lookup", slow)

    data = await _data(stock_link, "scan_in", _in(NEW, count=2))

    assert (data["item"]["name"], data["item"]["quantity"], data["created"]) == ("Vom Scanner", 3, False)
    assert (await _row(NEW)).quantity == 3
    assert (await _logs(), wakes) == ([("scan-in", "qty → 3", 1, 3)], [])


async def test_old_operations_are_cleaned_up(stock_link):
    now = datetime.now(UTC).replace(tzinfo=None)
    await _add(
        LinkOperation(op="acht-tage-alt", action="scan_in", result={}, created_at=now - timedelta(days=8)),
        LinkOperation(op="sechs-tage-alt", action="scan_in", result={}, created_at=now - timedelta(days=6)),
    )
    await _data(stock_link, "scan_in", _in(NEW))
    assert set(await _operations()) == {"sechs-tage-alt", OP}


def test_ids_and_ops_are_bounded():
    row_id, op = TypeAdapter(RowId), TypeAdapter(Op)
    assert row_id.validate_python(2**31 - 1) == 2147483647
    for value in (OP, OTHER_OP, "12345678", "x" * 64):
        assert op.validate_python(value) == value
    for adapter, value in (
        (row_id, 0), (row_id, 2**31),
        (op, "x"), (op, "x" * 65), (op, "a b c d e"), (op, OP + "\n"), (op, "ümläutüü"),
    ):
        with pytest.raises(ValidationError):
            adapter.validate_python(value)


# ── Restocking after a scan-out ──


async def _seed_bread() -> None:
    await _add(
        InventoryItem(barcode="b2", name="Brot", quantity=1),
        TrackedProduct(barcode="b2", picnic_id="s200", name="Brot", min_quantity=1, target_quantity=2),
    )


def _hold_cart(picnic: FakePicnicClient) -> tuple[asyncio.Event, list[str]]:
    """Picnic takes its time over the cart until the event is set; what it was asked."""
    release, asked = asyncio.Event(), []
    get_cart = picnic.get_cart

    async def slow():
        asked.append("cart")
        await release.wait()
        return await get_cart()

    picnic.get_cart = slow
    return release, asked


async def _until(condition) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


async def test_scan_out_answers_before_picnic_is_asked(stock_link, stub, fake_picnic):
    await _seed_milk(3)  # rule: min 2, target 5
    release, asked = _hold_cart(fake_picnic)

    data = await _data(stock_link, "scan_out", _out(count=2))
    assert (data["quantity"], fake_picnic.added_products) == (1, [])
    await _until(lambda: asked)
    assert (await _row("b1")).quantity == 1  # booked, whatever Picnic does

    release.set()
    await stock_link.restock_idle()
    assert fake_picnic.added_products == [("s100", 4)]
    assert (await _logs())[-1] == ("restock_auto", "qty→1, cart delta=4", None, 1)
    # The apps see the new cart right away.
    [snapshot] = stub.snapshots
    assert [(i["picnic_id"], i["count"]) for i in snapshot["cart"]["items"]] == [("s100", 4)]


async def test_quick_scans_make_one_restock_round(stock_link, fake_picnic, monkeypatch):
    monkeypatch.setattr(restock_queue, "RESTOCK_SETTLE_S", 0.5)
    await _seed_milk(4)
    monkeypatch.setattr(stock_link, "_push_quietly", _no_push)
    release, asked = _hold_cart(fake_picnic)
    release.set()

    for op in ("scan-out-1", "scan-out-2", "scan-out-3"):
        await _data(stock_link, "scan_out", _out(op=op))
    assert asked == []
    await stock_link.restock_idle()

    assert (asked, fake_picnic.added_products) == (["cart"], [("s100", 4)])


async def _no_push(*, picnic: bool) -> None:
    pass


async def test_enough_at_home_costs_no_picnic_request(stock_link, stub, fake_picnic, monkeypatch):
    await _seed_milk(5)
    await _add(InventoryItem(barcode="b3", name="Ohne Regel", quantity=2))
    _, asked = _hold_cart(fake_picnic)

    await _data(stock_link, "scan_out", _out(count=3))
    await _data(stock_link, "scan_out", _out("b3", op=OTHER_OP))
    await stock_link.restock_idle()

    assert (asked, len(stock_link._picnic_commands), stub.snapshots) == ([], 0, [])


async def test_what_is_scanned_during_a_restock_round_is_not_lost(stock_link, fake_picnic):
    await _seed_milk(2)
    await _seed_bread()
    release, asked = _hold_cart(fake_picnic)

    await _data(stock_link, "scan_out", _out())
    await _until(lambda: asked)
    await _data(stock_link, "scan_out", _out("b2", op=OTHER_OP))
    release.set()
    await stock_link.restock_idle()

    assert fake_picnic.added_products == [("s100", 4), ("s200", 2)]


async def test_restock_afterwards_respects_the_window(stock_link, fake_picnic, monkeypatch, caplog):
    monkeypatch.setattr(ass3_link, "PICNIC_COMMANDS_PER_WINDOW", 0)
    await _seed_milk(2)

    with caplog.at_level(logging.INFO, logger="ass3_link.restock"):
        assert (await _data(stock_link, "scan_out", _out()))["removed"] == 1
        await stock_link.restock_idle()

    assert fake_picnic.added_products == []
    assert "rate_limited" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_scan_out_without_picnic(stub, fake_picnic, monkeypatch):
    monkeypatch.setattr(restock_queue, "RESTOCK_SETTLE_S", 0)
    link = Ass3Link(
        _settings(picnic=False),
        session_factory=TestingSessionLocal,
        picnic_factory=lambda: fake_picnic,
        transport=httpx.MockTransport(stub.handler),
    )
    await _seed_milk(2)
    assert (await _data(link, "scan_out", _out()))["quantity"] == 1
    await link.restock_idle()
    await link.aclose()
    assert fake_picnic.added_products == []


@pytest.mark.parametrize("use", ["fill", "checkout"])
async def test_restock_waits_while_the_cart_is_filled_or_ordered(stock_link, fake_picnic, monkeypatch, use):
    monkeypatch.setattr(restock_queue, "RESTOCK_BUSY_PAUSE_S", 0.01)
    await _seed_milk(2)
    release, asked = _hold_cart(fake_picnic)
    release.set()

    with claim_cart(use):
        await _data(stock_link, "scan_out", _out())
        await asyncio.sleep(0.1)
        assert (asked, len(stock_link._picnic_commands)) == ([], 0)
        await _data(stock_link, "scan_out", _out(op=OTHER_OP))  # goes on meanwhile
    await stock_link.restock_idle()

    assert fake_picnic.cart_items == {"s100": 5}  # both of them, in one round or two


async def test_restock_gives_up_on_a_cart_that_stays_taken(stock_link, fake_picnic, caplog):
    """Then the reconcile does it. The next scan-out starts afresh."""
    await _seed_milk(2)
    with claim_cart("checkout"), caplog.at_level(logging.INFO, logger="ass3_link.restock"):
        await _data(stock_link, "scan_out", _out())
        await stock_link.restock_idle()
    assert (fake_picnic.added_products, stock_link._restock._due) == ([], {})
    assert "busy" in caplog.text

    await _data(stock_link, "scan_out", _out(op=OTHER_OP))
    await stock_link.restock_idle()
    assert fake_picnic.added_products == [("s100", 5)]


async def test_nobody_fills_or_orders_the_cart_during_a_top_up(stock_link, fake_picnic):
    await _seed_milk(2)
    add, refused = fake_picnic.add_product, []

    async def add_product(picnic_id, count=1):
        with pytest.raises(CartBusy) as busy:
            claim_cart("checkout")
        refused.append(str(busy.value))
        return await add(picnic_id, count)

    fake_picnic.add_product = add_product
    await _data(stock_link, "scan_out", _out())
    await stock_link.restock_idle()

    assert refused == ["Gerade wird der Korb gefüllt – gleich noch einmal."]
    claim_cart("fill").release()  # and it has let go of it


async def test_an_error_does_not_end_restocking_for_good(stock_link, fake_picnic, monkeypatch):
    await _seed_milk(2)
    await _seed_bread()
    shortage = restock.shortage

    async def crashes_on_milk(db, barcode):
        if barcode == "b1":
            raise RuntimeError("database gone")
        return await shortage(db, barcode)

    with monkeypatch.context() as patched:
        patched.setattr(restock, "shortage", crashes_on_milk)
        await _data(stock_link, "scan_out", _out())
        await _data(stock_link, "scan_out", _out("b2", op=OTHER_OP))
        await stock_link.restock_idle()
    assert fake_picnic.added_products == [("s200", 2)]

    await _data(stock_link, "scan_out", _out(op="noch-einmal"))
    await stock_link.restock_idle()
    assert fake_picnic.added_products == [("s200", 2), ("s100", 5)]


async def test_the_pause_holds_between_two_rounds(stock_link, fake_picnic, monkeypatch):
    """Brot is noted while the milk is being checked, so it is a round of its own."""
    monkeypatch.setattr(restock_queue, "RESTOCK_PAUSE_S", 0.3)
    await _seed_milk(2)
    await _seed_bread()
    release, asked = _hold_cart(fake_picnic)
    get_cart, add, times = fake_picnic.get_cart, fake_picnic.add_product, []

    async def timed_cart():
        times.append(("cart", time.monotonic()))
        return await get_cart()

    async def timed_add(picnic_id, count=1):
        times.append(("add", time.monotonic()))
        return await add(picnic_id, count)

    fake_picnic.get_cart, fake_picnic.add_product = timed_cart, timed_add
    monkeypatch.setattr(stock_link, "_push_quietly", _no_push)

    await _data(stock_link, "scan_out", _out())
    await _until(lambda: asked)
    await _data(stock_link, "scan_out", _out("b2", op=OTHER_OP))
    release.set()
    await stock_link.restock_idle()

    assert [what for what, _ in times] == ["cart", "add", "cart", "add"]
    assert times[2][1] - times[1][1] >= 0.3


async def test_only_asking_picnic_costs_a_pause(stock_link, fake_picnic, monkeypatch):
    """A backup notes every item of the household, most of them not short."""
    monkeypatch.setattr(restock_queue, "RESTOCK_PAUSE_S", 60)
    await _seed_milk(2)
    async with asyncio.timeout(5):
        for barcode in (*(f"ohne-regel-{n}" for n in range(20)), "b1"):
            stock_link._restock_later(barcode)
        await stock_link.restock_idle()
        assert fake_picnic.added_products == []
        await _data(stock_link, "scan_out", _out())
        await stock_link.restock_idle()
    assert fake_picnic.added_products == [("s100", 4)]


async def test_a_top_up_waits_for_the_reconcile_without_the_cart(stock_link, fake_picnic, monkeypatch):
    """A reconcile holds the lock for its whole run. Meanwhile a checkout is
    let through, and what comes in is not bought as well."""
    monkeypatch.setattr(restock_queue, "RESTOCK_BUSY_PAUSE_S", 0.01)
    await _seed_milk(2)
    async with restock.restock_lock:
        await _data(stock_link, "scan_out", _out())
        await asyncio.sleep(0.1)
        claim_cart("checkout").release()
        assert len(stock_link._picnic_commands) == 0
        await _data(stock_link, "scan_in", _in(count=4, op=OTHER_OP))
        async with asyncio.timeout(5):
            await stock_link.restock_idle()  # nothing is short any more
    assert fake_picnic.added_products == []


async def _eight_short(link: Ass3Link) -> None:
    """Eight products noted for one round, all of them short."""
    for n in range(8):
        await _add(
            InventoryItem(barcode=f"p{n}", name=f"Produkt {n}", quantity=0),
            TrackedProduct(
                barcode=f"p{n}", picnic_id=f"s{n}", name=f"Produkt {n}", min_quantity=1, target_quantity=2
            ),
        )
    for n in range(8):
        link._restock_later(f"p{n}")


@pytest.mark.parametrize("failure", [
    RuntimeError("no answer"), PicnicAPIError("FORBIDDEN", "", status_code=403),
])
@pytest.mark.parametrize("at", ["get_cart", "add_product"])
async def test_a_blocked_picnic_is_asked_once(stock_link, fake_picnic, caplog, at, failure):
    asked = []

    async def refuses(*args, **kwargs):
        asked.append(args)
        raise failure

    setattr(fake_picnic, at, refuses)
    with caplog.at_level(logging.INFO, logger="ass3_link.restock"):
        await _eight_short(stock_link)
        await stock_link.restock_idle()

    assert (len(asked), len(stock_link._picnic_commands)) == (1, 1)
    assert stock_link._restock._due == {}
    assert "left to the next reconcile" in caplog.text


async def test_a_refused_product_does_not_stop_the_others(stock_link, fake_picnic):
    add = fake_picnic.add_product

    async def add_product(picnic_id, count=1):
        if picnic_id == "s0":
            raise PicnicAPIError("PRODUCT_NOT_AVAILABLE", "Nicht verfügbar", status_code=400)
        return await add(picnic_id, count)

    fake_picnic.add_product = add_product
    await _eight_short(stock_link)
    await stock_link.restock_idle()
    assert fake_picnic.added_products == [(f"s{n}", 2) for n in range(1, 8)]


async def test_what_the_queue_says_shows_in_the_addon_log(stock_link, caplog, monkeypatch):
    """Only the link's logger has a handler there, see ass3_link.ensure_log_output."""
    shown = logging.getLogger("ass3_link")
    monkeypatch.setattr(shown, "propagate", False)
    monkeypatch.setattr(shown, "handlers", [caplog.handler])
    monkeypatch.setattr(shown, "level", logging.INFO)
    monkeypatch.setattr(ass3_link, "PICNIC_COMMANDS_PER_WINDOW", 0)
    logging.getLogger("ass3_link.restock").manager._clear_cache()
    await _seed_milk(2)
    await _data(stock_link, "scan_out", _out())
    await stock_link.restock_idle()
    assert "restock left to the next reconcile: rate_limited" in caplog.text


async def test_closing_the_link_ends_a_restock(stock_link, fake_picnic):
    await _seed_milk(2)
    _, asked = _hold_cart(fake_picnic)
    await _data(stock_link, "scan_out", _out())
    await _until(lambda: asked)

    await stock_link.aclose()

    assert stock_link._restock._task.cancelled()
    claim_cart("fill").release()


async def test_a_shortage_counts_every_pack_of_the_product():
    await _seed_milk(1)  # rule: min 2
    await _add(
        InventoryItem(barcode="b9", name="Milch, andere Packung", quantity=1),
        PicnicEanLink(ean="b9", picnic_id="s100"),
    )
    async with TestingSessionLocal() as db:
        assert await restock.shortage(db, "b1") is None
        (await inventory_ops.item_for_update(db, "b1")).quantity = 0
        for barcode in ("b1", "b9"):  # b9 through the link
            rule, current = await restock.shortage(db, barcode)
            assert (rule.barcode, current) == ("b1", 1)
        assert await restock.shortage(db, "unbekannt") is None


# ── One item: looking at it, changing it ──


async def _places(*names: str) -> None:
    await _add(*(StorageLocation(id=n, name=name) for n, name in enumerate(names, start=1)))


async def _seed_yoghurt(**changes) -> None:
    await _add(InventoryItem(**{
        "barcode": "b1", "name": "Joghurt", "quantity": 2, "category": "Unbekannt", "storage_location_id": 1,
    } | changes))


def _set(changes: dict, seen: dict, barcode: str = "b1") -> dict:
    return {"barcode": barcode, "changes": changes, "seen": seen}


async def test_item_get_has_rule_places_and_categories(stock_link):
    await _places("Kühlschrank", "Keller")
    await _add(
        InventoryItem(
            barcode="b1", name="Milch", quantity=1, category="Milchprodukte & Eier", storage_location_id=1,
            image_url="https://off.test/m.jpg", expiration_date=date(2026, 12, 27), is_pinned=True,
        ),
        PicnicProduct(picnic_id="s100", ean="b1", name="Ja! Vollmilch 1 L", image_id="img-100"),
        TrackedProduct(barcode="b1", picnic_id="s100", name="Vollmilch", min_quantity=2, target_quantity=5),
    )

    data = await _data(stock_link, "item_get", {"barcode": "b1"})

    assert data == {
        "item": {
            "barcode": "b1", "name": "Milch", "quantity": 1, "category": "Milchprodukte & Eier",
            "location_id": 1, "location": "Kühlschrank", "expiration_date": "2026-12-27",
            "image_url": picnic_image_url("img-100"), "pinned": True, "own": False,
        },
        "rule": {
            "barcode": "b1", "name": "Vollmilch", "min_quantity": 2, "target_quantity": 5,
            "current": 1, "picnic_id": "s100",
        },
        "locations": [{"id": 2, "name": "Keller"}, {"id": 1, "name": "Kühlschrank"}],
        "categories": list(CATEGORIES),
    }
    assert (len(data["categories"]), data["categories"][0]) == (18, "Obst & Gemüse")


async def test_item_get_without_rule_or_item(stock_link):
    await _add(InventoryItem(barcode="EIGEN-1", name="Marmelade", quantity=1))
    data = await _data(stock_link, "item_get", {"barcode": "EIGEN-1"})
    assert (data["rule"], data["locations"], data["item"]["own"]) == (None, [], True)
    assert await _error(stock_link, "item_get", {"barcode": "b1"}) == "not_found"


async def test_item_get_finds_the_rule_of_another_barcode(stock_link):
    """Every pack of the product counts, and a row below 0 as an empty one."""
    await _add(
        InventoryItem(barcode="b1", name="Milch", quantity=-1),
        InventoryItem(barcode="b2", name="Milch, andere Packung", quantity=3),
        PicnicEanLink(ean="b1", picnic_id="s100"),
        PicnicEanLink(ean="b2", picnic_id="s100"),
        TrackedProduct(barcode="picnic:s100", picnic_id="s100", name="Milch", min_quantity=2, target_quantity=5),
    )
    data = await _data(stock_link, "item_get", {"barcode": "b1"})
    assert (data["rule"]["barcode"], data["rule"]["current"]) == ("picnic:s100", 3)
    assert data["item"]["quantity"] == 0


async def test_rule_stock_is_one_query():
    """The snapshot asks it for every rule."""
    await _add(
        InventoryItem(barcode="b1", name="Milch", quantity=2),
        InventoryItem(barcode="b2", name="Milch, andere Packung", quantity=3),
        InventoryItem(barcode="b3", name="Milch, dritte Packung", quantity=-1),
        InventoryItem(barcode="b4", name="Brot", quantity=9),
        *(PicnicEanLink(ean=ean, picnic_id="s100") for ean in ("b2", "b3")),
    )
    milk = TrackedProduct(barcode="b1", picnic_id="s100", name="Milch", min_quantity=2, target_quantity=5)
    gone = TrackedProduct(barcode="b9", picnic_id="s900", name="Senf", min_quantity=1, target_quantity=1)
    asked = []
    async with TestingSessionLocal() as db:
        connection = (await db.connection()).sync_connection
        event.listen(connection, "before_cursor_execute", lambda *about: asked.append(about[2]))
        assert (await rule_stock(db, milk), await rule_stock(db, gone)) == (5, 0)
    assert len(asked) == 2


async def test_item_update_changes_only_what_was_sent(stock_link):
    await _places("Keller")
    await _seed_yoghurt(expiration_date=date(2026, 12, 27))
    await _add(TrackedProduct(barcode="b1", picnic_id="s1", name="Joghurt", min_quantity=1, target_quantity=2))

    data = await _data(stock_link, "item_update", _set(
        {"category": "Milchprodukte & Eier", "name": " Skyr "}, {"category": "Unbekannt", "name": "Joghurt"},
    ))

    assert data["changed"] is True
    assert (data["item"]["name"], data["item"]["category"]) == ("Skyr", "Milchprodukte & Eier")
    assert (data["item"]["location"], data["item"]["expiration_date"]) == ("Keller", "2026-12-27")
    row = await _row("b1")
    assert (row.name, row.category, row.storage_location_id) == ("Skyr", "Milchprodukte & Eier", 1)
    # The groomer leaves alone what a person has set.
    assert abs(row.groomed_at - datetime.now(UTC).replace(tzinfo=None)) < timedelta(minutes=1)
    assert await _logs() == [
        ("update", "name: Joghurt → Skyr; category: Unbekannt → Milchprodukte & Eier", 2, 2)
    ]
    async with TestingSessionLocal() as db:
        assert (await db.get(TrackedProduct, "b1")).name == "Joghurt"  # the rule keeps its name


async def test_item_update_moves_dates_and_pins(stock_link):
    await _places("Keller", "Küche")
    await _seed_yoghurt()

    data = await _data(stock_link, "item_update", _set(
        {"location_id": 2, "expiration_date": "2026-12-27", "pinned": True},
        {"location_id": 1, "expiration_date": None, "pinned": False},
    ))

    assert (data["item"]["location_id"], data["item"]["location"]) == (2, "Küche")
    assert (data["item"]["expiration_date"], data["item"]["pinned"]) == ("2026-12-27", True)
    row = await _row("b1")
    assert (row.storage_location_id, row.expiration_date, row.is_pinned) == (2, date(2026, 12, 27), True)
    assert row.groomed_at is None  # none of this is the groomer's
    assert await _logs() == [
        ("update", "location: Keller → Küche; expiration_date: — → 2026-12-27; pinned: no → yes", 2, 2)
    ]


async def test_item_update_clears_place_and_date(stock_link):
    await _places("Keller")
    await _seed_yoghurt(expiration_date=date(2026, 12, 27), quantity=-1)

    data = await _data(stock_link, "item_update", _set(
        {"location_id": None, "expiration_date": None}, {"location_id": 1, "expiration_date": "2026-12-27"},
    ))

    assert (data["item"]["location_id"], data["item"]["location"], data["item"]["expiration_date"]) == (None,) * 3
    row = await _row("b1")
    assert (row.storage_location_id, row.expiration_date) == (None, None)
    assert await _logs() == [("update", "location: Keller → —; expiration_date: 2026-12-27 → —", 0, 0)]


@pytest.mark.parametrize("changes,seen,error", [
    # The first field would do, the second has been changed by somebody else.
    ({"name": "Skyr", "category": "Sonstiges"}, {"name": "Joghurt", "category": "Käse"}, "changed_meanwhile"),
    ({"name": "Skyr", "location_id": 2}, {"name": "Joghurt", "location_id": None}, "changed_meanwhile"),
    ({"pinned": True, "location_id": 99}, {"pinned": False, "location_id": 1}, "location_not_found"),
])
async def test_item_update_conflict_changes_nothing(stock_link, changes, seen, error):
    await _places("Keller", "Küche")
    await _seed_yoghurt()
    assert await _error(stock_link, "item_update", _set(changes, seen)) == error
    row = await _row("b1")
    assert (row.name, row.category, row.storage_location_id, row.is_pinned) == ("Joghurt", "Unbekannt", 1, False)
    assert (row.groomed_at, await _logs()) == (None, [])


async def test_item_update_of_nothing(stock_link):
    assert await _error(stock_link, "item_update", _set({"pinned": True}, {"pinned": False})) == "not_found"


async def test_item_update_already_so_is_fine(stock_link):
    await _places("Keller")
    await _seed_yoghurt(category="Käse")

    data = await _data(stock_link, "item_update", _set(
        {"name": "Joghurt", "category": "Käse", "location_id": 1}, {"name": "Quark", "category": "Unbekannt", "location_id": 7},
    ))

    assert (data["changed"], data["item"]["name"]) == (False, "Joghurt")
    assert ((await _row("b1")).groomed_at, await _logs()) == (None, [])

    # Next to one that does change, only that one counts.
    data = await _data(stock_link, "item_update", _set(
        {"name": "Joghurt", "category": "Sonstiges"}, {"name": "Quark", "category": "Käse"},
    ))
    assert data["changed"] is True
    assert await _logs() == [("update", "category: Käse → Sonstiges", 2, 2)]


async def test_item_update_takes_any_old_value_as_seen(stock_link):
    """Names and categories come from barcode databases, dates from typing on the page."""
    old = {"name": "J" * 1000, "category": "en:yogurts, " * 200, "expiration_date": date(26, 12, 27)}
    await _places("Keller")
    await _seed_yoghurt(**old)
    data = await _data(stock_link, "item_update", _set(
        {"name": "Skyr", "category": "Käse", "expiration_date": "2026-12-27"},
        old | {"expiration_date": "0026-12-27"},
    ))
    assert (data["item"]["name"], data["item"]["expiration_date"]) == ("Skyr", "2026-12-27")


@pytest.mark.parametrize("changes,seen", [
    ({}, {}),
    ({"name": "Skyr"}, {}),
    ({"name": "Skyr"}, {"category": "Unbekannt"}),
    ({"name": "Skyr"}, {"name": "Joghurt", "category": "Unbekannt"}),
    ({"name": None}, {"name": "Joghurt"}),
    ({"name": "  "}, {"name": "Joghurt"}),
    ({"name": "x" * 121}, {"name": "Joghurt"}),
    ({"name": "Skyr"}, {"name": None}),
    ({"category": None}, {"category": "Unbekannt"}),
    ({"category": "Quatsch"}, {"category": "Unbekannt"}),
    ({"pinned": None}, {"pinned": False}),
    ({"pinned": 1}, {"pinned": False}),
    ({"location_id": 0}, {"location_id": 1}),
    ({"expiration_date": "27.12.2026"}, {"expiration_date": None}),
    ({"expiration_date": "0026-12-27"}, {"expiration_date": None}),
    ({"quantity": 5}, {"quantity": 2}),
])
async def test_item_update_refuses_bad_shapes(stock_link, changes, seen):
    await _places("Keller")
    await _seed_yoghurt()
    assert await _error(stock_link, "item_update", _set(changes, seen)) == "bad_args"
    assert ((await _row("b1")).name, await _logs()) == ("Joghurt", [])


async def test_pinning_is_set_not_toggled(stock_link):
    await _places("Keller")
    await _seed_yoghurt()
    for changed in (True, False):
        data = await _data(stock_link, "item_update", _set({"pinned": True}, {"pinned": False}))
        assert (data["changed"], data["item"]["pinned"]) == (changed, True)
    assert (await _row("b1")).is_pinned is True
    assert len(await _logs()) == 1


# ── Deleting and making one ──


async def test_item_delete_needs_the_seen_quantity(stock_link, fake_picnic):
    await _seed_milk(3)  # rule: min 2, target 5

    assert await _error(stock_link, "item_delete", {"barcode": "b1", "seen": 2}) == "changed_meanwhile"
    await stock_link.restock_idle()
    assert ((await _row("b1")).quantity, await _logs(), fake_picnic.added_products) == (3, [], [])

    assert await _data(stock_link, "item_delete", {"barcode": "b1", "seen": 3}) == {"barcode": "b1"}
    assert await _row("b1") is None
    assert await _logs() == [("delete", None, 3, 0)]
    await stock_link.restock_idle()
    assert fake_picnic.added_products == [("s100", 5)]

    assert await _error(stock_link, "item_delete", {"barcode": "b1", "seen": 3}) == "not_found"


async def test_item_delete_answers_before_picnic_is_asked(stock_link, fake_picnic):
    await _seed_milk(1)
    release, asked = _hold_cart(fake_picnic)
    async with asyncio.timeout(5):
        await _data(stock_link, "item_delete", {"barcode": "b1", "seen": 1})
        await _until(lambda: asked)
    assert (await _row("b1"), fake_picnic.added_products) == (None, [])
    release.set()
    await stock_link.restock_idle()
    assert fake_picnic.added_products == [("s100", 5)]


@pytest.mark.parametrize("seen", [0, -1])  # an older snapshot had the -1 in it
async def test_item_delete_of_a_row_below_zero(stock_link, seen):
    await _seed_milk(-1, tracked=False)
    await _data(stock_link, "item_delete", {"barcode": "b1", "seen": seen})
    assert (await _row("b1"), await _logs()) == (None, [("delete", None, 0, 0)])


def _own(op: str = OP, **args) -> dict:
    return {"name": "Marmelade", "count": 2, "op": op} | args


async def test_item_create_once_per_op(stock_link, wakes):
    await _places("Keller")
    args = _own(category="Frühstück & Aufstriche", location_id=1, expiration_date="2027-06-01", name=" Marmelade ")

    data = await _data(stock_link, "item_create", args)

    barcode = data["item"]["barcode"]
    assert barcode.startswith("EIGEN-")
    assert data == {
        "item": {
            "barcode": barcode, "name": "Marmelade", "quantity": 2, "category": "Frühstück & Aufstriche",
            "location_id": 1, "location": "Keller", "expiration_date": "2027-06-01", "image_url": None,
            "pinned": False, "own": True,
        },
        "replayed": False,
    }
    assert await _data(stock_link, "item_create", args) == data | {"replayed": True}
    async with TestingSessionLocal() as db:
        [row] = (await db.execute(select(InventoryItem))).scalars()
    assert (row.barcode, row.quantity, row.expiration_date) == (barcode, 2, date(2027, 6, 1))
    assert (await _logs(), wakes) == ([("create-custom", "name: Marmelade", 0, 2)], ["custom"])
    assert await _error(stock_link, "scan_in", _in(barcode)) == "bad_args"  # that op is taken


async def test_an_op_belongs_to_the_name_it_made(stock_link, wakes):
    """As with another barcode: an app that uses an op twice must hear of it."""
    first = await _data(stock_link, "item_create", _own())
    assert await _error(stock_link, "item_create", _own(name="Honig")) == "bad_args"
    async with TestingSessionLocal() as db:
        assert (await db.execute(select(InventoryItem.name))).scalars().all() == ["Marmelade"]
    assert (len(await _logs()), wakes) == (1, ["custom"])
    again = await _data(stock_link, "item_create", _own(name=" Marmelade", count=5))
    assert again == first | {"replayed": True}


async def test_item_create_with_the_least(stock_link):
    """What may be null may be missing: ass3 leaves such fields out."""
    first = await _data(stock_link, "item_create", _own())
    assert (first["item"]["category"], first["item"]["location"], first["item"]["expiration_date"]) == (
        "Eigene Produkte", None, None
    )
    second = await _data(stock_link, "item_create", _own(OTHER_OP, category=None, location_id=None, expiration_date=None))
    assert second["item"]["barcode"] != first["item"]["barcode"]


async def test_item_create_with_a_barcode_that_is_taken(stock_link, monkeypatch):
    await _add(InventoryItem(barcode="EIGEN-1", name="Honig", quantity=1))
    made_up = iter(["EIGEN-1", "EIGEN-2"])
    monkeypatch.setattr(inventory_ops, "make_custom_barcode", lambda: next(made_up))
    assert (await _data(stock_link, "item_create", _own()))["item"]["barcode"] == "EIGEN-2"
    assert ((await _row("EIGEN-1")).name, (await _row("EIGEN-1")).quantity) == ("Honig", 1)
    assert len(await _logs()) == 1


async def test_item_create_in_an_unknown_place(stock_link, wakes):
    assert await _error(stock_link, "item_create", _own(location_id=99)) == "location_not_found"
    assert (await _logs(), await _operations(), wakes) == ([], {}, [])


@pytest.mark.parametrize("args", [
    {"op": None}, {"count": 0}, {"count": 21}, {"name": " "}, {"name": "x" * 121}, {"category": "Quatsch"},
    {"category": "Eigene Produkte"}, {"barcode": "EIGEN-1"},
])
async def test_item_create_refuses_bad_args(stock_link, args):
    assert await _error(stock_link, "item_create", _own() | args) == "bad_args"
    assert await _logs() == []


# ── Places ──


async def test_places_are_made_renamed_and_removed(stock_link):
    data = await _data(stock_link, "location_put", {"id": None, "name": " Keller ", "seen": None})
    keller = data["location"]
    assert (keller["name"], data["locations"]) == ("Keller", [keller])
    küche = (await _data(stock_link, "location_put", {"name": "Küche"}))["location"]  # null may be missing

    for name in ("keller", "Keller", "KÜCHE"):
        assert await _error(stock_link, "location_put", {"name": name}) == "location_exists"
    rename = {"id": keller["id"], "name": "küche", "seen": "Keller"}
    assert await _error(stock_link, "location_put", rename) == "location_exists"

    # Its own name in other letters is no duplicate.
    data = await _data(stock_link, "location_put", rename | {"name": "KELLER"})
    assert data == {"location": keller | {"name": "KELLER"}, "locations": [keller | {"name": "KELLER"}, küche]}

    for seen in ("Keller", None):
        old = {"id": keller["id"], "name": "Vorrat", "seen": seen}
        assert await _error(stock_link, "location_put", old) == "changed_meanwhile"
    data = await _data(stock_link, "location_put", {"id": keller["id"], "name": "KELLER", "seen": "Keller"})
    assert data["location"]["name"] == "KELLER"  # already so, whatever was seen

    await _add(
        InventoryItem(barcode="b1", name="Milch", quantity=3, storage_location_id=keller["id"], is_pinned=True),
        InventoryItem(barcode="b2", name="Brot", quantity=0, storage_location_id=keller["id"]),
        InventoryItem(barcode="b3", name="Salz", quantity=1, storage_location_id=küche["id"]),
    )
    gone = {"id": keller["id"], "seen": "Keller"}
    assert await _error(stock_link, "location_delete", gone) == "changed_meanwhile"
    assert (await _row("b1")).storage_location_id == keller["id"]

    data = await _data(stock_link, "location_delete", gone | {"seen": "KELLER"})
    assert data == {"items": 2, "locations": [küche]}
    rows = [await _row(barcode) for barcode in ("b1", "b2", "b3")]
    assert [row.storage_location_id for row in rows] == [None, None, küche["id"]]
    assert (rows[0].quantity, rows[0].is_pinned, await _logs()) == (3, True, [])

    assert await _error(stock_link, "location_delete", gone) == "location_not_found"
    assert await _error(stock_link, "location_put", rename) == "location_not_found"


@pytest.mark.parametrize("action,args", [
    ("location_put", {"name": " "}),
    ("location_put", {"name": "x" * 41}),
    ("location_put", {"name": None}),
    ("location_put", {"id": 0, "name": "Keller", "seen": "Küche"}),
    ("location_delete", {"id": 1}),
    ("location_delete", {"id": 1, "seen": None}),
    ("item_delete", {"barcode": "b1"}),
    ("item_delete", {"barcode": "b1", "seen": None}),
    ("item_delete", {"barcode": "b1", "seen": "3"}),
    ("item_get", {}),
])
async def test_places_and_items_refuse_bad_args(stock_link, action, args):
    await _places("Küche")
    await _seed_milk(3)
    assert await _error(stock_link, action, args) == "bad_args"


# ── Restock rules ──

MILK = "4014400900057"  # s100 for the fake Picnic


def _levels(min_quantity: int, target_quantity: int) -> dict:
    return {"min_quantity": min_quantity, "target_quantity": target_quantity}


def _rule(barcode: str = "b1", low: int = 2, target: int = 5, **seen) -> dict:
    return {"barcode": barcode, **_levels(low, target), **seen}


async def _rules() -> dict[str, tuple]:
    async with TestingSessionLocal() as db:
        rules = (await db.execute(select(TrackedProduct))).scalars()
        return {r.barcode: (r.picnic_id, r.name, r.min_quantity, r.target_quantity) for r in rules}


async def test_rule_put_makes_a_rule_from_the_cache(stock_link, fake_picnic):
    await _seed_bread()
    await _add(
        InventoryItem(barcode="b1", name="Milch", quantity=1),
        PicnicProduct(picnic_id="s100", ean="b1", name="Ja! Vollmilch 1 L"),
    )

    data = await _data(stock_link, "rule_put", _rule(seen=None))

    milk = {"barcode": "b1", "name": "Milch", **_levels(2, 5), "current": 1, "picnic_id": "s100"}
    bread = {"barcode": "b2", "name": "Brot", **_levels(1, 2), "current": 1, "picnic_id": "s200"}
    assert data == {"rule": milk, "rules": [bread, milk]}
    assert (fake_picnic.gtin_calls, len(stock_link._picnic_commands)) == ([], 0)
    await stock_link.restock_idle()
    assert fake_picnic.added_products == [("s100", 4)]


async def test_rule_put_asks_picnic_once_when_unknown(stock_link, fake_picnic):
    await _add(InventoryItem(barcode=MILK, name="Milch", quantity=9))

    data = await _data(stock_link, "rule_put", _rule(MILK))  # null may be missing
    assert (data["rule"]["picnic_id"], data["rule"]["name"], data["rule"]["current"]) == ("s100", "Milch", 9)
    assert (fake_picnic.gtin_calls, len(stock_link._picnic_commands)) == ([MILK], 1)

    await _data(stock_link, "rule_delete", {"barcode": MILK, "seen": _levels(2, 5)})
    await _data(stock_link, "rule_put", _rule(MILK))  # known by now
    assert fake_picnic.gtin_calls == [MILK]

    assert await _error(stock_link, "rule_put", _rule("0000000000000")) == "picnic_product_not_found"
    assert (list(await _rules()), len(stock_link._picnic_commands)) == ([MILK], 2)


async def test_a_rule_without_an_item_has_picnics_name(stock_link):
    data = await _data(stock_link, "rule_put", _rule("8000270013122"))
    assert (data["rule"]["name"], data["rule"]["current"]) == ("Barilla Spaghetti Nr. 5 500 g", 0)


async def test_a_rule_for_an_item_without_a_name_yet_has_picnics_name(stock_link):
    await _add(InventoryItem(barcode=MILK, name="Unbekanntes Produkt", quantity=9))
    assert (await _data(stock_link, "rule_put", _rule(MILK)))["rule"]["name"] == "Ja! Vollmilch 1 L"


async def test_a_lookup_for_a_rule_keeps_what_the_catalog_knows(stock_link):
    await _add(PicnicProduct(
        picnic_id="s100", name="Milch", unit_quantity="1 L", image_id="img-1", last_price_cents=99,
    ))
    await _data(stock_link, "rule_put", _rule(MILK))
    async with TestingSessionLocal() as db:
        milk = await db.get(PicnicProduct, "s100")
    assert (milk.ean, milk.unit_quantity, milk.image_id, milk.last_price_cents) == (MILK, "1 L", "img-1", 99)


@pytest.mark.parametrize("barcode", ["EIGEN-0A1B2C3D4E5F", "picnic:s100"])
async def test_picnic_is_not_asked_about_a_made_up_barcode(stock_link, fake_picnic, barcode):
    assert await _error(stock_link, "rule_put", _rule(barcode)) == "picnic_product_not_found"
    assert (fake_picnic.gtin_calls, len(stock_link._picnic_commands), await _rules()) == ([], 0, {})


async def test_rule_put_answers_before_the_cart_is_read(stock_link, fake_picnic):
    await _seed_milk(1)
    release, asked = _hold_cart(fake_picnic)
    data = await _data(stock_link, "rule_put", _rule(low=3, target=6, seen=_levels(2, 5)))
    assert (data["rule"]["min_quantity"], asked) == (3, [])
    await _until(lambda: asked)
    assert (await _rules())["b1"][2:] == (3, 6)  # stored, whatever Picnic does
    release.set()
    await stock_link.restock_idle()
    assert fake_picnic.added_products == [("s100", 5)]


async def test_rule_put_changes_with_seen(stock_link, fake_picnic):
    await _seed_milk(9)  # rule: min 2, target 5
    for seen in ({"seen": _levels(2, 6)}, {"seen": None}, {}):
        assert await _error(stock_link, "rule_put", _rule(low=3, target=6, **seen)) == "changed_meanwhile"
    assert (await _rules())["b1"][2:] == (2, 5)

    data = await _data(stock_link, "rule_put", _rule(low=3, target=3, seen=_levels(2, 5)))
    # It keeps its name, whatever the item is called.
    assert data["rule"] == {
        "barcode": "b1", "name": "Ja! Vollmilch 1 L", **_levels(3, 3), "current": 9, "picnic_id": "s100",
    }
    # Already so, whatever was seen.
    for seen in ({"seen": _levels(2, 5)}, {"seen": None}):
        assert await _data(stock_link, "rule_put", _rule(low=3, target=3, **seen)) == data
    assert fake_picnic.gtin_calls == []


async def test_rule_put_target_below_min(stock_link):
    await _seed_milk(3)
    for seen in (_levels(2, 5), None):
        assert await _error(stock_link, "rule_put", _rule(low=3, target=2, seen=seen)) == "target_below_min"
    assert (await _rules())["b1"][2:] == (2, 5)


@pytest.mark.parametrize("action,args", [
    ("rule_put", _rule(low=-1)),
    ("rule_put", _rule(low=100, target=100)),
    ("rule_put", _rule(low=0, target=0)),
    ("rule_put", _rule(seen={"min_quantity": 2})),
    ("rule_put", _rule(name="Milch")),
    ("rule_put", {"barcode": "b1", "min_quantity": 1}),
    ("rule_delete", {"barcode": "b1"}),
    ("rule_delete", {"barcode": "b1", "seen": None}),
])
async def test_rules_refuse_bad_args(stock_link, action, args):
    await _seed_milk(3)
    assert await _error(stock_link, action, args) == "bad_args"
    assert (await _rules())["b1"][2:] == (2, 5)


async def test_a_change_of_a_rule_that_is_gone(stock_link, fake_picnic):
    for action in ("rule_put", "rule_delete"):
        args = _rule(MILK) if action == "rule_put" else {"barcode": MILK}
        assert await _error(stock_link, action, args | {"seen": _levels(2, 5)}) == "not_found"
    assert (await _rules(), fake_picnic.gtin_calls) == ({}, [])


async def test_no_second_rule_for_the_same_product(stock_link, fake_picnic):
    """Neither when it is known that both barcodes are one product, nor when
    only Picnic can tell."""
    await _add(
        InventoryItem(barcode=MILK, name="Milch", quantity=1),
        InventoryItem(barcode="b9", name="Milch, andere Packung", quantity=1),
        PicnicEanLink(ean="b9", picnic_id="s100"),
        TrackedProduct(barcode="b1", picnic_id="s100", name="Milch", min_quantity=2, target_quantity=5),
    )
    assert await _error(stock_link, "rule_put", _rule("b9", seen=None)) == "changed_meanwhile"
    assert fake_picnic.gtin_calls == []
    assert (await _data(stock_link, "item_get", {"barcode": MILK}))["rule"] is None

    assert await _error(stock_link, "rule_put", _rule(MILK, seen=None)) == "changed_meanwhile"
    assert (list(await _rules()), fake_picnic.gtin_calls) == (["b1"], [MILK])
    # Looking again now shows the rule that is there.
    assert (await _data(stock_link, "item_get", {"barcode": MILK}))["rule"]["barcode"] == "b1"


@pytest.mark.parametrize("barcode", [MILK, "EIGEN-0A1B2C3D4E5F"])
async def test_after_an_import_the_rule_of_the_product_shows(stock_link, fake_picnic, barcode):
    """Picnic did not know the EAN when the reconcile asked. Then a person
    paired the item with a product that has a rule from the store: a rule of
    its own would be refused, so the item has to show that one."""
    fake_picnic.gtin_lookup.clear()
    await _add(
        InventoryItem(barcode=barcode, name="Milch", quantity=1),
        TrackedProduct(barcode="picnic:s100", picnic_id="s100", name="Milch", min_quantity=2, target_quantity=9),
    )
    async with TestingSessionLocal() as db:
        await restock.reconcile_all(db, fake_picnic, lookup_delay_s=0)
        await db.commit()
        await commit_import_decisions(db, fake_picnic, "del-1", [
            ImportDecision(picnic_id="s100", action="match_existing", target_barcode=barcode),
        ])
        await db.commit()

    shown = (await _data(stock_link, "item_get", {"barcode": barcode}))["rule"]
    assert (shown["barcode"], shown["current"]) == ("picnic:s100", 1 + 2)
    assert await _error(stock_link, "rule_put", _rule(barcode, seen=None)) == "changed_meanwhile"


@pytest.mark.parametrize("barcode", [MILK, "EIGEN-0A1B2C3D4E5F"])
@pytest.mark.parametrize("link", [
    None,
    {"picnic_id": None},
    {"picnic_id": "s900", "source": "equivalent"},
    {"picnic_id": "s900"},
], ids=["no link", "stored miss", "groomer's choice", "Picnic's answer"])
@pytest.mark.parametrize("paired", [True, False])
async def test_a_refused_rule_is_never_a_dead_end(stock_link, fake_picnic, barcode, link, paired):
    """Whatever is known of the barcode: who is told that there is a rule
    already sees it when looking again, and it counts the item."""
    await _add(
        InventoryItem(barcode=barcode, name="Milch", quantity=4),
        TrackedProduct(barcode="b1", picnic_id="s100", name="Milch", min_quantity=2, target_quantity=5),
    )
    if link is not None:
        await _add(PicnicEanLink(ean=barcode, **link))
        if link["picnic_id"]:
            await _add(PicnicProduct(picnic_id="s900", name="Hafermilch"))
    if paired:
        await _add(PicnicProduct(picnic_id="s100", ean=barcode, name="Ja! Vollmilch 1 L"))

    error = (await stock_link.execute(_cmd("rule_put", _rule(barcode, seen=None)))).get("error")
    shown = (await _data(stock_link, "item_get", {"barcode": barcode}))["rule"]
    assert (error is None) == (link == {"picnic_id": "s900"})  # Picnic's own answer goes before a pairing
    if error == "changed_meanwhile":
        assert (shown["barcode"], shown["current"]) == ("b1", 4)
    elif error is None:
        assert (shown["barcode"], shown["picnic_id"], shown["current"]) == (barcode, "s900", 4)
    else:
        assert (error, shown, barcode[:5], paired) == ("picnic_product_not_found", None, "EIGEN", False)


@pytest.mark.parametrize("barcode,levels,error", [
    (MILK, (2, 5), None),  # the same rule: that is what was wanted
    (MILK, (1, 5), "changed_meanwhile"),
    ("b9", (2, 5), "changed_meanwhile"),  # another pack of the product
])
async def test_a_rule_somebody_makes_while_picnic_is_asked(stock_link, fake_picnic, barcode, levels, error):
    look = fake_picnic.get_article_by_gtin

    async def meanwhile(ean):
        await _add(TrackedProduct(
            barcode=barcode, picnic_id="s100", name="Vom Laptop", min_quantity=levels[0], target_quantity=levels[1],
        ))
        return await look(ean)

    fake_picnic.get_article_by_gtin = meanwhile
    result = await stock_link.execute(_cmd("rule_put", _rule(MILK)))
    assert result.get("error") == error
    assert await _rules() == {barcode: ("s100", "Vom Laptop", *levels)}


async def test_a_rule_somebody_deletes_while_it_is_confirmed(stock_link, monkeypatch):
    """There and just as wanted at the first look, gone at the second."""
    await _seed_milk(3)
    look = ass3_vorrat.wants_new_rule

    async def overtaken(db, args):
        new = await look(db, args)
        await _data(stock_link, "rule_delete", {"barcode": "b1", "seen": _levels(2, 5)})
        return new

    monkeypatch.setattr(ass3_vorrat, "wants_new_rule", overtaken)
    assert await _error(stock_link, "rule_put", _rule(seen=None)) == "changed_meanwhile"


@pytest.mark.parametrize("failure,error", [
    (PicnicReauthRequired("2FA"), "picnic_login_required"),
    (RuntimeError("no answer"), "picnic_error"),
    (PicnicAPIError("GONE", "Gibt es nicht", status_code=410), "picnic_rejected: Gibt es nicht"),
])
async def test_rule_put_when_picnic_fails(stock_link, fake_picnic, failure, error):
    async def fails(ean):
        raise failure

    fake_picnic.get_article_by_gtin = fails
    assert await _error(stock_link, "rule_put", _rule(MILK)) == error
    assert await _rules() == {}


async def test_rule_put_respects_the_window(stock_link, fake_picnic, monkeypatch):
    monkeypatch.setattr(ass3_link, "PICNIC_COMMANDS_PER_WINDOW", 0)
    await _seed_milk(9)
    assert await _error(stock_link, "rule_put", _rule(MILK)) == "rate_limited"
    assert fake_picnic.gtin_calls == []
    # What needs no Picnic goes on.
    await _data(stock_link, "rule_put", _rule(low=1, seen=_levels(2, 5)))


async def test_rules_without_picnic(stub, fake_picnic):
    """As on the page none can be set; taking one away needs nothing of Picnic."""
    link = Ass3Link(
        _settings(picnic=False),
        session_factory=TestingSessionLocal,
        picnic_factory=lambda: fake_picnic,
        transport=httpx.MockTransport(stub.handler),
    )
    await _seed_milk(3)
    for args in (_rule(low=1, seen=_levels(2, 5)), _rule(MILK)):
        assert await _error(link, "rule_put", args) == "picnic_not_configured"
    assert (await _rules())["b1"][2:] == (2, 5)
    assert await _data(link, "rule_delete", {"barcode": "b1", "seen": _levels(2, 5)}) == {"rules": []}
    await link.aclose()


async def test_rule_delete_with_seen(stock_link, fake_picnic):
    await _seed_milk(0)  # kept at 0 because of its rule
    await _seed_bread()
    gone = {"barcode": "b1", "seen": _levels(2, 4)}
    assert await _error(stock_link, "rule_delete", gone) == "changed_meanwhile"
    assert set(await _rules()) == {"b1", "b2"}

    data = await _data(stock_link, "rule_delete", gone | {"seen": _levels(2, 5)})
    assert [rule["barcode"] for rule in data["rules"]] == ["b2"]
    assert set(await _rules()) == {"b2"}
    assert (await _row("b1")).quantity == 0  # the empty row stays, as on the page
    await stock_link.restock_idle()
    assert (fake_picnic.added_products, await _logs()) == ([], [])
    assert await _error(stock_link, "rule_delete", gone) == "not_found"


async def test_rules_are_pushed_to_the_mirror(stock_link, stub):
    await _seed_milk(9)
    for args, levels in ((_rule(low=3, seen=_levels(2, 5)), [3]), ({"barcode": "b1", "seen": _levels(3, 5)}, [])):
        stub.commands = [_cmd("rule_put" if levels else "rule_delete", args)]
        await stock_link.poll_once()
        assert [rule["min_quantity"] for rule in stub.snapshots[-1]["rules"]] == levels
    assert len(stub.snapshots) == 2


# ── Broken off by the database ──


def _broken_off(sqlstate: str) -> DBAPIError:
    """What SQLAlchemy raises for an error of Postgres."""
    orig = Exception("deadlock detected")
    orig.sqlstate = sqlstate
    return DBAPIError("UPDATE inventory …", {}, orig)


@pytest.mark.parametrize("failures,sqlstate,error", [
    (1, "40P01", None), (2, "40P01", "internal_error"), (1, "57014", "internal_error"),
])
@pytest.mark.parametrize("action,args,left", [
    ("item_update", _set({"name": "Skyr"}, {"name": "Milch"}), 3),
    ("scan_out", _out(count=2), 1),  # with an op: tried again, booked once
])
async def test_a_deadlock_is_tried_again_once(
    stock_link, monkeypatch, action, args, left, failures, sqlstate, error
):
    await _seed_milk(3)
    log_action, tries = inventory_ops.log_action, []

    async def breaks_off(db, *about, **more):
        await log_action(db, *about, **more)
        tries.append(1)
        if len(tries) <= failures:
            await db.flush()
            raise _broken_off(sqlstate)

    monkeypatch.setattr(inventory_ops, "log_action", breaks_off)

    result = await stock_link.execute(_cmd(action, args))

    assert result.get("error") == error
    row, logs = await _row("b1"), await _logs()
    if error is None:
        assert (row.quantity, len(logs)) == (left, 1 if action == "item_update" else 2)
        assert len(await _operations()) == (action == "scan_out")
    else:
        assert (row.name, row.quantity, logs, await _operations()) == ("Milch", 3, [], {})
        assert len(tries) == failures


# ── The mirror ──


async def test_stock_writes_push_one_snapshot_per_batch(stock_link, stub):
    await _places("Keller")
    await _seed_yoghurt()
    stub.commands = [
        _cmd("item_update", _set({"pinned": True}, {"pinned": False}), cmd_id="c1"),
        _cmd("item_update", _set({"name": "Skyr"}, {"name": "Joghurt"}), cmd_id="c2"),
    ]
    await stock_link.poll_once()
    assert [r["ok"] for r in stub.results] == [True, True]
    [snapshot] = stub.snapshots
    assert snapshot["inventory"][0]["name"] == "Skyr"

    stub.commands = [
        _cmd("item_get", {"barcode": "b1"}),
        _cmd("item_update", _set({"name": "Quark"}, {"name": "Joghurt"})),  # refused
    ]
    await stock_link.poll_once()
    assert len(stub.snapshots) == 1


@pytest.mark.parametrize("action,args", [
    ("item_delete", {"barcode": "b1", "seen": 2}),
    ("item_create", _own()),
    ("location_put", {"name": "Küche"}),
    ("location_delete", {"id": 1, "seen": "Keller"}),
])
async def test_each_stock_write_is_pushed(stock_link, stub, action, args):
    await _places("Keller")
    await _seed_yoghurt()
    stub.commands = [_cmd(action, args)]
    await stock_link.poll_once()
    assert (stub.results[0]["ok"], len(stub.snapshots)) == (True, 1)


# ── The writer both ways of scanning share ──


async def test_scan_out_one_repairs_a_negative_quantity():
    """The scanner used to count an empty, kept row down to -1."""
    await _seed_milk(-1)
    async with TestingSessionLocal() as db:
        result = await scan_out_one(db, "b1")
        await db.commit()
    assert (result.remaining_quantity, result.deleted) == (0, False)
    assert ((await _row("b1")).quantity, await _logs()) == (0, [])


async def test_item_for_update_is_never_an_older_reading():
    """The lock would be of no use with the quantity from before it."""
    await _seed_milk(3)
    async with TestingSessionLocal() as db, TestingSessionLocal() as scanner:
        seen = await db.scalar(select(InventoryItem))
        await scan_out_one(scanner, "b1")
        await scanner.commit()
        assert seen.quantity == 3
        assert (await item_for_update(db, "b1")).quantity == 2
