"""Several people at one proposal card, and a scanner beside it.

SQLite locks the whole file and never shows what happens here, so these need a
throwaway Postgres: TEST_POSTGRES_URL=postgresql+asyncpg://...
"""

import asyncio
import os
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import tests.test_assistant_proposals as cards
from app.database import Base
from app.models import Dish, Person
from app.models.assistant import AssistantProposal
from app.services import restock_queue
from app.services.assistant import proposals
from app.services.assistant.proposals import (
    ProposalConflict,
    dismiss_proposal,
    propose_cart,
    propose_plan_entries,
    propose_restock_rule,
    propose_stock_change,
)
from app.services.cart_claim import claim_cart
from app.services.inventory_ops import item_for_update, scan_out_one
from app.services.tracked_products import add_rule
from tests.test_assistant_proposals import (  # noqa: F401 - pytest finds the fixtures here
    THURSDAY,
    Shop,
    _add,
    _cart_args,
    _error,
    _item,
    _logs,
    _plan,
    _plan_args,
    _product,
    _rule,
    _rule_args,
    _rules,
    _stock,
    _stock_args,
    _stored,
    _tap,
    ctx,
    db,
    groomer_runs,
    noon,
    queue,
)

pytestmark = pytest.mark.skipif(
    "TEST_POSTGRES_URL" not in os.environ, reason="needs a throwaway Postgres"
)

#: Longer than anything here takes unless it hangs; the scanner gives up after 5 s.
HANGS = 10


@pytest.fixture
def shop() -> Shop:
    return Shop()


@pytest_asyncio.fixture(autouse=True)
async def sessions(monkeypatch, page_queue):
    """Everything the other file's helpers do happens on Postgres, also the restock."""
    engine = create_async_engine(os.environ["TEST_POSTGRES_URL"], pool_size=10)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(cards, "TestingSessionLocal", sessions)
    yield sessions
    await page_queue.aclose()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


async def _dismiss(proposal_id: int = 1) -> AssistantProposal:
    async with cards.TestingSessionLocal() as db:
        return await dismiss_proposal(db, proposal_id)


async def _scan_out(barcode: str, queue) -> int:
    """As the scanner's endpoint: book, commit, and only then the restock."""
    async with cards.TestingSessionLocal() as db:
        scanned = await scan_out_one(db, barcode)
        await db.commit()
    queue.note(barcode)
    return scanned.remaining_quantity


async def _at_once(*calls) -> tuple[list[AssistantProposal], list[str]]:
    """The cards that came back, and what the others were told."""
    ended = await asyncio.wait_for(asyncio.gather(*calls, return_exceptions=True), HANGS)
    told = [end for end in ended if isinstance(end, BaseException)]
    assert all(isinstance(end, ProposalConflict) for end in told), told
    return [end for end in ended if end not in told], [str(end) for end in told]


async def _until_blocked(sessions, by: int = 1) -> None:
    """Until so many wait for a row that somebody else has locked."""
    waiting = text("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'")
    async with asyncio.timeout(HANGS), sessions() as db:
        while await db.scalar(waiting) < by:
            await db.rollback()  # the view stands still within a transaction
            await asyncio.sleep(0.01)


async def test_of_several_taps_at_once_one_carries_the_card_out(ctx, shop, queue):
    await _add(_item("401", "Milch", 3), _rule("401", "s100", "Milch", 2, 6), _item("402", "Reis", 9))
    await propose_stock_change(ctx, _stock_args(("401", 0)))
    await propose_stock_change(ctx, _stock_args(("402", 8)))
    await propose_plan_entries(ctx, _plan_args({}, {"title": "Reste"}))
    shop.calls.clear()

    for proposal_id in (1, 2, 3):
        done, told = await _at_once(*(_tap(proposal_id) for _ in range(5)))
        assert [p.status for p in done] == ["done"]
        assert told == ["Schon erledigt."] * 4

    await queue.idle()
    assert shop.calls == ["cart", "deliveries", "add s100"]
    assert await _stock() == {"401": 0, "402": 8}
    assert [log.quantity_after for log in await _logs("remove")] == [0, 8]
    assert [entry.title for entry in await _plan()] == ["Raclette", "Reste"]


