from __future__ import annotations

import asyncio
import logging
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
import requests
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.inventory import InventoryItem
from app.models.log import InventoryLog
from app.models.picnic import PicnicEanLink, PicnicProduct
from app.models.tracked_product import TrackedProduct
from app.schemas.picnic import ImportDecision
from app.services import plan_ops, restock, restock_queue
from app.services.inventory_ops import item_for_update
from app.services.picnic.client import PicnicAPIError, PicnicReauthRequired
from app.services.picnic.ean_links import linked_quantity
from app.services.picnic.import_flow import commit_import_decisions
from app.services.picnic.pacing import PacedPicnic, pacer
from app.services.restock import RestockResult, add_missing, reconcile_all, shortage
from app.services.restock_queue import RestockQueue
from app.services.tracked_products import add_rule, change_rule, resolve_known
from tests.conftest import TestingSessionLocal
from tests.fixtures.picnic.fake_client import FakePicnicClient


@pytest_asyncio.fixture
async def db() -> AsyncSession:
    # Test isolation is handled by the autouse setup_db fixture in
    # conftest.py, which drops/recreates all tables between tests.
    async with TestingSessionLocal() as session:
        yield session


async def check_and_enqueue(
    db: AsyncSession, barcode: str, new_quantity: int, *, picnic_client: FakePicnicClient | None = None
) -> RestockResult | None:
    """What the restock queue does for one barcode with that much in stock, without its
    waiting and catching."""
    item = await db.scalar(select(InventoryItem).where(InventoryItem.barcode == barcode))
    if item is None:
        db.add(InventoryItem(barcode=barcode, name="Milch", quantity=new_quantity))
    else:
        item.quantity = new_quantity
    await db.flush()
    return await add_missing(db, barcode, picnic_client) if await shortage(db, barcode) else None


@pytest.fixture
def through_the_queue(monkeypatch, caplog):
    """Has a barcode checked as after a booking. What the queue says about it."""
    for name in ("RESTOCK_SETTLE_S", "RESTOCK_PAUSE_S", "RESTOCK_BUSY_PAUSE_S"):
        monkeypatch.setattr(restock_queue, name, 0)

    async def check(client: FakePicnicClient, barcode: str) -> str:
        caplog.clear()
        queue = RestockQueue(session_factory=TestingSessionLocal, picnic_factory=lambda: client)
        with caplog.at_level(logging.INFO, logger="ass3_link.restock"):
            queue.note(barcode)
            await queue.idle()
        return caplog.text

    return check


async def _nothing_while_unreadable(through_the_queue, client: FakePicnicClient, what: str, *, then: int) -> None:
    """Adding blind could double up. Once `what` answers again, `then` are added."""
    answers = getattr(client, what)

    async def down(*args):
        raise RuntimeError("picnic down")

    setattr(client, what, down)
    said = await through_the_queue(client, "b1")
    assert "left to the next reconcile" in said and "cart or deliveries unreadable" in said
    assert client.added_products == []

    setattr(client, what, answers)
    await through_the_queue(client, "b1")
    assert client.added_products == [("s100", then)]


async def _seed_tracked(
    db: AsyncSession,
    *,
    barcode: str,
    picnic_id: str = "s100",
    name: str = "Ja! Vollmilch 1 L",
    min_quantity: int = 2,
    target_quantity: int = 5,
) -> TrackedProduct:
    tp = TrackedProduct(
        barcode=barcode,
        picnic_id=picnic_id,
        name=name,
        min_quantity=min_quantity,
        target_quantity=target_quantity,
    )
    db.add(tp)
    await db.flush()
    return tp


async def test_no_tracked_rule_returns_none(db: AsyncSession):
    result = await check_and_enqueue(db, barcode="no-such", new_quantity=0)
    assert result is None


async def test_quantity_at_or_above_min_returns_none(db: AsyncSession):
    await _seed_tracked(db, barcode="b1", min_quantity=2, target_quantity=5)
    result = await check_and_enqueue(db, barcode="b1", new_quantity=2)
    assert result is None


async def test_no_picnic_client_returns_none(db: AsyncSession):
    await _seed_tracked(db, barcode="b1", min_quantity=2, target_quantity=5)
    result = await check_and_enqueue(
        db, barcode="b1", new_quantity=1, picnic_client=None
    )
    assert result is None


async def test_below_threshold_adds_to_picnic_cart(db: AsyncSession):
    await _seed_tracked(db, barcode="b1", picnic_id="s100", min_quantity=2, target_quantity=5)
    client = FakePicnicClient()

    result = await check_and_enqueue(
        db, barcode="b1", new_quantity=1, picnic_client=client
    )

    assert result is not None
    assert result.barcode == "b1"
    assert result.added_quantity == 4  # target=5 - current=1
    assert client.added_products == [("s100", 4)]


async def test_below_threshold_with_zero_fills_to_target(db: AsyncSession):
    await _seed_tracked(db, barcode="b1", picnic_id="s100", min_quantity=2, target_quantity=5)
    client = FakePicnicClient()

    result = await check_and_enqueue(
        db, barcode="b1", new_quantity=0, picnic_client=client
    )

    assert result is not None
    assert result.added_quantity == 5
    assert client.added_products == [("s100", 5)]


