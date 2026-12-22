"""The link's commands and the Picnic pace: ass3 waits 15 s for an answer, so a
command that gets no slot in time is not carried out, and says so; one that has
something to say without Picnic says that. Nor does it hold up the commands
behind it.
"""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime

import httpx
import pytest
from sqlalchemy import select

from app.models.cat import CatFood
from app.models.picnic import PicnicEanLink, PicnicProduct
from app.models.tracked_product import TrackedProduct
from app.services import ass3_essen, ass3_link, plan_ops, restock_queue
from app.services.ass3_link import Ass3Link
from app.services.cart_claim import claim_cart
from app.services.picnic.client import PicnicAPIError
from app.services.picnic.pacing import PacedPicnic, pacer
from tests.conftest import TestingSessionLocal
from tests.fixtures.picnic.fake_client import FakePicnicClient
from tests.services.picnic.test_paced_client import Till
from tests.test_ass3_link import Ass3Stub, _cmd, _row, _seed_milk, _settings

NEEDS = {"start": "2026-12-21", "end": "2026-12-27"}
#: Every command that asks Picnic while ass3 waits.
ASKS_PICNIC = [
    ("cart_get", {}),
    ("cart_set", {"picnic_id": "s1", "count": 1, "seen": 0}),
    ("cart_clear", {"seen": [{"picnic_id": "s1", "count": 1}]}),
    ("slots_get", {}),
    ("slot_set", {"slot_id": "slot-1", "seen": None}),
    ("orders_get", {}),
    ("import_get", {"delivery_id": "del-1"}),
    ("import_commit", {"delivery_id": "del-1", "lines": [
        {"picnic_id": "s100", "action": "new", "count": 2}, {"picnic_id": "s200", "action": "skip", "count": 1}]}),
    ("cart_add", {"picnic_id": "s1", "count": 1}),
    ("cart_remove", {"picnic_id": "s1", "count": 1}),
    ("picnic_search", {"q": "milch"}),
    ("rule_put", {"barcode": "4014400900057", "min_quantity": 1, "target_quantity": 2}),
    ("refresh", {}),
    ("needs_get", NEEDS),
    ("needs_to_cart", {"items": [{"picnic_id": "s1", "count": 1}]}),
]
#: Those with something to say without Picnic: the need without cart and orders, and
#: a snapshot of everything else.
ANSWERS_ANYWAY = {"needs_get", "refresh"}


def _commands(commands):
    return pytest.mark.parametrize("action, args", commands, ids=[name for name, _ in commands])


asks_picnic = _commands(ASKS_PICNIC)
needs_picnic = _commands([command for command in ASKS_PICNIC if command[0] not in ANSWERS_ANYWAY])


@pytest.fixture
def till() -> Till:
    till = Till()
    till.delivery_slots_raw = {"delivery_slots": [{
        "slot_id": "slot-1", "window_start": "2026-12-23T18:00:00+01:00", "window_end": "2026-12-23T19:00:00+01:00"}]}
    return till


@pytest.fixture
def stub() -> Ass3Stub:
    return Ass3Stub()


@pytest.fixture
async def link(stub, till, monkeypatch):
    monkeypatch.setattr(restock_queue, "RESTOCK_SETTLE_S", 0)
    monkeypatch.setattr(pacer, "gap_s", 0)
    monkeypatch.setattr(ass3_link, "SLOT_WAIT_S", 0.3)
    plan_ops.forget_live_cart()
    link = Ass3Link(
        _settings(),
        session_factory=TestingSessionLocal,
        picnic_factory=lambda: PacedPicnic(till, "link"),
        transport=httpx.MockTransport(stub.handler),
        today=lambda: date(2026, 12, 21),
    )
    yield link
    await link.aclose()
    plan_ops.forget_live_cart()


@asynccontextmanager
async def _somebody_asks_picnic(seconds: float | None = None):
    """The slot is taken meanwhile, or for that long."""
    async def hold() -> None:
        async with pacer.slot("groomer.search"):
            taken.set()
            await (asyncio.Event().wait() if seconds is None else asyncio.sleep(seconds))

    taken = asyncio.Event()
    holding = asyncio.create_task(hold())
    await taken.wait()
    try:
        yield
    finally:
        holding.cancel()
        await asyncio.wait([holding])