async def test_a_card_is_carried_out_or_put_aside_never_both(ctx):
    rounds = range(1, 13)
    await _add(*(_item(f"4{n:02}", f"Ware {n}", 3) for n in rounds))
    for n in rounds:
        await propose_stock_change(ctx, _stock_args((f"4{n:02}", 1)))

    for n in rounds:
        both = [_tap(n), _dismiss(n)]
        (p,), told = await _at_once(*(both if n % 2 else reversed(both)))

        assert told == ["Schon erledigt."]
        assert (await _stored(n)).status == p.status
        assert (await _stock())[f"4{n:02}"] == {"done": 1, "dismissed": 3}[p.status]


async def test_dismissing_a_card_being_carried_out_comes_too_late(ctx, sessions, monkeypatch):
    await _add(_item("402", "Salz", 9))
    await propose_stock_change(ctx, _stock_args(("402", 5)))
    apply_decrement, dismissals = proposals.apply_decrement, []

    async def meanwhile(*args, **kwargs):
        dismissals.append(asyncio.create_task(_dismiss()))
        await _until_blocked(sessions)  # it waits for how this ends
        return await apply_decrement(*args, **kwargs)

    monkeypatch.setattr(proposals, "apply_decrement", meanwhile)

    assert (await _tap()).status == "done"
    with pytest.raises(ProposalConflict, match="^Schon erledigt.$"):
        await asyncio.wait_for(dismissals[0], HANGS)
    assert (await _stored()).status == "done"


@pytest.mark.parametrize("kind", ["stock", "rule"])
async def test_nothing_stays_locked_while_somebody_fills_the_cart(ctx, shop, queue, kind, monkeypatch):
    """The scanner sends again after 5 s: a row locked for longer is scanned out twice."""
    await _add(
        _product("s100", "Vollmilch"), _item("401", "Milch", 3), _rule("401", "s100", "Milch", 2, 6),
        _item("402", "Salz", 9),
    )
    if kind == "stock":
        await propose_stock_change(ctx, _stock_args(("401", 1), ("402", 5)))
    else:
        await propose_restock_rule(ctx, _rule_args(4, 6, barcode="401"))
    shop.calls.clear()

    monkeypatch.setattr(restock_queue, "RESTOCK_BUSY_PAUSE_S", 0.01)  # its tries outlast this test
    with claim_cart("fill"):  # the planner, for a whole cart
        async with asyncio.timeout(1):
            assert (await _tap()).status == "done"
        await asyncio.sleep(0.1)  # the queue is on it, and waits for the cart
        async with cards.TestingSessionLocal() as other:
            for table in ("assistant_proposals", "inventory", "tracked_products"):
                await other.execute(text(f"SELECT 1 FROM {table} FOR UPDATE NOWAIT"))
        async with asyncio.timeout(1):
            for barcode in ("401", "402"):
                await _scan_out(barcode, queue)
        assert shop.calls == []

    await asyncio.wait_for(queue.idle(), HANGS)
    left = {"stock": {"401": 0, "402": 4}, "rule": {"401": 2, "402": 8}}[kind]
    assert await _stock() == left
    assert len(await _logs("scan-out")) == 2
    assert shop.added_products == [("s100", 6 - left["401"])]  # once, for card and scan together