async def test_below_threshold_deducts_cart_quantity(db: AsyncSession):
    """If 1 item is already in the cart, only add the delta."""
    await _seed_tracked(db, barcode="b1", picnic_id="s100", min_quantity=2, target_quantity=5)
    client = FakePicnicClient()
    client.cart_items["s100"] = 1  # 1 already in cart

    result = await check_and_enqueue(
        db, barcode="b1", new_quantity=0, picnic_client=client
    )

    assert result is not None
    # needed=5, already_in_cart=1, delta=4
    assert result.added_quantity == 4
    assert client.added_products == [("s100", 4)]


async def test_below_threshold_skips_if_enough_in_cart(db: AsyncSession):
    """Returns None if the cart already has enough."""
    await _seed_tracked(db, barcode="b1", picnic_id="s100", min_quantity=2, target_quantity=5)
    client = FakePicnicClient()
    client.cart_items["s100"] = 5  # already at target

    result = await check_and_enqueue(
        db, barcode="b1", new_quantity=0, picnic_client=client
    )

    assert result is None
    assert client.added_products == []


def _seed_pending_delivery(client: FakePicnicClient, picnic_id: str, qty: int) -> None:
    """Inject a non-completed delivery containing `qty` of `picnic_id`."""
    client.deliveries_summary = [
        {
            # Real Picnic /deliveries/summary returns "delivery_id", not "id".
            "delivery_id": "del-pending-1",
            "status": "DELIVERING",
            "delivery_time": {
                "start": "2026-06-01T10:00:00+00:00",
                "end": "2026-06-01T10:30:00+00:00",
            },
        }
    ]
    client.delivery_details = {
        "del-pending-1": {
            "delivery_id": "del-pending-1",
            "status": "DELIVERING",
            "delivery_time": {
                "start": "2026-06-01T10:00:00+00:00",
                "end": "2026-06-01T10:30:00+00:00",
            },
            "orders": [
                {
                    "items": [
                        {
                            "id": "order-line-1",
                            "items": [
                                {"id": picnic_id, "name": "x", "image_id": None}
                            ],
                            "decorators": [{"quantity": qty}],
                        }
                    ]
                }
            ],
        }
    }


async def test_below_threshold_deducts_on_order_quantity(db: AsyncSession):
    """Items already on the way home shouldn't trigger another order."""
    await _seed_tracked(db, barcode="b1", picnic_id="s100", min_quantity=2, target_quantity=5)
    client = FakePicnicClient()
    _seed_pending_delivery(client, "s100", qty=3)

    result = await check_and_enqueue(
        db, barcode="b1", new_quantity=0, picnic_client=client
    )

    assert result is not None
    # needed=5, on_order=3, cart=0 → delta=2
    assert result.added_quantity == 2
    assert client.added_products == [("s100", 2)]


async def test_below_threshold_skips_when_full_amount_on_order(db: AsyncSession):
    """If the full target quantity is already in a pending delivery, skip."""
    await _seed_tracked(db, barcode="b1", picnic_id="s100", min_quantity=2, target_quantity=5)
    client = FakePicnicClient()
    _seed_pending_delivery(client, "s100", qty=5)

    result = await check_and_enqueue(
        db, barcode="b1", new_quantity=0, picnic_client=client
    )

    assert result is None
    assert client.added_products == []


async def test_restock_writes_inventory_log(db: AsyncSession):
    await _seed_tracked(db, barcode="b1", picnic_id="s100", min_quantity=2, target_quantity=5)
    client = FakePicnicClient()

    await check_and_enqueue(db, barcode="b1", new_quantity=1, picnic_client=client)

    logs = (
        await db.execute(
            select(InventoryLog).where(InventoryLog.barcode == "b1")
        )
    ).scalars().all()
    assert any(log.action == "restock_auto" for log in logs)


# ── Matching through the Picnic product ──────────────────────────────────


async def test_decrement_of_another_ean_restocks_the_rule(db: AsyncSession):
    """The Schlagsahne case: rule on one EAN, packs at home scan as another."""
    await _seed_tracked(db, barcode="rule-ean", picnic_id="s100", min_quantity=2, target_quantity=3)
    db.add(InventoryItem(barcode="pack-ean", name="Sahne", quantity=1))
    db.add(PicnicEanLink(ean="pack-ean", picnic_id="s100"))
    await db.flush()
    client = FakePicnicClient()

    result = await check_and_enqueue(db, barcode="pack-ean", new_quantity=1, picnic_client=client)

    assert result is not None
    assert client.added_products == [("s100", 2)]


async def test_other_linked_rows_count_towards_the_threshold(db: AsyncSession):
    await _seed_tracked(db, barcode="b1", picnic_id="s100", min_quantity=2, target_quantity=5)
    db.add(InventoryItem(barcode="other-ean", name="Milch", quantity=3))
    db.add(PicnicEanLink(ean="other-ean", picnic_id="s100"))
    await db.flush()
    client = FakePicnicClient()

    assert await check_and_enqueue(db, barcode="b1", new_quantity=0, picnic_client=client) is None
    assert client.added_products == []


