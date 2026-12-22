"""The assistant's proposals: what a card says, and what a tap on it carries out.

Claude proposes in one session, a person taps in another, as in the add-on.
Picnic is a fake that writes down what it is asked.
"""

import asyncio
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest
import pytest_asyncio
import requests
from sqlalchemy import event, make_url, select, text

from app.database import Base
from app.models import (
    Dish,
    InventoryItem,
    InventoryLog,
    MealPlanEntry,
    Person,
    PicnicEanLink,
    PicnicProduct,
    TrackedProduct,
)
from app.models.assistant import AssistantProposal, AssistantThread, AssistantTurn
from app.schemas.planner import EntryIn
from app.services import plan_ops, restock_queue
from app.services.assistant import proposals
from app.services.assistant.args import (
    ProposeCartArgs,
    ProposePlanArgs,
    ProposeRuleArgs,
    ProposeStockArgs,
)
from app.services.assistant.context import ToolContext, ToolError, TurnBudget
from app.services.assistant.limits import (
    MAX_CARD_SUMMARY,
    MAX_CARD_TITLE,
    MAX_CART_LINES,
    MAX_ENTRY_NOTE,
    MAX_ENTRY_TITLE,
    MAX_PLAN_ENTRIES,
    MAX_REASON,
    MAX_STOCK_CHANGES,
    PLAN_DAYS_AHEAD,
    PROPOSAL_TTL,
)
from app.services.assistant.picnic_reads import UNAVAILABLE_PRICE_CENTS, AssistantPicnic, rest
from app.services.assistant.proposals import (
    ProposalConflict,
    ProposalGone,
    apply_proposal,
    card,
    dismiss_proposal,
    propose_cart,
    propose_plan_entries,
    propose_restock_rule,
    propose_stock_change,
)
from app.services.cart_claim import claim_cart
from app.services.groomer import runner
from app.services.picnic.pacing import GAP_S, SEARCH_WINDOW_S, PicnicPacer
from tests.conftest import TEST_DATABASE_URL, TestingSessionLocal, engine
from tests.fixtures.picnic.fake_client import FakePicnicClient
from tests.test_assistant_picnic_tools import Clock

#: 13:00 in Berlin, a Monday.
NOW = datetime(2026, 12, 21, 12, 0)
TODAY = date(2026, 12, 21)
THURSDAY = date(2026, 12, 24)

#: What Postgres cannot store: the NUL character, and half of a surrogate pair.
UNUSABLE = ["Ra\x00clette", "Ra\ud83dclette"]

HINT = "Nichts ist passiert. Die Karte zeigt den Vorschlag; erst ein Tippen führt ihn aus."


class Shop(FakePicnicClient):
    """The fake client, writing down every request; `down` makes them all fail."""

    def __init__(self) -> None:
        super().__init__()
        self.deliveries_summary = []
        self.calls: list[str] = []
        self.down: BaseException | None = None

    async def _asked(self, what: str) -> None:
        self.calls.append(what)
        if self.down is not None:
            raise self.down

    async def get_cart(self):
        await self._asked("cart")
        return await super().get_cart()

    async def get_deliveries(self):
        await self._asked("deliveries")
        return await super().get_deliveries()

    async def add_product(self, picnic_id, count=1):
        await self._asked(f"add {picnic_id}")
        return await super().add_product(picnic_id, count)


@pytest.fixture(autouse=True)
def noon(monkeypatch):
    monkeypatch.setattr(proposals, "utc_now", lambda: NOW)


@pytest.fixture(autouse=True)
def groomer_runs(monkeypatch) -> list[str]:
    runs: list[str] = []
    monkeypatch.setattr(runner, "request_run", runs.append)
    return runs


@pytest.fixture
def shop() -> Shop:
    return Shop()


@pytest.fixture(autouse=True)
def queue(page_queue, shop, monkeypatch) -> restock_queue.RestockQueue:
    """The restock queue of page and scanner, without its waits, filling the cart of
    `shop`; `await queue.idle()` until it is through."""
    monkeypatch.setattr(proposals, "get_assistant_picnic", object)  # there is an account
    for wait in ("RESTOCK_SETTLE_S", "RESTOCK_PAUSE_S", "RESTOCK_BUSY_PAUSE_S"):
        monkeypatch.setattr(restock_queue, wait, 0)
    monkeypatch.setattr(page_queue, "_picnic_factory", lambda: shop)
    monkeypatch.setattr(page_queue, "_sessions", lambda: TestingSessionLocal())
    return page_queue


@pytest_asyncio.fixture
async def db():
    async with TestingSessionLocal() as session:
        yield session


@pytest_asyncio.fixture
async def ctx(db, shop) -> ToolContext:
    """An answer under way in thread 1; `ctx.events` is what the page was sent."""
    clock = Clock()
    db.add(AssistantThread(title="Einkauf"))
    await db.flush()
    db.add(AssistantTurn(thread_id=1, question="?", status="running"))
    await db.commit()
    events: list[tuple[str, dict]] = []
    ctx = ToolContext(
        db=db, thread_id=1, turn_id=1, tool_use_id="toolu_01",
        picnic=AssistantPicnic(
            shop, pacer=PicnicPacer(GAP_S, SEARCH_WINDOW_S, clock=clock, sleep=clock.sleep), clock=clock,
        ),
        readonly=None, budget=TurnBudget(), now=NOW, emit=lambda kind, data: events.append((kind, data)),
    )
    ctx.events = events
    return ctx


async def _add(*rows) -> None:
    async with TestingSessionLocal() as db:
        db.add_all(rows)
        await db.commit()


async def _delete(model, key) -> None:
    async with TestingSessionLocal() as db:
        await db.delete(await db.get(model, key))
        await db.commit()


async def _stored(proposal_id: int = 1) -> AssistantProposal | None:
    async with TestingSessionLocal() as db:
        return await db.get(AssistantProposal, proposal_id)


async def _stock() -> dict[str, int]:
    async with TestingSessionLocal() as db:
        return dict((await db.execute(select(InventoryItem.barcode, InventoryItem.quantity))).all())


async def _set_quantity(barcode: str, quantity: int) -> None:
    async with TestingSessionLocal() as db:
        item = await db.scalar(select(InventoryItem).where(InventoryItem.barcode == barcode))
        item.quantity = quantity
        await db.commit()


async def _logs(*actions: str) -> list[InventoryLog]:
    async with TestingSessionLocal() as db:
        rows = await db.scalars(select(InventoryLog).order_by(InventoryLog.id))
        return [row for row in rows if row.action in actions]


async def _plan() -> list[MealPlanEntry]:
    async with TestingSessionLocal() as db:
        return list(await db.scalars(
            select(MealPlanEntry).order_by(MealPlanEntry.day, MealPlanEntry.position)
        ))


async def _rules() -> dict[str, tuple[str, int, int]]:
    async with TestingSessionLocal() as db:
        return {r.barcode: (r.picnic_id, r.min_quantity, r.target_quantity)
                for r in await db.scalars(select(TrackedProduct))}


def _no_fill(proposal_id: int) -> None:
    raise AssertionError("only a cart card starts the cart job")


async def _tap(proposal_id: int = 1, start=_no_fill) -> AssistantProposal:
    async with TestingSessionLocal() as db:
        return await apply_proposal(db, proposal_id, start_cart_fill=start)


async def _error(call) -> str:
    with pytest.raises(ToolError) as raised:
        await call
    return str(raised.value)