async def _a_need_from_a_while_ago(monkeypatch) -> None:
    """needs_to_cart reads the cart again when the need is older."""
    async with TestingSessionLocal() as db:
        await plan_ops.cart_and_orders(db, Till(), enabled=True)
    read_at, *counted_with = plan_ops._live
    monkeypatch.setattr(plan_ops, "_live", (read_at - plan_ops.LIST_MAX_AGE - 1, *counted_with))


def test_the_wait_is_shorter_than_ass3s():
    assert ass3_link.SLOT_WAIT_S == 8


@needs_picnic
async def test_without_a_slot_in_time_the_command_is_expired(link, till, monkeypatch, action, args):
    await _a_need_from_a_while_ago(monkeypatch)
    async with _somebody_asks_picnic():
        async with asyncio.timeout(2):
            assert await link.execute(_cmd(action, args)) == {"id": "c1", "ok": False, "error": "expired"}
    await asyncio.sleep(0.02)
    assert till.asked == []
    assert not link._picnic_commands and not link._need_reads       # what was not sent does not count


async def test_a_rule_without_a_slot_leaves_nothing_behind(link, till):
    """Neither the rule nor a word about the barcode, so the next try asks again."""
    rule_put = _cmd("rule_put", dict(ASKS_PICNIC)["rule_put"])
    async with _somebody_asks_picnic():
        assert (await link.execute(rule_put))["error"] == "expired"
    async with TestingSessionLocal() as db:
        for table in (TrackedProduct, PicnicProduct, PicnicEanLink):
            assert (await db.execute(select(table))).all() == []
    assert (await link.execute(rule_put))["ok"]
    assert till.asked[0] == "get_article_by_gtin"


@pytest.mark.parametrize("action, args, left", [
    ("scan_in", {"barcode": "b1", "count": 2}, 5),
    ("scan_out", {"barcode": "b1", "count": 2}, 1),
    ("item_create", {"name": "Quittengelee", "count": 1}, 3),
    # About a barcode that is known: only a live lookup needs Picnic.
    ("rule_put", {"barcode": "b1", "min_quantity": 1, "target_quantity": 9,
                  "seen": {"min_quantity": 2, "target_quantity": 5}}, 3),
])
async def test_a_booking_never_waits_for_a_slot(link, till, action, args, left):
    """It leaves the product short, but the restock is not the booking's to wait for."""
    await _seed_milk(3)
    if action != "rule_put":
        args = args | {"op": "one-and-the-same"}
    async with _somebody_asks_picnic():
        async with asyncio.timeout(0.25):       # less than SLOT_WAIT_S here
            first = await link.execute(_cmd(action, args))
            again = await link.execute(_cmd(action, args))
        assert first["ok"] and again["ok"], (first, again)
        assert again["data"] == first["data"] | ({"replayed": True} if "op" in args else {})
        assert (await _row("b1")).quantity == left
        assert till.asked == []


@pytest.mark.parametrize("held_for, expires_in", [(None, 60), (0.05, 0.02)], ids=["no slot", "too late"])
async def test_a_need_without_a_slot_is_counted_without_the_cart(link, till, monkeypatch, held_for, expires_in):
    """The apps show it, and refuse to put it into the cart."""
    await _a_need_from_a_while_ago(monkeypatch)
    async with _somebody_asks_picnic(held_for):
        result = await link.execute(_cmd("needs_get", NEEDS, expires_in=expires_in))
        assert result["ok"], result
        assert result["data"]["picnic_live"] is False
        assert result["data"]["picnic_error"] == (
            "Picnic ist gerade beschäftigt — Korb und Bestellungen sind nicht abgezogen.")
    assert till.asked == []
    assert not link._need_reads                 # what was not sent does not count
    sent = await link.execute(_cmd("needs_to_cart", ASKS_PICNIC[-1][1]))
    assert (sent["ok"], sent["error"]) == (False, "cart_unknown")