async def test_unreadable_cart_skips_instead_of_guessing(db: AsyncSession, through_the_queue):
    await _seed_tracked(db, barcode="b1", picnic_id="s100", min_quantity=2, target_quantity=5)
    await db.commit()
    client = FakePicnicClient()
    client.cart_items["s100"] = 1
    await _nothing_while_unreadable(through_the_queue, client, "get_cart", then=4)


async def test_unreadable_pending_orders_skips(db: AsyncSession, through_the_queue):
    await _seed_tracked(db, barcode="b1", picnic_id="s100", min_quantity=2, target_quantity=5)
    await db.commit()
    client = FakePicnicClient()
    _seed_pending_delivery(client, "s100", 3)
    await _nothing_while_unreadable(through_the_queue, client, "get_deliveries", then=2)


# ── The rule as it is when something is bought ───────────────────────────


async def _somebody_changes(barcode: str, levels: tuple[int, int] | None) -> None:
    """On the page or in an app, with its own session. None: deletes the rule."""
    async with TestingSessionLocal() as other:
        rule = await other.get(TrackedProduct, barcode)
        if levels is None:
            await other.delete(rule)
        else:
            rule.min_quantity, rule.target_quantity = levels
        await other.commit()


@pytest.mark.parametrize("levels,bought", [(None, []), ((2, 2), [("s100", 1)]), ((1, 5), [])],
                         ids=["deleted", "lower target", "no longer short"])
@pytest.mark.parametrize("top_up", ["decrement", "reconcile"])
async def test_a_rule_changed_while_the_cart_is_read(db: AsyncSession, top_up, levels, bought):
    """Reading cart and deliveries can take half a minute."""
    await _seed_tracked(db, barcode="b1", min_quantity=2, target_quantity=5)
    db.add(InventoryItem(barcode="b1", name="Milch", quantity=1))
    await db.commit()
    client = FakePicnicClient()
    get_cart = client.get_cart

    async def meanwhile():
        await _somebody_changes("b1", levels)
        return await get_cart()

    client.get_cart = meanwhile
    if top_up == "decrement":
        await check_and_enqueue(db, barcode="b1", new_quantity=1, picnic_client=client)
    else:
        summary = await reconcile_all(db, client, lookup_delay_s=0)
        assert summary.added == [("Ja! Vollmilch 1 L", count) for _, count in bought]
    assert client.added_products == bought


# ── While the add waits for its slot ─────────────────────────────────────


async def _somebody_scans_in(barcode: str, count: int) -> None:
    async with TestingSessionLocal() as other:
        (await item_for_update(other, barcode)).quantity += count
        await other.commit()


class Queued:
    """Picnic behind the pacer. While a top-up's add waits for its slot, somebody else
    has one, and `meanwhile` happens; the cart and the deliveries have been read before."""

    def __init__(self, meanwhile) -> None:
        self.till = FakePicnicClient()
        self.till.deliveries_summary = []
        self.asked: list[str] = []
        self.client = PacedPicnic(self.till, "restock")
        self._meanwhile = meanwhile
        self._others: list[asyncio.Task] = []
        for name in ("get_cart", "get_deliveries", "add_product"):
            setattr(self.till, name, self._noted(name, getattr(self.till, name)))

    def _noted(self, name, ask):
        async def noted(*args, **kwargs):
            self.asked.append(name)
            if name == "get_deliveries" and not self._others:
                self._others.append(asyncio.create_task(self._somebody()))
                await asyncio.sleep(0)  # they stand in the queue now, ahead of the add
            return await ask(*args, **kwargs)

        return noted

    async def _somebody(self) -> None:
        async with pacer.slot("page.search"), asyncio.timeout(5):
            while not pacer._lock._waiters:
                await asyncio.sleep(0.001)
            await self._meanwhile(self.till)


async def _plus_on_the_page(till: FakePicnicClient) -> None:
    till.cart_items["s100"] = till.cart_items.get("s100", 0) + 2
    plan_ops.forget_live_cart()


async def _ordered(till: FakePicnicClient) -> None:
    """The cart is empty after it, and what was in it is on its way."""
    _seed_pending_delivery(till, "s100", till.cart_items.pop("s100"))
    plan_ops.forget_live_cart()


@pytest.fixture(params=["one rule", "reconcile"])
def top_up(request, monkeypatch, through_the_queue):
    """Tops up b1, or every rule. The names of what was refused or not tried, or what the
    queue said."""
    monkeypatch.setattr(pacer, "gap_s", 0)

    async def run(client) -> list[str] | str:
        if request.param == "one rule":
            return await through_the_queue(client, "b1")
        async with TestingSessionLocal() as db:
            return (await reconcile_all(db, client, lookup_delay_s=0)).failed

    return run