async def _household() -> dict[str, list]:
    """Every row of every table but the proposals."""
    async with TestingSessionLocal() as db:
        return {
            table.name: (await db.execute(table.select())).all()
            for table in Base.metadata.sorted_tables if table.name != "assistant_proposals"
        }


def _product(picnic_id: str, name: str, price: int | None = 109, unit: str = "1 l") -> PicnicProduct:
    return PicnicProduct(picnic_id=picnic_id, name=name, unit_quantity=unit, last_price_cents=price)


def _item(barcode: str, name: str, quantity: int) -> InventoryItem:
    return InventoryItem(barcode=barcode, name=name, quantity=quantity)


def _rule(barcode: str, picnic_id: str, name: str, low: int, target: int) -> TrackedProduct:
    return TrackedProduct(barcode=barcode, picnic_id=picnic_id, name=name, min_quantity=low,
                          target_quantity=target)


def _cart_args(*lines: tuple[str, int], title: str = "Bestellung", **line) -> ProposeCartArgs:
    return ProposeCartArgs(title=title, lines=[
        {"picnic_id": picnic_id, "count": count, "reason": f"Grund {picnic_id}", **line}
        for picnic_id, count in lines
    ])


def _plan_args(*entries: dict, summary: str = "Heiligabend") -> ProposePlanArgs:
    return ProposePlanArgs(summary=summary, entries=[
        {"day": THURSDAY, "slot": "abend", "title": "Raclette", **entry} for entry in entries
    ])


def _stock_args(*changes: tuple[str, int], summary: str = "Milch ist leer",
                reason: str = "leer") -> ProposeStockArgs:
    return ProposeStockArgs(summary=summary, changes=[
        {"barcode": barcode, "new_quantity": quantity, "reason": reason} for barcode, quantity in changes
    ])


def _rule_args(low: int = 2, target: int = 4, reason: str = "ständig leer", **which) -> ProposeRuleArgs:
    return ProposeRuleArgs(min_quantity=low, target_quantity=target, reason=reason, **which)


# ── Proposing ────────────────────────────────────────────────────────


async def test_proposing_changes_nothing_but_the_proposal_table(ctx, shop):
    await _add(
        _product("s100", "Vollmilch"), _item("401", "Milch", 2), _rule("401", "s100", "Milch", 2, 4),
        _product("s200", "Hafermilch"), Person(name="Sam"), Dish(name="Raclette"),
    )
    before = await _household()

    answers = [
        await propose_cart(ctx, _cart_args(("s100", 2))),
        await propose_plan_entries(ctx, _plan_args({"dish_id": 1}, {"title": "Reste"})),
        await propose_stock_change(ctx, _stock_args(("401", 0))),
        await propose_restock_rule(ctx, _rule_args(picnic_id="s200")),
    ]

    of_cart = {"line_count": 1, "total_cents": 218, "unavailable": []}
    assert answers == [
        {"proposal_id": n, "status": "wartet", "hinweis": HINT, "rejected": [], **more}
        for n, more in ((1, of_cart), (2, {}), (3, {}), (4, {}))
    ]
    assert await _household() == before
    assert shop.added_products == []
    stored = [await _stored(n) for n in (1, 2, 3, 4)]
    assert [(p.kind, p.status, p.result, p.decided_at) for p in stored] == [
        (kind, "pending", None, None) for kind in ("cart", "plan", "stock", "rule")
    ]
    assert {(p.thread_id, p.turn_id, p.tool_use_id, p.expires_at) for p in stored} == {
        (1, 1, "toolu_01", NOW + PROPOSAL_TTL)
    }
    assert ctx.events == [("proposal", card(p)) for p in stored]
    assert [data["button"] for _, data in ctx.events] == [
        "In den Warenkorb", "In den Plan", "Bestand ändern", "Regel anlegen",
    ]


async def test_nothing_valid_is_an_error_with_every_reason(ctx):
    await _add(_product("s100", "Vollmilch"))

    assert await _error(propose_cart(ctx, _cart_args(("s999", 1), ("s100", 0), ("s999", 2)))) == (
        "Das Picnic-Produkt s999 ist nicht bekannt; es muss erst gesucht werden. "
        "„Vollmilch“: Die Menge muss zwischen 1 und 24 liegen, nicht 0."
    )
    for empty in (
        propose_cart(ctx, _cart_args()), propose_plan_entries(ctx, _plan_args()),
        propose_stock_change(ctx, _stock_args()),
    ):
        assert await _error(empty) == "Der Vorschlag ist leer."
    assert await _stored() is None
    assert ctx.events == []


async def test_a_line_with_too_long_a_text_is_left_out(ctx):
    await _add(_product("s100", "Vollmilch"), _item("401", "Milch", 3), _item("402", "Reis", 3))
    long = "x" * (MAX_REASON + 1)
    fits = {"title": "x" * MAX_ENTRY_TITLE, "note": " " + "y" * MAX_ENTRY_NOTE}

    answer = await propose_plan_entries(ctx, _plan_args(
        fits, {"title": "x" * 200_000}, {"note": "y" * (MAX_ENTRY_NOTE + 1)},
    ))
    assert [row["why"] for row in answer["rejected"]] == [
        "Der Titel ist zu lang (200000 Zeichen, höchstens 120).",
        "Die Notiz ist zu lang (301 Zeichen, höchstens 300).",
    ]
    assert max(len(row["key"]) for row in answer["rejected"]) <= 100  # Claude need not read it all again
    entries = (await _stored()).payload["entries"]
    assert [(e["title"], e["note"]) for e in entries] == [(fits["title"], fits["note"].strip())]

    reason = "Die Begründung ist zu lang (301 Zeichen, höchstens 300)."
    cart, stock = _cart_args(("s100", 1), reason=long), _stock_args(("401", 0), reason=long)
    assert await _error(propose_cart(ctx, cart)) == f"„Vollmilch“: {reason}"
    assert await _error(propose_stock_change(ctx, stock)) == f"„Milch“: {reason}"
    assert await _error(propose_restock_rule(ctx, _rule_args(picnic_id="s100", reason=long))) == reason


@pytest.mark.parametrize("bad", UNUSABLE)
async def test_a_line_with_unusable_characters_is_left_out(ctx, bad):
    """Stored as JSON they would pass, and then every tap on the card would fail."""
    await _add(_product("s100", "Vollmilch"), _item("401", "Milch", 3))
    unusable = "enthält Zeichen, die sich nicht speichern lassen."

    answer = await propose_plan_entries(ctx, _plan_args(
        {"note": "erste\nzweite Zeile"}, {"title": bad}, {"note": bad},
    ))
    assert answer["rejected"] == [
        {"key": "2026-12-24 abend Raclette", "why": f"{what} {unusable}"}
        for what in ("Der Titel", "Die Notiz")
    ]
    assert (await _stored()).payload["entries"][0]["note"] == "erste\nzweite Zeile"

    reason = f"Die Begründung {unusable}"
    cart, stock = _cart_args(("s100", 1), reason=bad), _stock_args(("401", 0), reason=bad)
    assert await _error(propose_cart(ctx, cart)) == f"„Vollmilch“: {reason}"
    assert await _error(propose_stock_change(ctx, stock)) == f"„Milch“: {reason}"
    assert await _error(propose_restock_rule(ctx, _rule_args(picnic_id="s100", reason=bad))) == reason
    # Nor may the answer about an id nobody knows carry them on.
    assert await _error(propose_cart(ctx, _cart_args((bad, 1)))) == (
        "Das Picnic-Produkt Raclette ist nicht bekannt; es muss erst gesucht werden.")
    assert await _error(propose_stock_change(ctx, _stock_args((bad, 1)))) == (
        "Einen Artikel mit dem Barcode Raclette gibt es nicht.")
    assert await _error(propose_restock_rule(ctx, _rule_args(barcode=bad))) == f"Der Barcode {unusable}"
    assert await _error(propose_restock_rule(ctx, _rule_args(picnic_id=bad))) == (
        f"Die Picnic-Nummer {unusable}")