@needs_picnic
async def test_a_command_that_expires_while_it_waits_is_not_sent(link, till, monkeypatch, action, args):
    """It has its slot in time, but ass3 has given up."""
    await _a_need_from_a_while_ago(monkeypatch)
    async with _somebody_asks_picnic(0.05):
        result = await link.execute(_cmd(action, args, expires_in=0.02))
    assert result == {"id": "c1", "ok": False, "error": "expired"}
    assert till.asked == []


@asks_picnic
async def test_with_a_short_wait_it_is_carried_out(link, till, monkeypatch, action, args):
    async with _somebody_asks_picnic(0.02):
        if action == "needs_to_cart":
            await link.execute(_cmd("needs_get", NEEDS))
        result = await link.execute(_cmd(action, args))
    assert result["ok"], result


@asynccontextmanager
async def _somebody_queues_up(till: Till, after: str):
    """During `after`, the first time it is asked, somebody else asks for a slot, and
    would never give it back."""
    async def hold() -> None:
        async with pacer.slot("groomer.search"):
            await asyncio.Event().wait()

    async def ask(*args, **kwargs):
        if not waiting:
            waiting.append(asyncio.create_task(hold()))
            await asyncio.sleep(0)
        return await answer(till, *args, **kwargs)

    waiting, answer = [], getattr(FakePicnicClient, after)
    setattr(till, after, ask)
    try:
        yield
    finally:
        for task in waiting:
            task.cancel()
        assert waiting, f"{after} was not asked"


@pytest.mark.parametrize("action, change", [
    ("cart_add", "add_product"), ("cart_remove", "remove_product"), ("cart_clear", "clear_cart"),
    ("cart_set", "get_cart"),       # compared with a cart that nobody can change before the add
])
async def test_a_change_is_read_back_in_the_same_turn(link, till, action, change):
    """During a groomer's run somebody always queues up. If the read-back went behind
    them, nearly every tap in the apps would end in „changed but unreadable“."""
    till.cart_items = {"s1": 3}
    async with _somebody_queues_up(till, change):
        args = {"seen": [{"picnic_id": "s1", "count": 3}]} if action == "cart_clear" else {
            "picnic_id": "s1", "count": 1} | ({"seen": 3} if action == "cart_set" else {})
        result = await link.execute(_cmd(action, args))
    assert result["ok"], result
    left = {"cart_add": [4], "cart_remove": [2], "cart_clear": [], "cart_set": [1]}[action]
    assert [item["count"] for item in result["data"].get("cart", result["data"])["items"]] == left


def _two_orders(till: Till) -> None:
    till.deliveries_summary = [{"delivery_id": f"d{n}", "status": "CURRENT"} for n in (1, 2)]
    till.delivery_details = {f"d{n}": {"orders": []} for n in (1, 2)}


async def test_a_need_is_read_in_one_turn(link, till):
    _two_orders(till)
    async with _somebody_queues_up(till, "get_cart"):
        result = await link.execute(_cmd("needs_get", NEEDS))
    assert (result["data"]["picnic_live"], result["data"]["picnic_error"]) == (True, None)
    assert till.asked == ["get_cart", "get_deliveries", "get_delivery", "get_delivery"]


async def test_a_refresh_reads_everything_in_one_turn(link, stub, till):
    _two_orders(till)
    async with _somebody_queues_up(till, "get_cart"):
        assert (await link.execute(_cmd("refresh")))["ok"]
    assert "cart" in stub.snapshots[0]
    assert [order["id"] for order in stub.snapshots[0]["orders"]] == ["d1", "d2"]