@pytest.mark.parametrize("meanwhile, bought", [
    (lambda till: _somebody_changes("b1", None), 0),
    (lambda till: _somebody_changes("b1", (2, 3)), 2),
    (lambda till: _somebody_changes("b1", (1, 5)), 0),
    (lambda till: _somebody_scans_in("b1", 1), 0),
    (_plus_on_the_page, 2),
    (_ordered, 3),
], ids=["rule deleted", "target lowered", "no longer short", "scanned in", "plus on the page", "cart ordered"])
async def test_a_top_up_buys_what_is_missing_when_its_turn_comes(db: AsyncSession, top_up, meanwhile, bought):
    """Not what was missing before: the wait may take minutes."""
    await _seed_tracked(db, barcode="b1", min_quantity=2, target_quantity=5)
    db.add(InventoryItem(barcode="b1", name="Milch", quantity=1))
    await db.commit()
    queued = Queued(meanwhile)
    if meanwhile is _ordered:
        queued.till.cart_items["s100"] = 1

    await top_up(queued.client)

    assert queued.till.added_products == ([("s100", bought)] if bought else [])
    logged = (await db.execute(select(InventoryLog.details))).scalars().all()
    assert logged == ([f"qty→1, cart delta={bought}"] if bought else [])


async def test_the_stock_is_read_again_also_while_it_stays_short(db: AsyncSession, top_up):
    await _seed_tracked(db, barcode="b1", min_quantity=3, target_quantity=5)
    db.add(InventoryItem(barcode="b1", name="Milch", quantity=1))
    await db.commit()
    queued = Queued(lambda till: _somebody_scans_in("b1", 1))
    await top_up(queued.client)
    assert queued.till.added_products == [("s100", 3)]
    assert (await db.execute(select(InventoryLog.details))).scalars().all() == ["qty→2, cart delta=3"]


async def test_nothing_is_added_when_the_changed_cart_is_unreadable(db: AsyncSession, top_up):
    await _seed_three_rules(db)
    await db.commit()

    async def changed(till):
        plan_ops.forget_live_cart()

        async def down():
            raise PicnicAPIError("BROKEN", "no cart today")  # not about the product, whatever its type says

        till.get_cart = down

    queued = Queued(changed)
    said = await top_up(queued.client)
    assert queued.till.added_products == []
    assert said == ["Milch", "Kaffee", "Reis"] or "left to the next reconcile" in said


async def test_a_reconcile_reads_a_cart_only_it_has_changed_once(db: AsyncSession, monkeypatch):
    """Its own adds count, and one that Picnic refused has changed nothing."""
    monkeypatch.setattr(pacer, "gap_s", 0)
    await _seed_three_rules(db)
    client = FailingAdds({"s1": PicnicAPIError("UNAVAILABLE", "Nicht lieferbar")})
    reads = []
    get_cart = client.get_cart

    async def counted():
        reads.append(len(client.tried))
        return await get_cart()

    client.get_cart = counted
    summary = await reconcile_all(db, PacedPicnic(client, "restock"), lookup_delay_s=0)
    assert (client.tried, summary.failed, reads) == (["s1", "s2", "s3"], ["Milch"], [0])


async def test_what_is_not_missing_needs_no_turn(db: AsyncSession, top_up, monkeypatch):
    """Everybody else would wait behind a slot in which nothing is asked."""
    await _seed_three_rules(db)
    await db.commit()
    till = FakePicnicClient()
    till.deliveries_summary = []
    till.cart_items = {"s1": 5, "s2": 5, "s3": 5}
    slot, slots = pacer.slot, []
    monkeypatch.setattr(pacer, "slot", lambda caller, **kwargs: slots.append(caller) or slot(caller, **kwargs))
    await top_up(PacedPicnic(till, "restock"))
    assert [caller for caller in slots if "gtin" not in caller] == ["restock.get_cart", "restock.get_deliveries"]


# ── reconcile_all: re-check every rule, not only on a decrement ──────────


async def test_reconcile_fills_a_rule_that_never_saw_a_decrement(db: AsyncSession):
    await _seed_tracked(db, barcode="picnic:s100", picnic_id="s100", min_quantity=2, target_quantity=5)
    client = FakePicnicClient()

    summary = await reconcile_all(db, client, lookup_delay_s=0)

    assert client.added_products == [("s100", 5)]
    assert summary.added == [("Ja! Vollmilch 1 L", 5)]
    assert summary.checked == 1


async def test_reconcile_links_inventory_first_and_counts_it(db: AsyncSession):
    """4014400900057 resolves to s100 via GTIN; its 4 packs satisfy min 2."""
    await _seed_tracked(db, barcode="picnic:s100", picnic_id="s100", min_quantity=2, target_quantity=5)
    db.add(InventoryItem(barcode="4014400900057", name="Milch", quantity=4))
    await db.flush()
    client = FakePicnicClient()

    summary = await reconcile_all(db, client, lookup_delay_s=0)

    assert client.gtin_calls == ["4014400900057"]
    assert summary.resolved == 1
    assert client.added_products == []


async def test_reconcile_deducts_cart_and_skips_satisfied_rules(db: AsyncSession):
    await _seed_tracked(db, barcode="b1", picnic_id="s100", min_quantity=2, target_quantity=5)
    await _seed_tracked(db, barcode="b2", picnic_id="s200", name="Spaghetti", min_quantity=1, target_quantity=2)
    db.add(InventoryItem(barcode="b2", name="Spaghetti", quantity=3))
    await db.flush()
    client = FakePicnicClient()
    client.cart_items = {"s100": 2}

    summary = await reconcile_all(db, client, lookup_delay_s=0)

    assert client.added_products == [("s100", 3)]
    assert summary.checked == 2