async def test_the_heading_of_a_card_is_shortened_not_refused(ctx):
    await _add(_product("s100", "Vollmilch"), _item("401", "Milch", 3))
    long = " Vor\x00rat\ud83d " + "x" * 5000

    await propose_cart(ctx, _cart_args(("s100", 1), title=long))
    await propose_plan_entries(ctx, _plan_args({}, summary=long))
    await propose_stock_change(ctx, _stock_args(("401", 0), summary=long))

    for n, name, limit in ((1, "title", MAX_CARD_TITLE), (2, "summary", MAX_CARD_SUMMARY),
                           (3, "summary", MAX_CARD_SUMMARY)):
        heading = (await _stored(n)).payload[name]
        assert (len(heading), heading[:10], heading[-2:]) == (limit, "Vorrat xxx", "x…")


async def test_what_a_rejection_repeats_is_short(ctx):
    await _add(_product("s100", "Vollmilch"), _item("401", "Milch", 3))
    long = "9" * 200_000

    cart = await propose_cart(ctx, _cart_args(("s100", 1), (long, 1)))
    stock = await propose_stock_change(ctx, _stock_args(("401", 0), (long, 1)))

    for (row,) in (cart["rejected"], stock["rejected"]):
        assert len(row["key"]) <= 100 and len(row["why"]) <= 200
    assert len(await _error(propose_restock_rule(ctx, _rule_args(picnic_id=long)))) <= 200


# ── The cart card ────────────────────────────────────────────────────


async def test_cart_proposal_takes_names_and_prices_from_the_catalog(ctx, shop):
    shop.cart_items = {"s100": 1}
    await _add(
        _product("s100", "Vollmilch", 109), _product("s200", "Felix", 749, "12 x 85 g"),
        _product("s300", "Bananen", None),
    )

    await propose_cart(ctx, _cart_args(("s100", 2), ("s200", 1), ("s300", 3)))

    assert (await _stored()).payload == {
        "title": "Bestellung",
        "lines": [
            {"picnic_id": "s100", "name": "Vollmilch", "unit_quantity": "1 l", "count": 2,
             "price_cents": 109, "available": True, "in_cart_before": 1, "reason": "Grund s100"},
            {"picnic_id": "s200", "name": "Felix", "unit_quantity": "12 x 85 g", "count": 1,
             "price_cents": 749, "available": True, "in_cart_before": 0, "reason": "Grund s200"},
            {"picnic_id": "s300", "name": "Bananen", "unit_quantity": "1 l", "count": 3,
             "price_cents": None, "available": True, "in_cart_before": 0, "reason": "Grund s300"},
        ],
        "rejected": [],
        "total_cents": 2 * 109 + 749,
    }


async def test_a_product_picnic_cannot_deliver_has_no_price_on_the_card(ctx):
    await _add(_product("s100", "Vollmilch", 109), _product("s200", "Hafermilch", UNAVAILABLE_PRICE_CENTS),
               _product("s300", "Bananen", None))

    answer = await propose_cart(ctx, _cart_args(("s100", 2), ("s200", 3), ("s300", 1), ("s999", 1)))

    payload = (await _stored()).payload
    assert [(line["available"], line["price_cents"]) for line in payload["lines"]] == [
        (True, 109), (False, None), (True, None),
    ]
    assert payload["total_cents"] == 218
    # Claude does not see the card: what it says of it stands in the answer.
    assert (answer["line_count"], answer["total_cents"]) == (3, 218)
    assert answer["unavailable"] == [{"picnic_id": "s200", "name": "Hafermilch"}]
    assert [row["key"] for row in answer["rejected"]] == ["s999"]


async def test_cart_proposal_rejects_unknown_ids_bad_counts_and_extra_lines(ctx):
    known = [f"s{n}" for n in range(100, 100 + MAX_CART_LINES + 3)]
    await _add(*(_product(picnic_id, f"Ware {picnic_id}") for picnic_id in known))
    zero, many, *good = known

    answer = await propose_cart(
        ctx, _cart_args(("s999", 1), (zero, 0), (many, 500), *((picnic_id, 1) for picnic_id in good))
    )

    payload = (await _stored()).payload
    assert [line["picnic_id"] for line in payload["lines"]] == good[:MAX_CART_LINES]
    assert answer["rejected"] == payload["rejected"]
    why = {row["key"]: row["why"] for row in answer["rejected"]}
    assert list(why) == ["s999", zero, many, good[-1]]
    assert why["s999"] == "Das Picnic-Produkt s999 ist nicht bekannt; es muss erst gesucht werden."
    assert why[zero] == f"„Ware {zero}“: Die Menge muss zwischen 1 und 24 liegen, nicht 0."
    assert why[many] == f"„Ware {many}“: Die Menge muss zwischen 1 und 24 liegen, nicht 500."
    assert "mehr als 40 Zeilen" in why[good[-1]]


async def test_the_same_product_twice_is_one_line(ctx):
    await _add(_product("s100", "Vollmilch", 100), _product("s200", "Reis", 200))

    answer = await propose_cart(
        ctx, _cart_args(("s100", 2), ("s200", 20), ("s100", 3), ("s200", 5))
    )

    payload = (await _stored()).payload
    assert [(line["picnic_id"], line["count"]) for line in payload["lines"]] == [("s100", 5), ("s200", 20)]
    assert payload["lines"][0]["reason"] == "Grund s100"  # said once, not twice
    assert payload["total_cents"] == 5 * 100 + 20 * 200
    assert answer["rejected"] == [
        {"key": "s200", "why": "„Reis“: Zusammen wären es 25; mehr als 24 je Produkt gehen nicht."}
    ]


async def test_reasons_put_together_stay_within_the_limit(ctx):
    await _add(_product("s100", "Vollmilch"))
    args = _cart_args(("s100", 1), ("s100", 1))
    args.lines[0].reason, args.lines[1].reason = "a" * 200, "b" * 200

    await propose_cart(ctx, args)

    (line,) = (await _stored()).payload["lines"]
    assert (line["count"], len(line["reason"]), line["reason"][198:204]) == (2, MAX_REASON, "aa; bb")


@pytest.mark.parametrize("why", ["not set up", "resting", "budget used up", "down"])
async def test_a_cart_nobody_can_read_is_unknown_and_not_empty(ctx, shop, why):
    await _add(_product("s100", "Vollmilch"))
    if why == "not set up":
        ctx = replace(ctx, picnic=None)
    elif why == "resting":
        rest()
    elif why == "budget used up":
        ctx.budget.picnic_reads = 99
    else:
        shop.down = requests.ReadTimeout("Read timed out.")

    await propose_cart(ctx, _cart_args(("s100", 1)))

    assert (await _stored()).payload["lines"][0]["in_cart_before"] is None