@pytest.mark.parametrize("action, args, limit, expires_in", [
    ("refresh", {}, 0.05, 60),
    ("refresh", {}, 5, 0.05),
    ("cart_add", {"picnic_id": "s1", "count": 1}, 0.05, 60),        # the push after it; the next poll waits
], ids=["time is up", "ass3 has given up", "after a command"])
async def test_a_snapshot_ends_when_picnic_hangs(link, stub, till, monkeypatch, action, args, limit, expires_in):
    """One delivery after the other, each for seconds: the commands behind would wait for all
    of them. What there is goes out, but not half of the orders."""
    monkeypatch.setattr(ass3_link, "PICNIC_LIMIT_S", limit)
    _two_orders(till)
    till.cart_items = {"s1": 1}
    deliveries: list[str] = []

    async def slow(delivery_id):
        deliveries.append(delivery_id)
        await asyncio.sleep(0.1)
        return {"orders": []}

    till.get_delivery = slow
    stub.commands = [_cmd(action, args, expires_in=expires_in)]
    await link.poll_once()
    assert stub.results[0]["ok"]
    assert deliveries == ["d1"]
    [snapshot] = stub.snapshots
    assert "orders" not in snapshot
    assert [item["picnic_id"] for item in snapshot["cart"]["items"]] == ["s1"]
    link._last_picnic_fetch -= ass3_link.PICNIC_FETCH_MIN_GAP_S                 # a minute later
    assert link._picnic_push_due()


async def test_the_look_before_a_cart_job_is_one_turn(link, till, monkeypatch):
    await _a_need_from_a_while_ago(monkeypatch)
    async with _somebody_queues_up(till, "get_cart"):
        async with asyncio.timeout(2):
            result = await link.execute(_cmd("needs_to_cart", ASKS_PICNIC[-1][1]))
    assert result["ok"], result
    await link._cart_task


async def test_the_loop_reads_in_several_turns(link, stub, till):
    """Nobody waits for it, so whoever asks meanwhile goes first."""
    async with _somebody_queues_up(till, "get_cart"):
        pushing = asyncio.create_task(link.push_snapshot(picnic=True))
        await asyncio.sleep(0.05)
        assert till.asked == ["get_cart"]
    await pushing
    assert "orders" in stub.snapshots[0]


@pytest.mark.parametrize("error, rests", [
    (RuntimeError("no answer"), False), (PicnicAPIError("HTTP_403", "Forbidden", status_code=403), True),
], ids=["no answer", "block"])
async def test_a_failed_read_back_is_made_up_for(link, till, error, rests):
    """The apps show the cart from before; without this for up to half an hour."""
    async def fails():
        raise error

    till.get_cart = fails
    result = await link.execute(_cmd("cart_add", {"picnic_id": "s1", "count": 1}))
    assert result["error"] == "cart_changed_but_unreadable"
    assert till.cart_items == {"s1": 1}
    assert len(link._picnic_commands) == 1
    assert link._cart_outdated
    assert link._picnic_push_due() is not rests         # after a block not at once


async def test_a_cart_job_does_not_start_after_ass3_has_given_up(link, till, monkeypatch):
    """The look before the job was sent in time, but took its time."""
    await _a_need_from_a_while_ago(monkeypatch)

    async def slow():
        await asyncio.sleep(0.05)
        return {"items": []}

    till.get_cart = slow
    result = await link.execute(_cmd("needs_to_cart", ASKS_PICNIC[-1][1], expires_in=0.03))
    assert result["error"] == "expired"
    assert link._cart_job is None
    assert till.cart_items == {}


async def test_a_cart_job_is_never_started_and_called_expired(link, till, monkeypatch):
    """The wait was over, but the page has read the cart meanwhile, so it is known."""
    await _a_need_from_a_while_ago(monkeypatch)
    monkeypatch.setattr(plan_ops, "require_known_cart", lambda: None)
    async with _somebody_asks_picnic():
        result = await link.execute(_cmd("needs_to_cart", ASKS_PICNIC[-1][1]))
    assert result["error"] == "expired"
    assert link._cart_job is None and link._cart_task is None
    claim_cart("fill").release()


async def test_the_commands_behind_wait_no_longer_than_one(link, stub, till, monkeypatch):
    """Three want Picnic and get no slot; the scan behind them does not wait three times.
    Nor does the next poll wait for the push after them."""
    monkeypatch.setattr(ass3_link, "SLOT_WAIT_S", 0.6)
    await _seed_milk(9)
    async with TestingSessionLocal() as db:
        food = CatFood(name="Nassfutter", unit="g", amounts="[50]")
        db.add(food)
        await db.commit()
    stub.commands = [
        *(_cmd("cart_add", {"picnic_id": f"s{n}", "count": 1}, cmd_id=f"p{n}") for n in range(3)),
        _cmd("scan_out", {"barcode": "b1", "count": 1}, cmd_id="scan"),
        _cmd("cat_feed", {"food_id": food.id, "amount": 50}, cmd_id="cat"),
    ]
    async with _somebody_asks_picnic():
        started = asyncio.get_running_loop().time()
        await link.poll_once()
        took = asyncio.get_running_loop().time() - started

    assert [(r["id"], r["ok"]) for r in stub.results] == [
        ("p0", False), ("p1", False), ("p2", False), ("scan", True), ("cat", True),
    ]
    assert (await _row("b1")).quantity == 8
    assert 0.6 <= took < 1.2                    # one wait, not two or three
    assert till.asked == []