async def test_reconcile_reports_a_refused_add_without_logging_it(db: AsyncSession):
    await _seed_tracked(db, barcode="b1", picnic_id="s100", min_quantity=2, target_quantity=5)
    client = FakePicnicClient()
    client.raise_on_add = {"s100": "Client version is required"}

    summary = await reconcile_all(db, client, lookup_delay_s=0)

    assert summary.failed == ["Ja! Vollmilch 1 L"]
    logs = (await db.execute(select(InventoryLog))).scalars().all()
    assert not [log for log in logs if log.action == "restock_auto"]


class FailingAdds(FakePicnicClient):
    """`failures`: what adding a product raises, by picnic_id; `tried` in order."""

    def __init__(self, failures: dict[str, Exception]) -> None:
        super().__init__()
        self.failures = failures
        self.tried: list[str] = []

    async def add_product(self, picnic_id: str, count: int = 1) -> dict:
        self.tried.append(picnic_id)
        if picnic_id in self.failures:
            raise self.failures[picnic_id]
        return await super().add_product(picnic_id, count=count)


async def _seed_three_rules(db: AsyncSession) -> None:
    for i, name in enumerate(["Milch", "Kaffee", "Reis"], start=1):
        rule = await _seed_tracked(db, barcode=f"b{i}", picnic_id=f"s{i}", name=name)
        rule.created_at = datetime(2026, 12, i)  # the order they are worked through
    db.add(InventoryItem(barcode="b4", name="Tee", quantity=9))
    await _seed_tracked(db, barcode="b4", picnic_id="s4", name="Tee")  # has enough
    await db.flush()


@pytest.mark.parametrize("failure", [
    requests.ReadTimeout("Read timed out."), requests.ConnectionError("no route"), PicnicReauthRequired("2FA")],
    ids=lambda e: type(e).__name__)
async def test_reconcile_stops_adding_when_picnic_is_gone(db: AsyncSession, failure):
    """Each further try could hold the restock lock for half a minute."""
    await _seed_three_rules(db)
    client = FailingAdds({"s2": failure})

    summary = await reconcile_all(db, client, lookup_delay_s=0)

    assert client.tried == ["s1", "s2"]
    assert summary.added == [("Milch", 5)]
    assert summary.failed == ["Kaffee", "Reis"]  # who still needs something, asked for or not


async def test_a_rule_changed_while_another_product_is_bought(db: AsyncSession):
    """The run reads its rules once at the start, minutes before the last one's turn."""
    await _seed_three_rules(db)
    await db.commit()
    client = FakePicnicClient()
    add = client.add_product

    async def meanwhile(picnic_id, count=1):
        if picnic_id == "s1":
            await _somebody_changes("b2", None)
            await _somebody_changes("b3", (1, 2))
        return await add(picnic_id, count)

    client.add_product = meanwhile
    summary = await reconcile_all(db, client, lookup_delay_s=0)

    assert client.added_products == [("s1", 5), ("s3", 2)]
    assert (summary.added, summary.failed) == ([("Milch", 5), ("Reis", 2)], [])


async def test_reconcile_goes_on_after_a_refused_product(db: AsyncSession):
    await _seed_three_rules(db)
    client = FailingAdds({"s1": PicnicAPIError("UNAVAILABLE", "Nicht lieferbar")})

    summary = await reconcile_all(db, client, lookup_delay_s=0)

    assert client.tried == ["s1", "s2", "s3"]
    assert (summary.added, summary.failed) == ([("Kaffee", 5), ("Reis", 5)], ["Milch"])


@pytest.mark.parametrize("failure", [None, requests.ReadTimeout("Read timed out.")], ids=["added", "answer lost"])
@pytest.mark.parametrize("top_up", ["decrement", "reconcile"])
async def test_a_top_up_makes_the_need_read_the_cart_again(db: AsyncSession, monkeypatch, top_up, failure):
    """The planner caches the cart for a minute; a need reckoned with the old one buys twice."""
    await _seed_tracked(db, barcode="b1", picnic_id="s100")
    client = FailingAdds({"s100": failure} if failure else {})
    still_cached = []
    add = client.add_product

    async def add_product(picnic_id, count=1):
        # Someone's read just before the add; the top-up's own reads don't go through the cache.
        await plan_ops.cart_and_orders(db, client, enabled=True)
        still_cached.append(plan_ops.live_cart_fresh())
        return await add(picnic_id, count=count)

    monkeypatch.setattr(client, "add_product", add_product)
    plan_ops.forget_live_cart()

    if top_up == "decrement":
        with pytest.raises(type(failure)) if failure else nullcontext():
            await check_and_enqueue(db, barcode="b1", new_quantity=0, picnic_client=client)
    else:
        await reconcile_all(db, client, lookup_delay_s=0)

    assert still_cached == [True]
    assert plan_ops.live_cart_fresh() is False