async def test_a_scan_out_during_a_card_waits_and_counts_from_there(ctx, shop, queue, sessions, monkeypatch):
    await _add(_item("401", "Milch", 9), _rule("401", "s100", "Milch", 5, 8))
    await propose_stock_change(ctx, _stock_args(("401", 5)))
    shop.calls.clear()
    apply_decrement, scans = proposals.apply_decrement, []

    async def meanwhile(*args, **kwargs):
        scans.append(asyncio.create_task(_scan_out("401", queue)))
        await _until_blocked(sessions)
        return await apply_decrement(*args, **kwargs)

    monkeypatch.setattr(proposals, "apply_decrement", meanwhile)

    done = await asyncio.wait_for(_tap(), HANGS)

    assert done.result["summary"] == "1 von 1 im Bestand geändert."  # 5 is still enough
    assert await asyncio.wait_for(scans[0], HANGS) == 4
    assert [(log.quantity_before, log.quantity_after) for log in await _logs("remove", "scan-out")] == [
        (9, 5), (5, 4),
    ]
    await queue.idle()
    assert shop.added_products == [("s100", 4)]


async def test_a_card_after_a_scan_out_sees_what_it_left(ctx, shop, queue, sessions):
    await _add(_item("401", "Milch", 2), _item("402", "Salz", 9))
    await propose_stock_change(ctx, _stock_args(("401", 0), ("402", 5)))

    async with sessions() as scanner:
        await scan_out_one(scanner, "401")
        tap = asyncio.create_task(_tap())
        await _until_blocked(sessions)
        await scanner.commit()

    done = await asyncio.wait_for(tap, HANGS)
    assert [line["message"] for line in done.result["lines"]] == [
        "Bestand hat sich inzwischen geändert (jetzt 1).", "9 → 5.",
    ]
    assert await _stock() == {"401": 1, "402": 5}


@pytest.mark.parametrize("held", ["row", "rule"])
async def test_a_card_gives_up_on_what_stays_locked_and_can_be_tapped_again(ctx, sessions, held):
    """Whoever has it may take long. A card must not hold its other rows meanwhile."""
    await _add(_item("401", "Milch", 3), _rule("401", "s100", "Milch", 1, 6), _item("402", "Salz", 9))
    if held == "row":
        await propose_stock_change(ctx, _stock_args(("401", 2), ("402", 5)))
    else:
        await _add(_product("s100", "Vollmilch"))
        await propose_restock_rule(ctx, _rule_args(barcode="401"))

    async with sessions() as other:
        if held == "row":
            await item_for_update(other, "402")
        else:
            await other.execute(text("SELECT 1 FROM tracked_products FOR UPDATE"))
        with pytest.raises(ProposalConflict, match="^Daran ändert sich gerade etwas. Tipp gleich"):
            await asyncio.wait_for(_tap(), 3)
    waiting = await _stored()
    assert (waiting.status, waiting.decided_at) == ("pending", None)
    assert await _stock() == {"401": 3, "402": 9}
    assert await _rules() == {"401": ("s100", 1, 6)}

    assert (await _tap()).status == "done"


async def test_a_rule_changed_during_a_card_keeps_the_later_change(ctx, sessions, monkeypatch):
    await _add(_product("s100", "Vollmilch"), _rule("401", "s100", "Milch", 1, 6))
    await propose_restock_rule(ctx, _rule_args(2, 8, picnic_id="s100"))
    change_rule, changes = proposals.change_rule, []

    async def on_the_page() -> None:
        async with sessions() as other:
            await other.execute(text("UPDATE tracked_products SET min_quantity = 5"))
            await other.commit()

    async def meanwhile(*args, **kwargs):
        changes.append(asyncio.create_task(on_the_page()))
        await _until_blocked(sessions)
        return await change_rule(*args, **kwargs)

    monkeypatch.setattr(proposals, "change_rule", meanwhile)

    assert (await _tap()).status == "done"
    await asyncio.wait_for(changes[0], HANGS)
    assert await _rules() == {"401": ("s100", 5, 8)}


async def test_cards_with_the_same_rows_in_another_order_do_not_block_each_other(ctx):
    barcodes = [f"4{n:02}" for n in range(10)]
    await _add(*(_item(barcode, "Ware", 9) for barcode in barcodes))
    for order in (barcodes, barcodes[::-1]) * 3:
        await propose_stock_change(ctx, _stock_args(*((barcode, 5) for barcode in order)))

    done, told = await _at_once(*(_tap(n) for n in range(1, 7)))

    assert told == []
    assert sorted(p.status for p in done) == ["done"] + ["failed"] * 5