async def test_a_new_cart_proposal_supersedes_the_pending_one(ctx, db):
    await _add(
        _product("s100", "Vollmilch"), _item("401", "Milch", 2), AssistantThread(title="anderes"),
        AssistantTurn(thread_id=2, question="?", status="running"),
    )
    await propose_cart(replace(ctx, thread_id=2, turn_id=2), _cart_args(("s100", 1)))
    await propose_cart(ctx, _cart_args(("s100", 1)))
    await dismiss_proposal(db, 2)
    await propose_cart(ctx, _cart_args(("s100", 1)))
    await propose_stock_change(ctx, _stock_args(("401", 1)))

    await propose_cart(ctx, _cart_args(("s100", 2)))

    assert [(await _stored(n)).status for n in (1, 2, 3, 4, 5)] == [
        "pending", "dismissed", "superseded", "pending", "pending",
    ]
    with pytest.raises(ProposalConflict):
        await _tap(3)


# ── The plan card ────────────────────────────────────────────────────


async def test_plan_proposal_rejects_past_days_missing_dishes_and_unknown_persons(ctx):
    await _add(Person(name="Sam"), Dish(name="Raclette"), Dish(name="Lasagne", draft=True))
    last = TODAY + timedelta(days=PLAN_DAYS_AHEAD)

    answer = await propose_plan_entries(ctx, _plan_args(
        {"day": TODAY, "dish_id": 1},
        {"day": last},
        {"day": TODAY - timedelta(days=1)},
        {"day": last + timedelta(days=1)},
        {"dish_id": 7},
        {"dish_id": 2**40},
        {"dish_id": 2},
        {"person_ids": [1, 8, 9]},
        {"title": " "},
        {"servings": 0},
    ))

    assert [e["day"] for e in (await _stored()).payload["entries"]] == ["2026-12-21", "2027-01-11"]
    assert [row["why"] for row in answer["rejected"]] == [
        "Der 20.12.2026 ist schon vorbei.",
        "Der 12.01.2027 ist zu weit weg; planen geht bis zum 11.01.2027.",
        "Ein Gericht mit der Nummer 7 gibt es nicht.",
        "Ein Gericht mit der Nummer 1099511627776 gibt es nicht.",
        "Das Gericht „Lasagne“ ist selbst noch ein offener Vorschlag im Wochenplan.",
        "Eine Person mit der Nummer 8 gibt es nicht.",
        "Ohne Gericht braucht der Eintrag einen Titel.",
        "Die Portionen müssen zwischen 1 und 50 liegen, nicht 0.",
    ]
    assert answer["rejected"][0]["key"] == "2026-12-20 abend Raclette"


async def test_plan_card_names_dish_and_persons_as_the_planner_would_store_them(ctx):
    await _add(Person(name="Sam"), Person(name="Alex"), Dish(name="Raclette"))

    await propose_plan_entries(ctx, _plan_args(
        {"dish_id": 1, "title": "", "note": " früh anfangen ", "servings": 4},
        {"title": " Reste ", "person_ids": [1]},
        {"title": "Katzenabend", "person_ids": []},
    ))

    entries = (await _stored()).payload["entries"]
    assert entries[0] == {
        "day": "2026-12-24", "slot": "abend", "dish_id": 1, "dish_name": "Raclette",
        "title": "Raclette", "servings": 4, "person_ids": [2, 1], "person_names": ["Alex", "Sam"],
        "note": "früh anfangen",
    }
    assert [(e["title"], e["dish_id"], e["dish_name"], e["person_names"]) for e in entries[1:]] == [
        ("Reste", None, None, ["Sam"]), ("Katzenabend", None, None, []),
    ]


async def test_no_persons_said_means_everybody_and_an_empty_list_nobody(ctx):
    await _add(Person(name="Sam"), Person(name="Alex"))

    await propose_plan_entries(ctx, _plan_args(
        {"title": "eins"}, {"title": "zwei", "person_ids": None}, {"title": "drei", "person_ids": []},
    ))

    assert [e["person_names"] for e in (await _stored()).payload["entries"]] == [
        ["Alex", "Sam"], ["Alex", "Sam"], [],
    ]
    said = ProposePlanArgs.model_json_schema()["$defs"]["PlanEntryIn"]["properties"]["person_ids"]
    assert said["default"] is None
    assert said["description"] == "Wer mitisst: weglassen = alle, leere Liste = niemand."


async def test_the_same_entry_twice_is_one(ctx):
    answer = await propose_plan_entries(ctx, _plan_args(
        {}, {"note": "früh anfangen"}, {"title": " Raclette "}, {"slot": "mittag"},
    ))

    entries = (await _stored()).payload["entries"]
    assert [(e["slot"], e["note"]) for e in entries] == [
        ("abend", ""), ("abend", "früh anfangen"), ("mittag", ""),
    ]
    assert answer["rejected"] == [
        {"key": "2026-12-24 abend Raclette", "why": "Derselbe Eintrag steht schon auf der Karte."}
    ]


async def test_a_new_plan_card_replaces_the_waiting_ones_for_the_same_meal(ctx, db):
    friday = THURSDAY + timedelta(days=1)
    await _add(_product("s100", "Vollmilch"), AssistantThread(title="anderes"),
               AssistantTurn(thread_id=2, question="?", status="running"))
    await propose_plan_entries(replace(ctx, thread_id=2, turn_id=2), _plan_args({}))
    await propose_plan_entries(ctx, _plan_args({}, {"day": friday, "slot": "mittag"}))
    await propose_plan_entries(ctx, _plan_args({"slot": "mittag"}, {"day": friday}))  # other meals
    await propose_plan_entries(ctx, _plan_args({"slot": "frueh"}))
    await dismiss_proposal(db, 4)
    await propose_cart(ctx, _cart_args(("s100", 1)))

    await propose_plan_entries(ctx, _plan_args(
        {"title": "Fondue"}, {"title": "Brot", "slot": "frueh"},
    ))

    assert [(await _stored(n)).status for n in range(1, 7)] == [
        "pending", "superseded", "pending", "dismissed", "pending", "pending",
    ]
    with pytest.raises(ProposalConflict):
        await _tap(2)


async def test_a_waiting_plan_card_survives_an_update_that_gives_entries_a_new_field(ctx, monkeypatch):
    await propose_plan_entries(ctx, _plan_args({"servings": 3}))

    class LaterEntryIn(EntryIn):
        course: str = "main"

    monkeypatch.setattr(proposals, "EntryIn", LaterEntryIn)

    assert (await _tap()).status == "done"
    assert [(e.title, e.servings) for e in await _plan()] == [("Raclette", 3)]


async def test_a_plan_card_has_an_end(ctx):
    answer = await propose_plan_entries(ctx, _plan_args(
        *({"title": f"Gericht {n}"} for n in range(MAX_PLAN_ENTRIES + 1))
    ))

    assert len((await _stored()).payload["entries"]) == MAX_PLAN_ENTRIES
    assert [row["why"] for row in answer["rejected"]] == [
        "Auf eine Karte passen nicht mehr als 14 Einträge."
    ]


async def test_plan_apply_creates_real_entries_and_wakes_the_groomer_for_free_text(ctx, groomer_runs):
    await _add(
        Person(name="Sam"), Person(name="Alex"), Dish(name="Raclette"),
        MealPlanEntry(day=THURSDAY, slot="abend", title="Suppe"),
    )
    await propose_plan_entries(ctx, _plan_args(
        {"dish_id": 1, "servings": 4, "note": "früh anfangen"}, {"title": "Reste", "person_ids": [2]},
    ))
    assert groomer_runs == []

    done = await _tap()

    entries = await _plan()
    assert [(e.position, e.title, e.dish_id, e.servings, e.note, e.proposed) for e in entries] == [
        (0, "Suppe", None, None, "", False),
        (1, "Raclette", 1, 4, "früh anfangen", False),
        (2, "Reste", None, None, "", False),
    ]
    assert [[p.name for p in e.persons] for e in entries[1:]] == [["Alex", "Sam"], ["Alex"]]
    assert groomer_runs == ["entry"]
    assert (done.status, done.decided_at) == ("done", NOW)
    assert done.result == {
        "lines": [{"key": "0", "ok": True, "message": "Eingetragen für den 24.12.2026."},
                  {"key": "1", "ok": True, "message": "Eingetragen für den 24.12.2026."}],
        "summary": "2 von 2 im Wochenplan.",
    }
    stored = await _stored()
    assert (stored.status, stored.result, stored.reported_at) == ("done", done.result, None)