async def test_reconcile_aborts_when_the_cart_is_unreadable(db: AsyncSession):
    await _seed_tracked(db, barcode="b1", picnic_id="s100", min_quantity=2, target_quantity=5)

    class CartDown(FakePicnicClient):
        async def get_cart(self):
            raise RuntimeError("picnic down")

    client = CartDown()
    with pytest.raises(RuntimeError):
        await reconcile_all(db, client, lookup_delay_s=0)
    assert client.added_products == []



# ── Scheduled run ─────────────────────────────────────────────────────────


async def test_scheduled_run_commits_its_restocks():
    from app.services.restock_schedule import run_reconcile_once

    async with TestingSessionLocal() as session:
        await _seed_tracked(session, barcode="b1", picnic_id="s100", min_quantity=2, target_quantity=5)
        await session.commit()
    client = FakePicnicClient()

    summary = await run_reconcile_once(TestingSessionLocal, lambda: client)

    assert summary is not None and summary.added == [("Ja! Vollmilch 1 L", 5)]
    async with TestingSessionLocal() as session:
        logs = (await session.execute(select(InventoryLog))).scalars().all()
    assert [log.action for log in logs] == ["restock_auto"]


async def test_scheduled_run_survives_picnic_being_down():
    from app.services.restock_schedule import run_reconcile_once

    async with TestingSessionLocal() as session:
        await _seed_tracked(session, barcode="b1", picnic_id="s100")
        await session.commit()

    class CartDown(FakePicnicClient):
        async def get_cart(self):
            raise RuntimeError("picnic down")

    assert await run_reconcile_once(TestingSessionLocal, CartDown) is None


async def test_reconcile_looks_up_rule_lookalikes_first_within_the_limit(db: AsyncSession):
    """Bulk GTIN lookups get throttled by Picnic, so a run only does a few;
    the rows that look like a tracked product go first."""
    await _seed_tracked(db, barcode="picnic:s100", picnic_id="s100", name="Ja! Vollmilch 1 L")
    db.add_all([
        InventoryItem(barcode="8000270013122", name="Barilla Spaghetti", quantity=1),
        InventoryItem(barcode="4014400900057", name="Vollmilch", quantity=4),
    ])
    await db.flush()
    client = FakePicnicClient()

    summary = await reconcile_all(db, client, lookup_limit=1, lookup_delay_s=0)

    assert client.gtin_calls == ["4014400900057"]
    assert summary.resolved == 1
    assert client.added_products == []  # the 4 linked packs satisfy min 2


@pytest.mark.parametrize("barcode", ["4014400900057", "EIGEN-0001"])
async def test_reconcile_links_what_was_paired_despite_a_miss(db: AsyncSession, barcode):
    """Pairings from before the import wrote links itself."""
    await _seed_tracked(db, barcode="picnic:s100", picnic_id="s100", min_quantity=2, target_quantity=5)
    db.add_all([
        PicnicProduct(picnic_id="s100", ean=barcode, name="Ja! Vollmilch 1 L"),
        PicnicEanLink(ean=barcode, picnic_id=None),
        InventoryItem(barcode=barcode, name="Milch", quantity=4),
    ])
    await db.flush()
    client = FakePicnicClient()

    summary = await reconcile_all(db, client, lookup_limit=0, lookup_delay_s=0)

    assert (client.gtin_calls, client.added_products, summary.resolved) == ([], [], 1)
    assert (await db.get(PicnicEanLink, barcode)).picnic_id == "s100"


@pytest.mark.parametrize("reconciled", [False, True])
@pytest.mark.parametrize("barcode,looked_up", [
    ("4388844006529", False), ("4388844006529", True), ("EIGEN-BUTTER", False),
])
async def test_the_right_pairing_repairs_a_wrong_one(db: AsyncSession, barcode, looked_up, reconciled):
    """The milk (s100) of one delivery was matched to the butter by mistake, the
    butter (s200) of the next one is matched to it rightly."""
    client = FakePicnicClient()
    client.deliveries_summary = []
    client.delivery_details["del-2"] = client.delivery_details["del-1"]
    milk = await _seed_tracked(db, barcode="picnic:s100", picnic_id="s100", min_quantity=1, target_quantity=2)
    db.add(InventoryItem(barcode=barcode, name="Butter", quantity=4))
    if looked_up:  # Picnic does not know the EAN
        db.add(PicnicEanLink(ean=barcode, picnic_id=None))
    await db.commit()

    for delivery, picnic_id in (("del-1", "s100"), ("del-2", "s200")):
        decision = ImportDecision(picnic_id=picnic_id, action="match_existing", target_barcode=barcode)
        await commit_import_decisions(db, client, delivery, [decision])
        await db.commit()
        if reconciled and picnic_id == "s100":
            await reconcile_all(db, client, lookup_delay_s=0)
            await db.commit()
            assert client.added_products == []  # the butter still counts as milk

    assert await linked_quantity(db, milk) == 0
    products = (await db.execute(select(PicnicProduct.picnic_id, PicnicProduct.ean))).all()
    assert sorted(products) == [("s100", None), ("s200", barcode)]  # what the next import suggests

    butter = await resolve_known(db, barcode)
    await _seed_tracked(db, barcode=barcode, picnic_id=butter.picnic_id, min_quantity=8, target_quantity=9)
    await reconcile_all(db, client, lookup_delay_s=0)
    assert client.added_products == [("s100", 2), ("s200", 9 - 4 - 2 - 1)]