async def test_a_rule_made_in_the_same_moment_wins(ctx, shop, monkeypatch):
    await _add(_product("s100", "Vollmilch"))
    await propose_restock_rule(ctx, _rule_args(picnic_id="s100"))

    async def somebody_was_faster(db, rule):
        await _add(_rule("picnic:s100", "s100", "Milch", 1, 2))
        await add_rule(db, rule)

    monkeypatch.setattr(proposals, "add_rule", somebody_was_faster)

    done = await _tap()

    assert (done.status, done.result["summary"]) == ("failed", "Regel hat sich inzwischen geändert.")
    assert await _rules() == {"picnic:s100": ("s100", 1, 2)}


async def test_a_card_waits_for_a_rule_that_somebody_is_just_making(ctx, sessions, queue):
    """On another barcode of the product, so no key of the table stops the second one."""
    await _add(_product("s100", "Vollmilch"))
    await propose_restock_rule(ctx, _rule_args(picnic_id="s100"))
    async with sessions() as somebody:
        await add_rule(somebody, _rule("401", "s100", "Milch", 1, 2))
        tap = asyncio.create_task(_tap())
        await _until_blocked(sessions)
        await somebody.commit()
    done = await asyncio.wait_for(tap, HANGS)
    assert (done.status, done.result["summary"]) == ("failed", "Regel hat sich inzwischen geändert.")
    assert await _rules() == {"401": ("s100", 1, 2)}


async def test_a_dish_or_person_deleted_in_the_same_moment_fails_its_line_alone(ctx, monkeypatch):
    await _add(Dish(name="Raclette"), Dish(name="Fondue"), Person(name="Alex"))
    await propose_plan_entries(ctx, _plan_args(
        {"dish_id": 1, "person_ids": []}, {"title": "Reste", "person_ids": [1]},
        {"dish_id": 2, "title": "Fondue", "person_ids": []},
    ))
    place_entry = proposals.plan_ops.meal_plan.place_entry
    gone = [(Dish, 1), (Person, 1)]

    async def after_the_look(*args):
        if gone:
            await cards._delete(*gone.pop(0))
        return await place_entry(*args)

    monkeypatch.setattr(proposals.plan_ops.meal_plan, "place_entry", after_the_look)

    done = await _tap()

    assert [line["ok"] for line in done.result["lines"]] == [False, False, True]
    assert [entry.title for entry in await _plan()] == ["Fondue"]


async def test_what_postgres_refuses_never_gets_there(ctx):
    """NUL, half of a surrogate pair and numbers too large for a column are errors of
    the database driver, which would end the whole answer."""
    await _add(_product("s100", "Vollmilch"), _item("401", "Milch", 3), Dish(name="Raclette"))
    for bad in cards.UNUSABLE:
        for call in (
            propose_cart(ctx, _cart_args((bad, 1))), propose_stock_change(ctx, _stock_args((bad, 1))),
            propose_restock_rule(ctx, _rule_args(barcode=bad)),
            propose_restock_rule(ctx, _rule_args(picnic_id=bad)),
        ):
            assert await _error(call)
        await propose_cart(ctx, _cart_args(("s100", 1), title=bad))
        await propose_stock_change(ctx, _stock_args(("401", 0), summary=bad))
        await propose_plan_entries(ctx, _plan_args(
            {"dish_id": 2**40}, {"dish_id": -2**40}, {"title": bad}, {"day": THURSDAY + timedelta(days=1)},
            summary=bad,
        ))
    # The later cards for the same day replaced the first plan card.
    assert [(await _tap(n)).status for n in (5, 6)] == ["done", "done"]
    assert [entry.title for entry in await _plan()] == ["Raclette"]