async def test_the_groomer_sleeps_on_when_every_entry_has_its_dish(ctx, groomer_runs):
    await _add(Dish(name="Raclette"))
    await propose_plan_entries(ctx, _plan_args({"dish_id": 1}))

    await _tap()

    assert groomer_runs == []


async def test_plan_lines_whose_dish_person_or_day_is_gone_fail_alone(ctx, monkeypatch):
    await _add(Person(name="Sam"), Person(name="Alex"), Dish(name="Raclette"), Dish(name="Fondue"))
    await propose_plan_entries(ctx, _plan_args(
        {"day": TODAY, "title": "Brot", "person_ids": []},
        {"dish_id": 1, "person_ids": []},
        {"title": "Reste", "person_ids": [2]},
        {"dish_id": 2, "person_ids": [1]},
    ))
    await _delete(Dish, 1)
    await _delete(Person, 2)
    monkeypatch.setattr(proposals, "utc_now", lambda: NOW + timedelta(hours=20))

    done = await _tap()

    assert [e.title for e in await _plan()] == ["Raclette"] == [
        line["title"] for line in done.payload["entries"][3:]
    ]
    assert done.status == "partial"
    assert [(line["ok"], line["message"]) for line in done.result["lines"]] == [
        (False, "Der Tag ist inzwischen vorbei."),
        (False, "Das Gericht gibt es nicht mehr."),
        (False, "Eine der Personen gibt es nicht mehr."),
        (True, "Eingetragen für den 24.12.2026."),
    ]
    assert done.result["summary"] == "1 von 4 im Wochenplan."


async def test_a_half_made_entry_is_taken_back_without_the_others(ctx, monkeypatch):
    create_entry = plan_ops.create_entry

    async def refuses_the_second(db, body):
        entry = await create_entry(db, body)
        if body.title == "zwei":
            raise plan_ops.NotFound("dish")  # after the entry is in the session and flushed
        return entry

    monkeypatch.setattr(plan_ops, "create_entry", refuses_the_second)
    await propose_plan_entries(ctx, _plan_args({"title": "eins"}, {"title": "zwei"}, {"title": "drei"}))

    done = await _tap()

    assert [(e.position, e.title) for e in await _plan()] == [(0, "eins"), (1, "drei")]
    assert done.status == "partial"


async def test_cards_go_by_the_link_not_by_the_catalog(ctx):
    """The catalog still has the butter's barcode at the milk (ean_links.stored_picnic_id)."""
    await _add(
        PicnicProduct(picnic_id="s100", name="Vollmilch", ean="401"), _product("s200", "Butter"),
        _item("401", "Butter", 3),
        PicnicEanLink(ean="401", picnic_id="s200", source="paired"), _rule("409", "s100", "Milch", 7, 9),
    )
    await propose_stock_change(ctx, _stock_args(("401", 0)))
    assert (await _stored(1)).payload["changes"][0]["restock_note"] is None

    await propose_restock_rule(ctx, _rule_args(2, 4, barcode="401"))
    rule = (await _stored(2)).payload
    assert (rule["picnic_id"], rule["name"], rule["before"]) == ("s200", "Butter", None)
    assert rule["restock_note"] is None         # its three packs count
    assert "anderes Picnic-Produkt" in await _error(
        propose_restock_rule(ctx, _rule_args(2, 4, barcode="401", picnic_id="s100")))


# ── The stock card ───────────────────────────────────────────────────


async def test_stock_proposal_notes_when_a_restock_rule_will_fill_the_cart(ctx):
    await _add(
        _item("401", "Milch", 3), _item("402", "Milch (anderer Hof)", 1),
        PicnicEanLink(ean="402", picnic_id="s100"), _rule("401", "s100", "Milch", 2, 6),
        _item("403", "Reis", 5), _rule("403", "s300", "Reis", 2, 4), _item("404", "Salz", 1),
    )

    await propose_stock_change(ctx, _stock_args(("401", 0), ("403", 2), ("404", 0)))

    payload = (await _stored()).payload
    assert payload["summary"] == "Milch ist leer"
    assert payload["changes"][0] == {
        "barcode": "401", "name": "Milch", "quantity_before": 3, "new_quantity": 0, "reason": "leer",
        # 1 of the other EAN stays: 6 - 1
        "restock_note": "Die Nachkauf-Regel legt danach bis zu 5 in den Warenkorb.",
    }
    assert [change["restock_note"] for change in payload["changes"][1:]] == [None, None]


async def test_the_restock_note_counts_the_whole_card(ctx):
    """Two EANs of one product: neither change alone gets below the minimum."""
    await _add(
        _item("401", "Milch", 2), _item("402", "Milch (anderer Hof)", 2),
        PicnicEanLink(ean="402", picnic_id="s100"), _rule("401", "s100", "Milch", 2, 6),
    )

    await propose_stock_change(ctx, _stock_args(("401", 0), ("402", 1)))

    assert [change["restock_note"] for change in (await _stored()).payload["changes"]] == [
        None, "Die Nachkauf-Regel legt danach bis zu 5 in den Warenkorb.",
    ]


async def test_no_restock_note_when_nothing_will_be_added(ctx):
    await _add(_item("401", "Milch", 0), _item("402", "Reis", 3), _rule("401", "s100", "Milch", 2, 6),
               _rule("402", "s200", "Reis", 2, 6))

    await propose_stock_change(ctx, _stock_args(("401", 1)))  # more never triggers a restock
    await propose_stock_change(replace(ctx, picnic=None), _stock_args(("402", 0)))

    for n in (1, 2):
        assert (await _stored(n)).payload["changes"][0]["restock_note"] is None


async def test_stock_proposal_rejects_what_does_not_fit(ctx):
    await _add(*(_item(f"4{n:02}", f"Ware {n}", 1) for n in range(MAX_STOCK_CHANGES + 4)))
    good = [(f"4{n:02}", 0) for n in range(3, MAX_STOCK_CHANGES + 4)]

    answer = await propose_stock_change(
        ctx, _stock_args(("999", 1), ("400", 1), ("401", -1), ("402", 100), *good, good[0])
    )

    assert len((await _stored()).payload["changes"]) == MAX_STOCK_CHANGES
    assert answer["rejected"] == [
        {"key": "999", "why": "Einen Artikel mit dem Barcode 999 gibt es nicht."},
        {"key": "400", "why": "„Ware 0“: Der Bestand ist schon 1."},
        {"key": "401", "why": "„Ware 1“: Der Bestand muss zwischen 0 und 99 liegen, nicht -1."},
        {"key": "402", "why": "„Ware 2“: Der Bestand muss zwischen 0 und 99 liegen, nicht 100."},
        {"key": good[-1][0], "why": "„Ware 23“: Auf eine Karte passen nicht mehr als 20 Änderungen."},
        {"key": "403", "why": "„Ware 3“ steht schon auf der Karte."},
    ]