async def test_catalog_known_eans_do_not_count_against_the_limit(db: AsyncSession):
    await _seed_tracked(db, barcode="picnic:s100", picnic_id="s100")
    db.add_all([
        PicnicProduct(picnic_id="s100", ean="4014400900057", name="Ja! Vollmilch 1 L"),
        InventoryItem(barcode="4014400900057", name="Milch", quantity=4),
        InventoryItem(barcode="8000270013122", name="Spaghetti", quantity=1),
    ])
    await db.flush()
    client = FakePicnicClient()

    summary = await reconcile_all(db, client, lookup_limit=1, lookup_delay_s=0)

    assert client.gtin_calls == ["8000270013122"]
    assert summary.resolved == 2



# ── Review fixes ──────────────────────────────────────────────────────────


def _seed_delivered(client: FakePicnicClient, picnic_id: str, qty: int, *, hours_ago: float) -> None:
    from datetime import UTC, datetime, timedelta

    start = (datetime.now(UTC) - timedelta(hours=hours_ago)).isoformat()
    _seed_pending_delivery(client, picnic_id, qty)
    client.deliveries_summary[0]["status"] = "COMPLETED"
    client.deliveries_summary[0]["delivery_time"] = {"start": start, "end": start}


async def test_just_delivered_goods_count_as_incoming(db: AsyncSession):
    """Delivered but not scanned in yet: the reconcile must not reorder it."""
    await _seed_tracked(db, barcode="b1", picnic_id="s100", min_quantity=2, target_quantity=5)
    client = FakePicnicClient()
    _seed_delivered(client, "s100", 5, hours_ago=2)

    summary = await reconcile_all(db, client, lookup_delay_s=0)

    assert summary.added == []
    assert client.added_products == []


async def test_delivery_older_than_a_day_is_not_incoming(db: AsyncSession):
    await _seed_tracked(db, barcode="b1", picnic_id="s100", min_quantity=2, target_quantity=5)
    client = FakePicnicClient()
    _seed_delivered(client, "s100", 5, hours_ago=30)

    await reconcile_all(db, client, lookup_delay_s=0)

    assert client.added_products == [("s100", 5)]


async def test_imported_delivery_is_not_incoming_any_more(db: AsyncSession):
    from app.models.picnic import PicnicDeliveryImport

    await _seed_tracked(db, barcode="b1", picnic_id="s100", min_quantity=2, target_quantity=5)
    db.add(PicnicDeliveryImport(delivery_id="del-pending-1", item_count=1))
    await db.flush()
    client = FakePicnicClient()
    _seed_delivered(client, "s100", 5, hours_ago=2)

    await reconcile_all(db, client, lookup_delay_s=0)

    assert client.added_products == [("s100", 5)]


async def test_unreadable_delivery_detail_skips(db: AsyncSession, through_the_queue):
    """An open delivery we can't read might already carry the product."""
    await _seed_tracked(db, barcode="b1", picnic_id="s100", min_quantity=2, target_quantity=5)
    await db.commit()
    client = FakePicnicClient()
    _seed_pending_delivery(client, "s100", 3)
    await _nothing_while_unreadable(through_the_queue, client, "get_delivery", then=2)


async def test_decrement_never_looks_up_live(db: AsyncSession):
    """Request paths only use stored links (a bulk import would burst)."""
    await _seed_tracked(db, barcode="picnic:s100", picnic_id="s100")
    client = FakePicnicClient()

    result = await check_and_enqueue(db, barcode="4014400900057", new_quantity=0, picnic_client=client)

    assert result is None
    assert client.gtin_calls == []


async def test_reconcile_stops_lookups_after_the_first_failure(db: AsyncSession):
    await _seed_tracked(db, barcode="b9", picnic_id="s900", name="Nudeln", min_quantity=0, target_quantity=1)
    db.add_all([
        InventoryItem(barcode="1111111111111", name="Kaffee", quantity=1),
        InventoryItem(barcode="2222222222222", name="Tee", quantity=1),
    ])
    await db.flush()

    class Throttled(FakePicnicClient):
        async def gtin_picnic_id(self, ean):
            self.gtin_calls.append(ean)
            raise RuntimeError("HTTP_429")

    client = Throttled()
    summary = await reconcile_all(db, client, lookup_delay_s=0)

    assert len(client.gtin_calls) == 1
    assert summary.resolved == 0
    assert await db.get(PicnicEanLink, "1111111111111") is None
    assert await db.get(PicnicEanLink, "2222222222222") is None