async def test_the_push_after_the_commands_does_not_wait_for_long_either(link, stub, till):
    """The next poll comes after it. What it wants to read, the snapshot loop reads."""
    stub.commands = [_cmd("cart_add", {"picnic_id": "s1", "count": 1})]
    async with _somebody_queues_up(till, "get_cart"):      # the read-back of the command
        async with asyncio.timeout(2):
            await link.poll_once()
    assert stub.results[0]["ok"]
    assert "cart" in stub.snapshots[0] and "orders" not in stub.snapshots[0]
    assert link._picnic_push_due()


async def test_a_snapshot_that_waits_for_picnic_holds_up_no_command(link, stub, till):
    async with TestingSessionLocal() as db:
        food = CatFood(name="Nassfutter", unit="g", amounts="[50]")
        db.add(food)
        await db.commit()
    async with _somebody_asks_picnic():
        pushing = asyncio.create_task(link.push_snapshot(picnic=True))      # as the snapshot loop does
        await asyncio.sleep(0.02)
        stub.commands = [_cmd("cat_feed", {"food_id": food.id, "amount": 50})]
        async with asyncio.timeout(2):
            await link.poll_once()
        assert len(stub.snapshots) == 1
        assert not pushing.done()
    await pushing
    assert "cart" in stub.snapshots[1]


async def test_a_refresh_without_a_slot_pushes_the_rest(link, stub, till):
    """And nobody asked Picnic, so it is not another half an hour until the next look."""
    await link.push_snapshot(picnic=True)
    link._last_picnic_fetch -= ass3_link.PICNIC_FETCH_MIN_GAP_S                 # a minute later
    assert not link._picnic_push_due()
    till.asked.clear()
    await _seed_milk(3)
    async with _somebody_asks_picnic():
        assert await link.execute(_cmd("refresh")) == {"id": "c1", "ok": True, "data": {}}
    snapshot = stub.snapshots[-1]
    assert [item["name"] for item in snapshot["inventory"]] == ["Milch"]
    assert "cart" not in snapshot
    assert till.asked == []
    assert link._picnic_push_due()


async def test_what_works_in_the_background_waits_as_long_as_it_takes(link, till):
    """A cart job was accepted long ago: its lines do not expire."""
    await link.execute(_cmd("needs_get", NEEDS))
    till.asked.clear()
    async with _somebody_asks_picnic(0.5):
        started = await link.execute(_cmd("needs_to_cart", ASKS_PICNIC[-1][1]))
        assert started["ok"]
        await link._cart_task
    assert till.cart_items == {"s1": 1}


# ── The cart in the apps ─────────────────────────────────────────────


async def _a_command(link, stub, till) -> None:
    stub.commands = [_cmd("cart_add", {"picnic_id": "s9", "count": 1})]
    await link.poll_once()


async def _a_cart_job(link, stub, till) -> None:
    await link.execute(_cmd("needs_get", NEEDS))
    assert (await link.execute(_cmd("needs_to_cart", {"items": [{"picnic_id": "s9", "count": 1}]})))["ok"]
    await link._cart_task


async def _the_restock(link, stub, till) -> None:
    async with TestingSessionLocal() as db:
        db.add(TrackedProduct(barcode="b9", picnic_id="s9", name="Milch", min_quantity=1, target_quantity=1))
        await db.commit()
    link._restock.note("b9")
    await link.restock_idle()


async def _the_page(link, stub, till) -> None:
    await till.add_product("s9")
    plan_ops.forget_live_cart()


async def _the_loop(link) -> None:
    await link.push_snapshot(picnic=True)