async def test_a_stock_below_zero_is_shown_as_zero_and_compared_as_it_is(ctx):
    await _add(_item("401", "Milch", -1))

    await propose_stock_change(ctx, _stock_args(("401", 2)))

    assert (await _stored()).payload["changes"][0]["quantity_before"] == -1
    assert ctx.events[0][1]["payload"]["changes"][0]["quantity_before"] == 0
    done = await _tap()
    assert done.result["lines"] == [{"key": "401", "ok": True, "message": "0 → 2."}]
    assert await _stock() == {"401": 2}


async def test_stock_apply_logs_removal_as_consumption(ctx):
    await _add(_item("401", "Milch", 3), _item("402", "Reis", 1), _item("403", "Salz", 1))
    await propose_stock_change(ctx, _stock_args(("401", 1), ("402", 4), ("403", 0)))

    done = await _tap()

    assert await _stock() == {"401": 1, "402": 4}  # nothing tracks the salt: its row goes
    assert [(e.barcode, e.details, e.name, e.quantity_before, e.quantity_after)
            for e in await _logs("remove")] == [
        ("401", "Assistent: leer", "Milch", 3, 1), ("403", "Assistent: leer", "Salz", 1, 0),
    ]
    assert [(e.barcode, e.details, e.name, e.quantity_before, e.quantity_after)
            for e in await _logs("update")] == [("402", "Assistent: leer", "Reis", 1, 4)]
    assert done.status == "done"
    assert done.result == {
        "lines": [{"key": "401", "ok": True, "message": "3 → 1."},
                  {"key": "402", "ok": True, "message": "1 → 4."},
                  {"key": "403", "ok": True, "message": "1 → 0."}],
        "summary": "3 von 3 im Bestand geändert.",
    }


async def test_stock_apply_refuses_when_the_quantity_changed_meanwhile(ctx, shop, queue):
    await _add(_item("401", "Milch", 3), _rule("401", "s100", "Milch", 2, 6), _item("402", "Reis", 1))
    await propose_stock_change(ctx, _stock_args(("401", 0), ("402", 0)))
    await _set_quantity("401", 1)
    await _delete(InventoryItem, 2)
    shop.calls.clear()

    done = await _tap()

    assert done.status == "failed"
    assert [(line["ok"], line["message"]) for line in done.result["lines"]] == [
        (False, "Bestand hat sich inzwischen geändert (jetzt 1)."),
        (False, "Den Artikel gibt es nicht mehr."),
    ]
    assert done.result["summary"] == "0 von 2 im Bestand geändert."
    assert await _stock() == {"401": 1}
    assert await _logs("remove", "update") == []
    await queue.idle()
    assert shop.calls == []


async def test_a_stock_card_leaves_the_cart_to_the_restock_queue(ctx, shop, queue):
    """The one of page and scanner. The answer says what will happen."""
    await _add(
        _item("401", "Milch", 3), _rule("401", "s100", "Milch", 2, 6),
        _item("402", "Milch (anderer Hof)", 2), PicnicEanLink(ean="402", picnic_id="s100"),
        _item("403", "Reis", 2), _rule("403", "s300", "Reis", 2, 4),
        _item("404", "Kaffee", 9), _rule("404", "s400", "Kaffee", 1, 3),
        _item("405", "Salz", 0), _rule("405", "s500", "Salz", 5, 9),
    )
    shop.cart_items = {"s300": 1}
    await propose_stock_change(
        ctx, _stock_args(("401", 0), ("402", 1), ("403", 0), ("404", 8), ("405", 1))
    )
    shop.calls.clear()

    done = await _tap()

    assert shop.calls == []
    assert done.result == {
        "lines": [
            {"key": "401", "ok": True, "message": "3 → 0."},
            {"key": "402", "ok": True,
             "message": "2 → 1. Bis zu 5 werden gleich in den Warenkorb gelegt."},
            {"key": "403", "ok": True,
             "message": "2 → 0. Bis zu 4 werden gleich in den Warenkorb gelegt."},
            {"key": "404", "ok": True, "message": "9 → 8."},
            {"key": "405", "ok": True, "message": "0 → 1."},  # more never triggers a restock
        ],
        "summary": "5 von 5 im Bestand geändert. Bis zu 9 werden gleich in den Warenkorb gelegt.",
    }
    assert await _stock() == {"401": 0, "402": 1, "403": 0, "404": 8, "405": 1}

    await queue.idle()
    assert shop.added_products == [("s100", 5), ("s300", 3)]
    assert [(e.barcode, e.quantity_after) for e in await _logs("restock_auto")] == [("401", 1), ("403", 0)]


async def test_without_a_picnic_account_nothing_is_promised(ctx, queue, monkeypatch):
    await _add(_item("401", "Milch", 3), _rule("401", "s100", "Milch", 2, 6))
    await propose_stock_change(ctx, _stock_args(("401", 0)))
    monkeypatch.setattr(proposals, "get_assistant_picnic", lambda: None)

    done = await _tap()

    assert done.result["summary"] == "1 von 1 im Bestand geändert."


async def test_a_picnic_that_is_down_does_not_concern_the_card(ctx, shop, queue):
    await _add(_item("401", "Milch", 3), _rule("401", "s100", "Milch", 2, 6))
    await propose_stock_change(ctx, _stock_args(("401", 0)))
    shop.down = requests.ReadTimeout("Read timed out.")

    assert (await _tap()).status == "done"
    await queue.idle()

    assert await _stock() == {"401": 0}
    assert shop.added_products == []


async def test_a_card_is_done_or_still_waiting_never_half_way(ctx, shop, queue, monkeypatch):
    """Stopped at the last step before the commit: as if nobody had tapped."""
    await _add(_item("401", "Milch", 3), _rule("401", "s100", "Milch", 2, 6), _item("402", "Reis", 1))
    await propose_stock_change(ctx, _stock_args(("401", 0), ("402", 0)))
    before, seen = await _household(), []
    shop.calls.clear()

    async def dies(*args):
        seen.append((await _stored()).status)  # what the page would show now
        raise asyncio.CancelledError

    with monkeypatch.context() as dying:
        dying.setattr(proposals, "_low_rules", dies)
        with pytest.raises(asyncio.CancelledError):
            await _tap()

    assert seen == ["pending"]
    waiting = await _stored()
    assert (waiting.status, waiting.decided_at, waiting.result) == ("pending", None, None)
    assert await _household() == before
    await queue.idle()
    assert shop.calls == []

    assert (await _tap()).status == "done"
    await queue.idle()
    assert await _stock() == {"401": 0}
    assert shop.added_products == [("s100", 6)]


async def test_an_unexpected_error_leaves_the_card_waiting(ctx, db, monkeypatch):
    await _add(_item("401", "Milch", 3), _item("402", "Reis", 1))
    await propose_stock_change(ctx, _stock_args(("401", 1), ("402", 2)))
    before = await _household()

    async def broken(*args, **kwargs):
        raise RuntimeError("the log is full")

    monkeypatch.setattr(proposals, "log_action", broken)  # the second line's
    async with TestingSessionLocal() as tapping:
        with pytest.raises(RuntimeError):
            await apply_proposal(tapping, 1, start_cart_fill=_no_fill)
        await tapping.commit()  # even a caller that goes on keeps nothing of it

    assert (await _stored()).status == "pending"
    assert await _household() == before


# ── The rule card ────────────────────────────────────────────────────