async def test_reconcile_goes_on_after_a_database_error(db: AsyncSession, monkeypatch):
    """A link that can't be stored costs that one link, not the rest of the run."""
    await _seed_tracked(db, barcode="b1", picnic_id="s100")
    db.add_all([
        InventoryItem(barcode="b8", name="Brot", quantity=1),
        InventoryItem(barcode="b9", name="Reis", quantity=1),
        PicnicProduct(picnic_id="s9", ean="b9", name="Reis"),  # known, so linked without asking Picnic
    ])
    await db.commit()
    link_ean = restock.link_ean

    async def broken(db, client, ean):
        if ean == "b8":
            db.add(InventoryItem(barcode="b8", name="Brot", quantity=1))  # there is one already
            await db.flush()
        return await link_ean(db, client, ean)

    monkeypatch.setattr(restock, "link_ean", broken)
    summary = await reconcile_all(db, FakePicnicClient(), lookup_delay_s=0)

    assert (summary.resolved, summary.added) == (1, [("Ja! Vollmilch 1 L", 5)])


async def test_reconcile_skips_a_rule_whose_lookalike_is_unlinked(db: AsyncSession):
    """'Vollmilch' is probably the rule's product; until it's linked the
    rule's stock is unknown, so don't top it up."""
    await _seed_tracked(db, barcode="picnic:s100", picnic_id="s100", name="Ja! Vollmilch 1 L")
    db.add(InventoryItem(barcode="4014400900057", name="Vollmilch", quantity=4))
    await db.flush()
    client = FakePicnicClient()

    summary = await reconcile_all(db, client, lookup_limit=0, lookup_delay_s=0)

    assert summary.skipped == ["Ja! Vollmilch 1 L"]
    assert client.added_products == []


async def test_reconcile_without_rules_spends_no_lookups(db: AsyncSession):
    db.add(InventoryItem(barcode="4014400900057", name="Milch", quantity=1))
    await db.flush()
    client = FakePicnicClient()

    summary = await reconcile_all(db, client, lookup_delay_s=0)

    assert summary.checked == 0
    assert client.gtin_calls == []


async def test_reconcile_keeps_an_equivalent_link_and_counts_it(db: AsyncSession):
    """REWE carrots the groomer counts as Picnic's: never looked up again, never wiped."""
    long_ago = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=60)
    await _seed_tracked(db, barcode="picnic:s300", picnic_id="s300", name="Bio Möhren",
                        min_quantity=2, target_quantity=3)
    db.add(InventoryItem(barcode="4388844006529", name="REWE Bio Möhren", quantity=2))
    db.add(PicnicEanLink(ean="4388844006529", picnic_id="s300", source="equivalent",
                         checked_at=long_ago, equivalent_checked_at=long_ago))
    await db.flush()
    client = FakePicnicClient()

    summary = await reconcile_all(db, client, lookup_delay_s=0)

    assert client.gtin_calls == [] and client.added_products == []
    assert summary.skipped == []
    link = await db.get(PicnicEanLink, "4388844006529")
    assert (link.picnic_id, link.source) == ("s300", "equivalent")


async def test_check_and_enqueue_holds_the_lock_from_the_look_to_the_add(db: AsyncSession):
    await _seed_tracked(db, barcode="b1", picnic_id="s100")
    locked = []

    class Client(FakePicnicClient):
        async def get_cart(self):
            locked.append(restock.restock_lock.locked())
            return await super().get_cart()

        async def add_product(self, picnic_id, count=1):
            locked.append(restock.restock_lock.locked())
            return await super().add_product(picnic_id, count)

    await check_and_enqueue(db, barcode="b1", new_quantity=0, picnic_client=Client())

    assert locked == [True, True]
    assert not restock.restock_lock.locked()


@pytest.mark.parametrize("answer_lost", [False, True])
@pytest.mark.parametrize("by", ["one rule", "reconcile"])
async def test_a_top_up_makes_every_cart_read_before_it_an_old_one(db: AsyncSession, by, answer_lost):
    """Also one that ended in an error: Picnic may have done it all the same."""
    await _seed_tracked(db, barcode="b1", picnic_id="s100")
    client = FakePicnicClient()
    if answer_lost:
        client.raise_on_add["s100"] = "no answer"
    before = plan_ops.cart_generation()

    if by == "reconcile":
        await reconcile_all(db, client, lookup_delay_s=0)
    elif answer_lost:
        with pytest.raises(RuntimeError):
            await check_and_enqueue(db, barcode="b1", new_quantity=0, picnic_client=client)
    else:
        await check_and_enqueue(db, barcode="b1", new_quantity=0, picnic_client=client)

    assert plan_ops.cart_generation() == before + 1


async def test_add_rule_and_change_rule_leave_cart_and_commit_to_the_caller(db: AsyncSession):
    rule = TrackedProduct(barcode="b1", picnic_id="s100", name="Milch", min_quantity=2, target_quantity=4)
    await add_rule(db, rule)
    assert (rule.barcode, rule.name, rule.created_at is not None) == ("b1", "Milch", True)

    await change_rule(db, rule, min_quantity=3, target_quantity=6)
    assert (rule.min_quantity, rule.target_quantity, rule.updated_at is not None) == (3, 6, True)

    await db.rollback()
    assert (await db.execute(select(TrackedProduct))).scalars().all() == []