async def _a_refresh(link) -> None:
    assert (await link.execute(_cmd("refresh")))["ok"]


@pytest.mark.parametrize("reads, changes", [
    (_the_loop, _a_command), (_the_loop, _a_cart_job), (_the_loop, _the_restock), (_the_loop, _the_page),
    (_a_refresh, _a_cart_job), (_a_refresh, _the_restock), (_a_refresh, _the_page),
])
async def test_an_older_cart_never_follows_a_newer_one(link, stub, till, reads, changes):
    """The cart is read, then the orders; meanwhile somebody puts something in. What was
    read before that must not go to the apps after it."""
    link._picnic_factory = link._restock._picnic_factory = lambda: till         # nobody waits for a slot
    at_the_orders, go_on = asyncio.Event(), asyncio.Event()

    async def get_deliveries():
        if not at_the_orders.is_set():
            at_the_orders.set()
            await go_on.wait()
        return []

    till.deliveries_summary = []
    till.get_deliveries = get_deliveries
    reading = asyncio.create_task(reads(link))
    await at_the_orders.wait()
    await changes(link, stub, till)
    go_on.set()
    await reading

    def carts() -> list[list[str]]:
        return [[item["picnic_id"] for item in s["cart"]["items"]] for s in stub.snapshots if "cart" in s]

    assert all("s9" in cart for cart in carts()), carts()
    assert "orders" in stub.snapshots[-1]       # nothing is wrong with those

    link._last_picnic_fetch -= ass3_link.PICNIC_FETCH_MIN_GAP_S                 # a minute later
    assert link._picnic_push_due()
    await link.push_snapshot(picnic=True)
    assert carts()[-1] == ["s9"]


async def test_a_refresh_keeps_a_cart_that_was_changed_before_its_turn(link, stub, till):
    """What it reads then is the new cart."""
    async with _somebody_asks_picnic(0.1):
        refreshing = asyncio.create_task(link.execute(_cmd("refresh")))
        await asyncio.sleep(0.03)
        await _the_page(link, stub, till)
        assert (await refreshing)["ok"]
    assert [item["picnic_id"] for item in stub.snapshots[-1]["cart"]["items"]] == ["s9"]
    assert not link._cart_outdated


async def _a_job_is_blocked(link, monkeypatch) -> None:
    """A cart job ends because Picnic refuses everything: the link leaves it alone."""
    async def run_cart_job(job, lines, **_):
        job.reason = ass3_essen.BLOCKED

    monkeypatch.setattr(ass3_essen, "run_cart_job", run_cart_job)
    job = ass3_essen.CartJob(id="1", total=1, started_at=datetime.now(UTC))
    await link._work_cart_job(job, [], claim_cart("fill"), 0.0)


@pytest.mark.parametrize("held_for", [None, 0.1], ids=["no slot", "a slot right after the block"])
async def test_a_refresh_that_waited_keeps_the_rest_after_a_block(link, till, monkeypatch, held_for):
    async with _somebody_asks_picnic(held_for):
        refreshing = asyncio.create_task(link.execute(_cmd("refresh")))
        await asyncio.sleep(0.03)
        await _a_job_is_blocked(link, monkeypatch)
        assert (await refreshing)["ok"]
    assert till.asked == []
    link._last_picnic_fetch -= ass3_link.PICNIC_FETCH_MIN_GAP_S                 # a minute later
    assert not link._picnic_push_due()
    link._last_picnic_fetch -= ass3_link.PICNIC_PUSH_EVERY_S                    # half an hour later
    assert link._picnic_push_due()


async def test_a_read_that_is_out_of_date_keeps_the_rest_after_a_block(link, till, monkeypatch):
    """The job has added some lines before the block, so the cart that was read is not
    pushed; but nor is it read again soon."""
    async def changed_and_blocked():
        plan_ops.forget_live_cart()
        await _a_job_is_blocked(link, monkeypatch)
        return []

    till.get_deliveries = changed_and_blocked
    await link.push_snapshot(picnic=True)
    link._last_picnic_fetch -= ass3_link.PICNIC_FETCH_MIN_GAP_S
    assert not link._picnic_push_due()