async def test_rule_apply_creates_or_changes_the_rule_and_refuses_after_a_foreign_change(ctx, shop, queue):
    await _add(_product("s100", "Vollmilch"), _item("401", "Milch", 1),
               PicnicEanLink(ean="401", picnic_id="s100"))

    await propose_restock_rule(ctx, _rule_args(2, 4, barcode="401"))
    assert (await _stored()).payload == {
        "barcode": "401", "picnic_id": "s100", "name": "Milch", "min_quantity": 2,
        "target_quantity": 4, "before": None, "reason": "ständig leer",
        "counts_name": None, "counts_note": None,
        "restock_note": "Danach werden bis zu 3 in den Warenkorb gelegt.",
    }
    shop.calls.clear()
    done = await _tap(1)
    assert shop.calls == []
    assert done.status == "done"
    made = "Regel angelegt: mindestens 2, auffüllen auf 4. Bis zu 3 werden gleich in den Warenkorb gelegt."
    assert done.result == {"lines": [{"key": "401", "ok": True, "message": made}], "summary": made}
    assert await _rules() == {"401": ("s100", 2, 4)}
    await queue.idle()
    assert shop.added_products == [("s100", 3)]

    await propose_restock_rule(ctx, _rule_args(3, 6, barcode="401"))
    await propose_restock_rule(ctx, _rule_args(5, 9, barcode="401"))
    assert ctx.events[1][1]["button"] == "Regel ändern"
    assert ctx.events[1][1]["payload"]["before"] == {"min_quantity": 2, "target_quantity": 4}
    done = await _tap(2)
    assert done.result["summary"] == (
        "Regel geändert: mindestens 3, auffüllen auf 6. Bis zu 5 werden gleich in den Warenkorb gelegt.")
    assert await _rules() == {"401": ("s100", 3, 6)}
    await queue.idle()
    assert shop.added_products == [("s100", 3), ("s100", 2)]

    refused = await _tap(3)  # the rule is not the one its card was made for
    assert refused.status == "failed"
    assert refused.result["lines"] == [
        {"key": "401", "ok": False, "message": "Regel hat sich inzwischen geändert."}
    ]
    assert await _rules() == {"401": ("s100", 3, 6)}


@pytest.mark.parametrize("meanwhile", ["made on another barcode", "deleted", "other product"])
async def test_a_rule_card_fails_when_the_rule_is_another_one_by_now(ctx, shop, queue, meanwhile):
    await _add(_product("s100", "Vollmilch"), _product("s200", "Hafermilch"))
    if meanwhile == "made on another barcode":
        await propose_restock_rule(ctx, _rule_args(picnic_id="s100"))
        await _add(_rule("401", "s100", "Milch", 1, 2))
    else:
        await _add(_rule("401", "s100", "Milch", 1, 2))
        await propose_restock_rule(ctx, _rule_args(barcode="401"))
        await _delete(TrackedProduct, "401")
        if meanwhile == "other product":
            await _add(_rule("401", "s200", "Milch", 1, 2))
    before = await _rules()

    done = await _tap()

    assert (done.status, done.result["summary"]) == ("failed", "Regel hat sich inzwischen geändert.")
    assert await _rules() == before
    await queue.idle()
    assert shop.calls == []


async def test_a_rule_for_a_product_only_known_from_picnic_gets_a_placeholder(ctx, shop, queue):
    await _add(_product("s200", "Hafermilch"))

    await propose_restock_rule(ctx, _rule_args(picnic_id="s200"))
    done = await _tap()

    assert (done.payload["barcode"], done.payload["name"]) == ("picnic:s200", "Hafermilch")
    assert await _rules() == {"picnic:s200": ("s200", 2, 4)}
    await queue.idle()
    assert shop.added_products == [("s200", 4)]


async def test_a_product_with_a_rule_gets_no_second_one(ctx):
    """Asked for by its Picnic id or another EAN, the rule there is gets changed."""
    await _add(
        _product("s100", "Vollmilch"), _rule("401", "s100", "Milch", 1, 2),
        _item("402", "Milch (anderer Hof)", 1), PicnicEanLink(ean="402", picnic_id="s100"),
    )

    await propose_restock_rule(ctx, _rule_args(picnic_id="s100"))
    await propose_restock_rule(ctx, _rule_args(barcode="402"))

    for n in (1, 2):
        payload = (await _stored(n)).payload
        assert (payload["barcode"], payload["name"]) == ("401", "Milch")
        assert payload["before"] == {"min_quantity": 1, "target_quantity": 2}


async def test_a_rule_card_names_what_picnic_will_bring_and_what_is_counted(ctx):
    """That the two belong together is only Claude's word. Unseen, using up rice would order oat milk."""
    await _add(_product("s200", "Hafermilch"), _item("402", "Reis", 1))

    await propose_restock_rule(ctx, _rule_args(barcode="402", picnic_id="s200"))

    payload = (await _stored()).payload
    assert (payload["name"], payload["counts_name"], payload["counts_note"]) == (
        "Hafermilch", "Reis", "Gezählt wird der Bestand von „Reis“.")


async def test_a_rule_card_says_nothing_about_what_is_counted_when_that_is_known(ctx):
    await _add(
        _product("s100", "Vollmilch"), _item("401", "Milch", 5), PicnicEanLink(ean="401", picnic_id="s100"),
        _product("s200", "Hafermilch"), _rule("405", "s200", "Hafermilch", 1, 2), _item("402", "Reis", 1),
    )

    await propose_restock_rule(ctx, _rule_args(barcode="401", picnic_id="s100"))  # the database knows it
    await propose_restock_rule(ctx, _rule_args(picnic_id="s200"))
    # The rule there is belongs to another barcode, and goes on counting that one.
    await propose_restock_rule(ctx, _rule_args(barcode="402", picnic_id="s200"))

    for n in (1, 2, 3):
        payload = (await _stored(n)).payload
        assert (payload["counts_name"], payload["counts_note"]) == (None, None)
    assert payload["barcode"] == "405"


async def test_a_rule_card_notes_what_goes_into_the_cart(ctx, shop, queue):
    """The whole stock of the product counts, as in the restock itself."""
    await _add(
        _product("s100", "Vollmilch"), _item("401", "Milch", 1), _item("402", "Milch (anderer Hof)", 2),
        PicnicEanLink(ean="401", picnic_id="s100"), PicnicEanLink(ean="402", picnic_id="s100"),
        _product("s200", "Hafermilch"),
    )

    await propose_restock_rule(ctx, _rule_args(4, 6, barcode="401"))
    await propose_restock_rule(ctx, _rule_args(3, 6, barcode="401"))
    await propose_restock_rule(ctx, _rule_args(1, 2, picnic_id="s200"))

    assert [(await _stored(n)).payload["restock_note"] for n in (1, 2, 3)] == [
        "Danach werden bis zu 3 in den Warenkorb gelegt.", None,
        "Danach werden bis zu 2 in den Warenkorb gelegt.",
    ]
    await _tap(1)
    await queue.idle()
    assert shop.added_products == [("s100", 3)]
    await _add(
        _product("s300", "Reis"), _item("403", "Reis", 9), PicnicEanLink(ean="403", picnic_id="s300"),
    )
    await propose_restock_rule(ctx, _rule_args(2, 12, barcode="403"))
    shop.calls.clear()
    done = await _tap(4)
    await queue.idle()
    assert done.result["summary"] == "Regel angelegt: mindestens 2, auffüllen auf 12."
    assert shop.calls == []  # 9 are enough for now: nobody asks Picnic


async def test_rule_proposal_refuses_what_makes_no_rule(ctx):
    await _add(
        _product("s100", "Vollmilch"), _product("s200", "Hafermilch"), _item("401", "Milch", 1),
        PicnicEanLink(ean="401", picnic_id="s100"), _item("402", "Reis", 1),
        _rule("picnic:s100", "s100", "Milch", 1, 2),
    )

    async def refused(*levels, context=ctx, **which) -> str:
        return await _error(propose_restock_rule(context, _rule_args(*levels, **which)))

    levels = "Das Ziel muss zwischen 1 und 99 liegen, das Minimum zwischen 0 und dem Ziel."
    assert await refused(barcode="401", context=replace(ctx, picnic=None)) == (
        "Picnic ist im Add-on nicht eingerichtet.")
    assert await refused(3, 2, barcode="401") == levels
    assert await refused(-1, 2, barcode="401") == levels
    assert await refused(0, 0, barcode="401") == levels
    assert await refused(2, 100, barcode="401") == levels
    assert await refused() == "Für eine Nachkauf-Regel braucht es einen Barcode oder ein Picnic-Produkt."
    assert await refused(picnic_id="s999") == (
        "Das Picnic-Produkt s999 ist nicht bekannt; es muss erst gesucht werden.")
    assert await refused(barcode="999", picnic_id="s200") == (
        "Einen Artikel mit dem Barcode 999 gibt es nicht.")
    assert await refused(barcode="402") == (
        "Zu „Reis“ ist kein Picnic-Produkt bekannt; es muss erst gesucht werden.")
    assert await refused(barcode="401", picnic_id="s200") == (
        "Zum Barcode 401 gehört ein anderes Picnic-Produkt als „Hafermilch“.")
    assert await refused(1, 2, barcode="401") == (
        "Die Regel für „Milch“ steht schon so: mindestens 1, auffüllen auf 2.")
    assert await _stored() is None


# ── Tapping ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["stock", "rule"])
async def test_picnic_is_asked_only_after_the_commit(ctx, shop, queue, kind):
    """As long as the card's rows are locked, the scanner waits, and after 5 s it sends again."""
    await _add(_product("s100", "Vollmilch"), _item("401", "Milch", 1), _rule("401", "s100", "Milch", 1, 2),
               _item("402", "Salz", 9))
    if kind == "stock":
        await propose_stock_change(ctx, _stock_args(("402", 5), ("401", 0)))
    else:
        await propose_restock_rule(ctx, _rule_args(barcode="401"))
    steps = shop.calls
    steps.clear()

    def executed(conn, cursor, statement, *args):
        if statement.startswith("UPDATE"):
            steps.append(" ".join(statement.split()[:2]))

    def committed(conn):
        steps.append("commit")

    listeners = [("before_cursor_execute", executed), ("commit", committed)]
    for name, listener in listeners:
        event.listen(engine.sync_engine, name, listener)
    try:
        done = await _tap()
        await queue.idle()
    finally:
        for name, listener in listeners:
            event.remove(engine.sync_engine, name, listener)

    assert done.status == "done"
    changes = {"stock": ["UPDATE inventory"] * 2, "rule": ["UPDATE tracked_products"]}[kind]
    assert steps == [
        "UPDATE assistant_proposals", *changes, "UPDATE assistant_proposals", "commit",
        "cart", "deliveries", "add s100", "commit",
    ]


async def test_no_card_waits_for_a_cart_that_is_being_filled(ctx, shop, queue):
    await _add(_item("401", "Milch", 3), _rule("401", "s100", "Milch", 2, 6))
    await propose_stock_change(ctx, _stock_args(("401", 0)))
    shop.calls.clear()

    with claim_cart("fill"):
        assert (await _tap()).status == "done"
        assert await _stock() == {"401": 0}
        await asyncio.sleep(0.05)
        assert shop.calls == []

    await queue.idle()
    assert shop.added_products == [("s100", 6)]


async def test_applying_twice_conflicts(ctx):
    await propose_plan_entries(ctx, _plan_args({}, {"title": "Reste"}))

    await _tap()
    with pytest.raises(ProposalConflict, match="^Schon erledigt.$"):
        await _tap()

    assert [e.title for e in await _plan()] == ["Raclette", "Reste"]
    assert (await _stored()).status == "done"


async def test_a_cart_card_is_handed_to_the_cart_job(ctx, shop):
    await _add(_product("s100", "Vollmilch"))
    await propose_cart(ctx, _cart_args(("s100", 2)))
    shop.calls.clear()
    started = []

    def start(proposal_id: int) -> None:
        # The job works in a session of its own, so the claim has to be committed by now.
        with closing(sqlite3.connect(make_url(TEST_DATABASE_URL).database)) as other:
            started.append(other.execute("SELECT id, status FROM assistant_proposals").fetchall())
        assert proposal_id == 1

    tapped = await _tap(start=start)

    assert started == [[(1, "running")]]
    assert (tapped.status, tapped.decided_at, tapped.result) == ("running", NOW, None)
    assert shop.calls == []
    with pytest.raises(ProposalConflict):
        await _tap(start=start)
    assert len(started) == 1


async def test_expired_proposal_is_gone(ctx, monkeypatch):
    await propose_plan_entries(ctx, _plan_args({}))
    monkeypatch.setattr(proposals, "utc_now", lambda: NOW + PROPOSAL_TTL)

    for _ in range(2):  # the second tap finds it marked
        with pytest.raises(ProposalGone, match="^Abgelaufen — frag einfach noch einmal.$"):
            await _tap()
        assert ((await _stored()).status, (await _stored()).decided_at) == ("expired", None)

    assert await _plan() == []


async def test_dismissing_a_card_nobody_has_marked_expired_just_dismisses_it(ctx, monkeypatch):
    await propose_plan_entries(ctx, _plan_args({}, {"title": "Reste"}))
    await propose_plan_entries(ctx, _plan_args({"slot": "mittag"}))
    monkeypatch.setattr(proposals, "utc_now", lambda: NOW + PROPOSAL_TTL)
    with pytest.raises(ProposalGone):
        await _tap(2)

    async with TestingSessionLocal() as db:
        assert (await dismiss_proposal(db, 1)).status == "dismissed"
        with pytest.raises(ProposalGone):
            await dismiss_proposal(db, 2)


async def test_a_card_that_does_not_exist_is_gone(db):
    with pytest.raises(ProposalGone, match="^Diese Karte gibt es nicht mehr.$"):
        await _tap(7)
    with pytest.raises(ProposalGone):
        await dismiss_proposal(db, 7)


async def test_dismiss_marks_dismissed_and_cannot_be_applied(ctx):
    await propose_plan_entries(ctx, _plan_args({}))

    async with TestingSessionLocal() as db:
        dismissed = await dismiss_proposal(db, 1)

    assert (dismissed.status, dismissed.decided_at) == ("dismissed", NOW)
    assert (await _stored()).status == "dismissed"
    with pytest.raises(ProposalConflict, match="^Schon erledigt.$"):
        await _tap()
    async with TestingSessionLocal() as db:
        with pytest.raises(ProposalConflict):
            await dismiss_proposal(db, 1)
    assert await _plan() == []


async def test_only_the_stored_payload_counts(ctx, db):
    """What is on the card is carried out, also when the dish has another name by now."""
    await _add(Dish(name="Raclette"))
    await propose_plan_entries(ctx, _plan_args({"dish_id": 1, "title": "Raclette mit allen"}))
    await db.execute(text("UPDATE dishes SET name = 'Fondue'"))
    await db.commit()

    await _tap()

    assert [(e.title, e.dish_id) for e in await _plan()] == [("Raclette mit allen", 1)]
