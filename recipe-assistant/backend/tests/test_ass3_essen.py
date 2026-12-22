"""The week plan, the dishes, the shopping need and the job that puts it into
the Picnic cart, over the ass3 link: what the apps read and change. And the
next days' meals, which come along with every snapshot.

The link itself (poll, expiry, whitelist) is covered in test_ass3_link.py, the
writers' own rules in test_plan_ops.py.
"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from sqlalchemy import event

from app.models.cat import CatFood
from app.models.groom import GroomLog
from app.models.inventory import InventoryItem
from app.models.meal_plan import Dish, DishIngredient, MealPlanEntry
from app.models.person import Person
from app.models.picnic import PicnicEanLink, PicnicProduct
from app.schemas.planner import DishIn
from app.services import ass3_essen, ass3_link, plan_ops
from app.services.ass3_link import (
    NEEDS_RATE_LIMITED,
    PICNIC_COMMAND_WINDOW_S,
    PICNIC_COMMANDS_PER_WINDOW,
    Ass3Link,
    PlanWeekArgs,
    build_snapshot,
)
from app.services.groomer import entries as groomer_entries
from app.services.groomer import log as groom_log
from app.services.groomer import runner
from app.services.meal_plan import PlanError
from app.services.picnic.catalog import picnic_image_url
from app.services.picnic.client import (
    PicnicAPIError,
    PicnicClient,
    PicnicClientProtocol,
    PicnicNotConfigured,
    PicnicReauthRequired,
)
from app.services.restock import restock_lock
from tests.conftest import TestingSessionLocal, engine
from tests.fixtures.picnic.fake_client import FakePicnicClient
from tests.test_ass3_link import Ass3Stub, _cmd, _settings

TODAY = date(2026, 12, 21)
YESTERDAY = TODAY - timedelta(days=1)
TOMORROW = TODAY + timedelta(days=1)
GROOMED = datetime(2026, 12, 20, 8, 0)
WEEK = {"start": "2026-12-21", "days": 7}
NEEDS = {"start": "2026-12-21", "end": "2026-12-27"}
CART_JOB_PAUSE_S = ass3_essen.CART_JOB_PAUSE_S  # as shipped, before no_pause


@pytest.fixture
def fake_picnic() -> FakePicnicClient:
    return FakePicnicClient()


@pytest.fixture
def stub() -> Ass3Stub:
    return Ass3Stub()


def _link(
    stub: Ass3Stub, picnic: PicnicClientProtocol, *, groomer: bool = True, today: date = TODAY
) -> Ass3Link:
    return Ass3Link(
        _settings().model_copy(update={"groomer_enabled": groomer}),
        session_factory=TestingSessionLocal,
        picnic_factory=lambda: picnic,
        transport=httpx.MockTransport(stub.handler),
        today=lambda: today,
    )


@pytest.fixture
async def essen_link(stub, fake_picnic):
    link = _link(stub, fake_picnic)
    yield link
    await link.aclose()


@pytest.fixture(autouse=True)
def no_cached_cart():
    plan_ops.forget_live_cart()
    yield
    plan_ops.forget_live_cart()


@pytest.fixture(autouse=True)
def no_pause(monkeypatch) -> None:
    """Cart jobs don't pause between two lines, unless a test sets it."""
    monkeypatch.setattr(ass3_essen, "CART_JOB_PAUSE_S", 0)


@pytest.fixture(autouse=True)
def wakes(monkeypatch) -> list[str]:
    """Why the groomer was asked for a run, in order; nothing here reaches it."""
    reasons: list[str] = []
    monkeypatch.setattr(runner, "request_run", lambda reason="": reasons.append(reason))
    return reasons


async def _data(link: Ass3Link, action: str, args: dict | None = None) -> dict:
    result = await link.execute(_cmd(action, args))
    assert result["ok"], result
    return result["data"]


async def _error(link: Ass3Link, action: str, args: dict | None = None) -> str:
    result = await link.execute(_cmd(action, args))
    assert not result["ok"], result
    return result["error"]


async def _plan(link: Ass3Link) -> dict[int, dict]:
    """The stored week as plan_week hands it out: entries by id, in plan order."""
    return {e["id"]: e for e in (await _data(link, "plan_week", WEEK))["entries"]}


async def _groomed_at(entry_id: int) -> datetime | None:
    async with TestingSessionLocal() as db:
        return (await db.get(MealPlanEntry, entry_id)).groomed_at


async def _add(*rows) -> list[int]:
    """Store the rows in this order; their ids."""
    async with TestingSessionLocal() as db:
        for row in rows:
            db.add(row)
            await db.flush()
        await db.commit()
        return [row.id for row in rows]


def _entry(title: str, day: date = TODAY, slot: str = "abend", **columns) -> MealPlanEntry:
    return MealPlanEntry(title=title, day=day, slot=slot, **columns)


async def _seed_week() -> dict[str, int]:
    """Two persons, a dish with one ingredient to check, and a week; ids by name."""
    ben = Person(name="Ben", preferences="kein Fisch")
    anna = Person(name="Anna", preferences="vegetarisch")
    curry = Dish(name="Curry", servings=2, ingredients=[
        DishIngredient(position=0, name="Reis", link_state="auto", picnic_id="s1"),
        DishIngredient(position=1, name="Kokosmilch", link_state="unsure", picnic_id="s2"),
        DishIngredient(position=2, name="Koriander", link_state="new"),
    ])
    await _add(ben, anna, curry)
    rows = [
        _entry("Curry vom Blech", dish_id=curry.id, note="scharf", servings=3, persons=[anna, ben]),
        _entry("Pizza", TODAY + timedelta(days=6), persons=[ben]),
        _entry("Auflauf", TODAY + timedelta(days=2), "mittag", proposed=True),
        _entry("Zu früh", YESTERDAY),
        _entry("Zu spät", TODAY + timedelta(days=7)),
    ]
    await _add(*rows)
    return {row.title: row.id for row in rows} | {"Ben": ben.id, "Anna": anna.id, "Curry": curry.id}


# ── plan_week ──


async def test_plan_week_returns_entries_persons_and_flags(essen_link):
    ids = await _seed_week()

    data = await _data(essen_link, "plan_week", WEEK)

    assert data == {
        "start": "2026-12-21",
        "end": "2026-12-27",
        "today": "2026-12-21",
        "groomer_enabled": True,
        # By name, and nothing of what a person likes to eat.
        "persons": [{"id": ids["Anna"], "name": "Anna"}, {"id": ids["Ben"], "name": "Ben"}],
        "entries": [
            {
                "id": ids["Curry vom Blech"], "day": "2026-12-21", "slot": "abend", "position": 0,
                "title": "Curry vom Blech", "note": "scharf", "servings": 3, "proposed": False,
                "person_ids": [ids["Anna"], ids["Ben"]],
                "dish_id": ids["Curry"], "dish_name": "Curry", "unsure": 1, "pending": False,
            },
            {
                "id": ids["Auflauf"], "day": "2026-12-23", "slot": "mittag", "position": 0,
                "title": "Auflauf", "note": "", "servings": None, "proposed": True,
                "person_ids": [], "dish_id": None, "dish_name": None, "unsure": 0, "pending": False,
            },
            {
                "id": ids["Pizza"], "day": "2026-12-27", "slot": "abend", "position": 0,
                "title": "Pizza", "note": "", "servings": None, "proposed": False,
                "person_ids": [ids["Ben"]],
                "dish_id": None, "dish_name": None, "unsure": 0, "pending": True,
            },
        ],
    }


async def test_plan_week_is_in_plan_order(essen_link):
    await _add(
        _entry("8", TOMORROW, "frueh"),
        _entry("5", TODAY, "abend", position=1),
        _entry("6", TODAY, "abend", position=2),
        _entry("4", TODAY, "abend", position=0),
        _entry("7", TODAY, "abend", position=2),  # same place as "6", added later
        _entry("3", TODAY, "mittag", position=0),
        _entry("2", TODAY, "frueh", position=1),
        _entry("1", TODAY, "frueh", position=0),
    )
    data = await _data(essen_link, "plan_week", WEEK)
    assert [e["title"] for e in data["entries"]] == ["1", "2", "3", "4", "5", "6", "7", "8"]


async def test_pending_is_false_with_the_groomer_off(stub, fake_picnic):
    await _seed_week()
    link = _link(stub, fake_picnic, groomer=False)
    try:
        data = await _data(link, "plan_week", WEEK)
    finally:
        await link.aclose()
    assert data["groomer_enabled"] is False
    assert [e["pending"] for e in data["entries"]] == [False, False, False]


async def test_pending_is_what_the_groomer_counts_as_open(essen_link):
    [dish_id] = await _add(Dish(name="Curry"))
    await _add(
        _entry("offen seit gestern", YESTERDAY),
        _entry("offen"),
        _entry("zu alt", YESTERDAY - timedelta(days=1)),
        _entry("schon angesehen", groomed_at=GROOMED),
        _entry("Vorschlag", proposed=True),
        _entry("mit Gericht", dish_id=dish_id),
    )
    data = await _data(essen_link, "plan_week", {"start": "2026-12-15", "days": 14})
    pending = [e["title"] for e in data["entries"] if e["pending"]]
    assert pending == ["offen seit gestern", "offen"]
    async with TestingSessionLocal() as db:
        assert await groomer_entries.pending_count(db, TODAY) == len(pending)


async def test_plan_week_asks_no_query_per_entry(essen_link):
    """The mirror loads the same payload every 15 seconds."""
    statements: list[str] = []

    def count(_conn, _cursor, statement, *_rest) -> None:
        statements.append(statement)

    async def queries_for_the_week() -> int:
        statements.clear()
        await _data(essen_link, "plan_week", WEEK)
        return len(statements)

    await _seed_week()
    event.listen(engine.sync_engine, "before_cursor_execute", count)
    try:
        few = await queries_for_the_week()
        for n in range(10):
            [dish_id] = await _add(Dish(name=f"Gericht {n}", ingredients=[DishIngredient(name="Reis")]))
            await _add(_entry(f"Eintrag {n}", dish_id=dish_id, persons=[Person(name=f"Gast {n}")]))
        assert await queries_for_the_week() == few
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", count)


@pytest.mark.parametrize("args", [
    {"start": "2026-12-21T00:00", "days": 7}, {"start": "21.12.2026", "days": 7},
    {"start": "2026-02-30", "days": 7}, {"start": 20261221, "days": 7}, {"start": "2026-1-5", "days": 7},
    {"start": "2026-12-21", "days": 0}, {"start": "2026-12-21", "days": 15},
    {"start": "2026-12-21", "days": 7, "extra": 1},
    # A week from there would go past the last day there is.
    {"start": "9999-12-31", "days": 7}, {"start": "2100-01-01", "days": 7}, {"start": "0001-01-01", "days": 7}])
async def test_dates_are_read_strictly(essen_link, args):
    result = await essen_link.execute(_cmd("plan_week", args))
    assert result == {"id": "c1", "ok": False, "error": "bad_args"}


@pytest.mark.parametrize("day", ["9999-12-31", "0001-01-01"])
async def test_no_command_takes_a_day_no_plan_is_about(essen_link, day):
    for action, args in [
        ("plan_entry_add", {"day": day, "slot": "abend", "title": "Pizza"}),
        ("plan_entry_update", {"id": 1, "day": day}),
        ("plan_entry_copy", {"id": 1, "day": day, "slot": "abend"}),
        ("plan_proposals_accept", {"start": day, "end": day}),
        ("needs_get", {"start": day, "end": day}),
    ]:
        assert await _error(essen_link, action, args) == "bad_args", action


@pytest.mark.parametrize("wrong", [0, -1, 2**31, 2**63, 10**40, "1", True, 1.0])
async def test_ids_no_row_can_have_are_bad_args(essen_link, wrong):
    """Postgres refuses them only in the query, which would read as a fault at home."""
    cell = {"day": "2026-12-21", "slot": "abend"}
    for action, args in [
        ("cat_feed", {"food_id": wrong, "amount": 1}),
        ("cat_unfeed", {"id": wrong}),
        ("dish_get", {"id": wrong}),
        ("plan_entry_add", cell | {"dish_id": wrong}),
        ("plan_entry_add", cell | {"title": "Pizza", "person_ids": [1, wrong]}),
        ("plan_entry_update", {"id": wrong, "note": "mild"}),
        ("plan_entry_update", {"id": 1, "dish_id": wrong}),
        ("plan_entry_update", {"id": 1, "person_ids": [wrong]}),
        ("plan_entry_copy", {"id": wrong} | cell),
        ("plan_entry_delete", {"id": wrong}),
        ("plan_proposals_accept", NEEDS | {"ids": [wrong]}),
        ("plan_proposals_discard", NEEDS | {"ids": [wrong]}),
    ]:
        assert await _error(essen_link, action, args) == "bad_args", action
    assert await _error(essen_link, "dish_get", {"id": 2**31 - 1}) == "not_found"


async def test_a_feeding_at_the_edge_of_the_calendar_is_bad_args(essen_link):
    [food_id] = await _add(CatFood(name="Nassfutter", unit="g", amounts="[50, 100]"))
    for fed_at in ("0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-12:00"):
        assert await _error(essen_link, "cat_feed", {"food_id": food_id, "amount": 50, "fed_at": fed_at}) == "bad_args"


def test_today_is_the_day_in_berlin(monkeypatch):
    class HalfPastMidnightInBerlin(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 20, 23, 30, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(ass3_essen, "datetime", HalfPastMidnightInBerlin)
    assert ass3_essen.berlin_today() == TODAY


# ── dishes_list, dish_get ──


async def test_dishes_list_hides_drafts_sorted_and_capped(essen_link, monkeypatch):
    two = [DishIngredient(name="Nudeln"), DishIngredient(name="Salz", staple=True)]
    pasta, curry, _draft, soup = await _add(
        Dish(name="Pasta", servings=4, ingredients=two),
        Dish(name="Curry"),
        Dish(name="Auflauf", draft=True),
        Dish(name="Suppe"),
    )
    everything = [
        {"id": curry, "name": "Curry", "servings": 2, "ingredients": 0},
        {"id": pasta, "name": "Pasta", "servings": 4, "ingredients": 2},
        {"id": soup, "name": "Suppe", "servings": 2, "ingredients": 0},
    ]
    assert await _data(essen_link, "dishes_list") == {"dishes": everything}

    monkeypatch.setattr(ass3_essen, "DISHES_LIMIT", 2)
    assert await _data(essen_link, "dishes_list") == {"dishes": everything[:2]}


async def test_dish_get_shows_products_states_and_staples(essen_link):
    dish = Dish(
        name="Curry", description="mild", instructions="Kochen.", servings=3, draft=True,
        ingredients=[
            # Stored out of order: `position` decides.
            DishIngredient(position=3, name="Salz", staple=True, link_state="none"),
            DishIngredient(position=0, name="Reis", amount="250 g", picnic_id="s1",
                           picnic_name="Reis alt", packs=0.5, link_state="manual"),
            DishIngredient(position=1, name="Kokosmilch", amount="1 Dose", picnic_id="s2",
                           picnic_name="Kokosmilch 400 ml", link_state="unsure"),
            DishIngredient(position=2, name="Koriander", link_state="new"),
        ],
    )
    [dish_id] = await _add(dish)
    async with TestingSessionLocal() as db:
        db.add(PicnicProduct(picnic_id="s1", name="Basmati Reis", unit_quantity="1 kg",
                             image_id="img1", last_price_cents=249))
        await db.commit()

    assert await _data(essen_link, "dish_get", {"id": dish_id}) == {
        "id": dish_id, "name": "Curry", "description": "mild", "instructions": "Kochen.",
        "servings": 3,
        "draft": True,  # readable: proposals point at drafts
        "ingredients": [
            {"name": "Reis", "amount": "250 g", "staple": False, "link_state": "manual", "packs": 0.5,
             "product": {"picnic_id": "s1", "name": "Basmati Reis", "unit_quantity": "1 kg",
                         "image_url": picnic_image_url("img1"), "price_cents": 249}},
            # Not in the catalog cache: the name the link was made with.
            {"name": "Kokosmilch", "amount": "1 Dose", "staple": False, "link_state": "unsure", "packs": 1.0,
             "product": {"picnic_id": "s2", "name": "Kokosmilch 400 ml", "unit_quantity": None,
                         "image_url": None, "price_cents": None}},
            {"name": "Koriander", "amount": "", "staple": False, "link_state": "new", "packs": 1.0,
             "product": None},
            {"name": "Salz", "amount": "", "staple": True, "link_state": "none", "packs": 1.0,
             "product": None},
        ],
    }


async def test_dish_get_unknown_is_not_found(essen_link):
    result = await essen_link.execute(_cmd("dish_get", {"id": 999}))
    assert result == {"id": "c1", "ok": False, "error": "not_found"}


async def test_reading_pushes_no_snapshot(essen_link, stub):
    ids = await _seed_week()
    stub.commands = [
        _cmd("plan_week", WEEK, cmd_id="c1"),
        _cmd("dishes_list", cmd_id="c2"),
        _cmd("dish_get", {"id": ids["Curry"]}, cmd_id="c3"),
    ]
    await essen_link.poll_once()
    assert [(r["id"], r["ok"]) for r in stub.results] == [("c1", True), ("c2", True), ("c3", True)]
    assert stub.snapshots == []


# ── plan_entry_add ──


async def test_entry_add_with_a_title_wakes_the_groomer_once(essen_link, wakes):
    ids = await _seed_week()

    entry = await _data(essen_link, "plan_entry_add", {
        "day": "2026-12-22", "slot": "mittag", "title": "  Lasagne ", "note": " mit Salat ",
        "servings": 3, "person_ids": [ids["Ben"]],
    })

    assert entry == {
        "id": entry["id"], "day": "2026-12-22", "slot": "mittag", "position": 0,
        "title": "Lasagne", "note": "mit Salat", "servings": 3, "proposed": False,
        "person_ids": [ids["Ben"]],
        "dish_id": None, "dish_name": None, "unsure": 0, "pending": True,
    }
    assert (await _plan(essen_link))[entry["id"]] == entry
    assert wakes == ["ass3"]


async def test_entry_add_with_a_dish_does_not_wake(essen_link, wakes):
    ids = await _seed_week()

    entry = await _data(essen_link, "plan_entry_add",
                        {"day": "2026-12-21", "slot": "abend", "dish_id": ids["Curry"]})

    assert entry == {
        "id": entry["id"], "day": "2026-12-21", "slot": "abend",
        "position": 1,  # after what is already planned there
        "title": "Curry", "note": "", "servings": None, "proposed": False,
        "person_ids": [ids["Anna"], ids["Ben"]],  # nobody named: everybody
        "dish_id": ids["Curry"], "dish_name": "Curry", "unsure": 1, "pending": False,
    }
    assert (await _plan(essen_link))[entry["id"]] == entry
    assert wakes == []


async def test_entry_add_refusals(essen_link, wakes):
    cell = {"day": "2026-12-21", "slot": "abend"}
    pizza = cell | {"title": "Pizza"}
    for args, error in [
        (cell, "bad_args"),
        (cell | {"dish_id": None, "title": None}, "bad_args"),
        (cell | {"title": "   "}, "bad_args"),
        (cell | {"title": "x" * 121}, "bad_args"),
        (pizza | {"note": "x" * 301}, "bad_args"),
        (pizza | {"servings": 0}, "bad_args"),
        (pizza | {"servings": 51}, "bad_args"),
        (pizza | {"person_ids": list(range(1, 12))}, "bad_args"),
        (pizza | {"slot": "nachts"}, "bad_args"),
        (pizza | {"day": "2026-02-30"}, "bad_args"),
        (pizza | {"proposed": True}, "bad_args"),
        (cell | {"dish_id": 999}, "dish_not_found"),
        (pizza | {"person_ids": [999]}, "unknown_person"),
    ]:
        assert await _error(essen_link, "plan_entry_add", args) == error, args
    assert await _plan(essen_link) == {}
    assert wakes == []


# ── plan_entry_update ──


async def test_entry_update_changes_only_what_was_sent(essen_link):
    ids = await _seed_week()
    curry = ids["Curry vom Blech"]
    before = await _plan(essen_link)
    expected = before[curry]

    for change, stored in [
        ({"note": " mild "}, {"note": "mild"}),
        ({"note": ""}, {"note": ""}),
        ({"servings": None}, {"servings": None}),  # one per person
        ({"title": "Curry"}, {"title": "Curry"}),
        ({"person_ids": [ids["Ben"]]}, {"person_ids": [ids["Ben"]]}),
        ({"person_ids": []}, {"person_ids": []}),
        ({"person_ids": None}, {"person_ids": [ids["Anna"], ids["Ben"]]}),  # everybody
        ({}, {}),
    ]:
        expected = expected | stored
        assert await _data(essen_link, "plan_entry_update", {"id": curry} | change) == expected, change
        assert await _plan(essen_link) == before | {curry: expected}, change

    for change in [{"title": None}, {"day": None}, {"slot": None}, {"note": None}, {"title": " "}, {"index": 0}]:
        assert await _error(essen_link, "plan_entry_update", {"id": curry} | change) == "bad_args", change
    assert await _error(essen_link, "plan_entry_update", {"id": 999, "note": "x"}) == "not_found"
    assert await _plan(essen_link) == before | {curry: expected}


async def test_a_refused_update_leaves_the_entry_unchanged(essen_link, wakes, monkeypatch):
    """The writer has changed half of the entry when it refuses."""
    [pizza] = await _add(_entry("Pizza", note="scharf", groomed_at=GROOMED))
    before = await _plan(essen_link)
    change = {"id": pizza, "title": "Suppe", "note": "mild", "servings": 4}

    assert await _error(essen_link, "plan_entry_update", change | {"person_ids": [999]}) == "unknown_person"
    assert await _plan(essen_link) == before

    async def refuse_at_the_end(db, entry, body):
        await update_entry(db, entry, body)
        raise PlanError("Geht nicht.")

    update_entry = plan_ops.update_entry
    monkeypatch.setattr(plan_ops, "update_entry", refuse_at_the_end)
    assert await _error(essen_link, "plan_entry_update", change) == "bad_args"
    assert await _plan(essen_link) == before
    assert await _groomed_at(pizza) == GROOMED
    assert wakes == []


async def test_moving_puts_the_entry_last_in_the_new_cell(essen_link):
    pizza, soup, salad = await _add(
        _entry("Pizza"),
        _entry("Suppe", TOMORROW, "mittag", position=0),
        _entry("Salat", TOMORROW, "mittag", position=1),
    )

    moved = await _data(essen_link, "plan_entry_update", {"id": pizza, "day": "2026-12-22", "slot": "mittag"})
    assert (moved["day"], moved["slot"], moved["position"]) == ("2026-12-22", "mittag", 2)
    assert list(await _plan(essen_link)) == [soup, salad, pizza]

    # Only the slot: the day stays.
    moved = await _data(essen_link, "plan_entry_update", {"id": soup, "slot": "abend"})
    assert (moved["day"], moved["slot"], moved["position"]) == ("2026-12-22", "abend", 0)

    # The cell it is in already is no move.
    stays = await _data(essen_link, "plan_entry_update", {"id": salad, "day": "2026-12-22", "slot": "mittag"})
    assert stays["position"] == 1
    assert list(await _plan(essen_link)) == [salad, pizza, soup]


async def test_retitling_wakes_once_moving_does_not(essen_link, wakes):
    [dish_id] = await _add(Dish(name="Curry"))
    pizza, curry = await _add(
        _entry("Pizza", groomed_at=GROOMED), _entry("Curry", dish_id=dish_id, groomed_at=GROOMED)
    )

    moved = await _data(essen_link, "plan_entry_update", {"id": pizza, "day": "2026-12-22"})
    assert moved["pending"] is False
    await _data(essen_link, "plan_entry_update", {"id": curry, "title": "Curry für Gäste"})
    assert wakes == []  # it has its dish
    assert await _groomed_at(pizza) == await _groomed_at(curry) == GROOMED

    retitled = await _data(essen_link, "plan_entry_update", {"id": pizza, "title": "Calzone"})
    assert (retitled["title"], retitled["pending"]) == ("Calzone", True)
    assert await _groomed_at(pizza) is None
    assert wakes == ["ass3"]


async def test_resending_the_same_title_does_not_wake(essen_link, wakes):
    [pizza] = await _add(_entry("Pizza", groomed_at=GROOMED))

    entry = await _data(essen_link, "plan_entry_update", {"id": pizza, "title": "Pizza", "note": "scharf"})

    assert (entry["note"], entry["pending"]) == ("scharf", False)
    assert await _groomed_at(pizza) == GROOMED
    assert wakes == []


async def _groomed(title: str, dish: Dish, *, made: bool) -> tuple[int, int]:
    """An entry the groomer gave `dish`, a saved one or one it `made`; ids of the entry and its log row."""
    async with TestingSessionLocal() as db:
        db.add(dish)
        await db.flush()
        entry = _entry(title, dish_id=dish.id, groomed_at=GROOMED)
        db.add(entry)
        await db.flush()
        after = {"dish_id": dish.id, "created": made}
        if made:
            after["dish"] = DishIn(name=dish.name).model_dump()
        row = await groom_log.record(db, kind=groomer_entries.KIND, target=f"entry:{entry.id}", summary=title,
                                     before={"dish_id": None, "title": title}, after=after)
        await db.commit()
        return entry.id, row.id


async def _log_status(row_id: int) -> str:
    async with TestingSessionLocal() as db:
        return (await db.get(GroomLog, row_id)).status


async def _dish_names(link: Ass3Link) -> list[str]:
    return [d["name"] for d in (await _data(link, "dishes_list"))["dishes"]]


async def test_retitling_takes_back_the_dish_the_groomer_gave_it(essen_link, wakes):
    """The app still showed the entry without a dish: the dish was for the old title."""
    saved, saved_log = await _groomed("Spaghetti Bolo", Dish(name="Bolognese"), made=False)
    made, made_log = await _groomed("Puffer", Dish(name="Kartoffelpuffer"), made=True)

    for entry_id, row_id, title in ((saved, saved_log, "Lasagne"), (made, made_log, "Rösti")):
        wakes.clear()
        entry = await _data(essen_link, "plan_entry_update", {"id": entry_id, "title": title, "note": "für vier"})
        assert (entry["title"], entry["note"], entry["pending"]) == (title, "für vier", True)
        assert (entry["dish_id"], entry["dish_name"], entry["unsure"]) == (None, None, 0)
        assert (await _plan(essen_link))[entry_id] == entry
        assert await _groomed_at(entry_id) is None
        assert await _log_status(row_id) == "undone"
        assert wakes == ["ass3"]
    # As with undo: the saved dish stays, the one made for this entry alone goes.
    assert await _dish_names(essen_link) == ["Bolognese"]


async def test_retitling_leaves_a_dish_a_person_chose(essen_link, wakes):
    [quiche] = await _add(Dish(name="Quiche"))
    swapped, row_id = await _groomed("Spaghetti Bolo", Dish(name="Bolognese"), made=False)
    async with TestingSessionLocal() as db:
        (await db.get(MealPlanEntry, swapped)).dish_id = quiche
        await db.commit()

    entry = await _data(essen_link, "plan_entry_update", {"id": swapped, "title": "Sonntagsessen"})

    assert (entry["title"], entry["dish_id"], entry["pending"]) == ("Sonntagsessen", quiche, False)
    assert await _groomed_at(swapped) == GROOMED
    assert await _log_status(row_id) == "applied"
    assert wakes == []


async def test_resending_the_title_keeps_the_groomers_dish(essen_link, wakes):
    """An app that sends the title with every change must not cost the entry its dish."""
    made, row_id = await _groomed("Puffer", Dish(name="Kartoffelpuffer"), made=True)
    before = (await _plan(essen_link))[made]

    for change in ({"title": "Puffer"}, {"title": " Puffer ", "note": "mit Apfelmus"}, {"title": "Puffer", "servings": 4}):
        entry = await _data(essen_link, "plan_entry_update", {"id": made} | change)
        assert (entry["dish_id"], entry["dish_name"]) == (before["dish_id"], "Kartoffelpuffer")

    assert await _groomed_at(made) == GROOMED
    assert await _log_status(row_id) == "applied"
    assert wakes == []


async def test_a_refused_retitling_keeps_the_groomers_dish(essen_link, wakes):
    made, row_id = await _groomed("Puffer", Dish(name="Kartoffelpuffer"), made=True)
    before = await _plan(essen_link)

    change = {"id": made, "title": "Rösti", "person_ids": [999]}
    assert await _error(essen_link, "plan_entry_update", change) == "unknown_person"

    assert await _plan(essen_link) == before
    assert await _dish_names(essen_link) == ["Kartoffelpuffer"]
    assert await _log_status(row_id) == "applied"
    assert wakes == []


# ── plan_entry_copy, plan_entry_delete ──


async def test_copy_and_delete(essen_link):
    ids = await _seed_week()
    curry = ids["Curry vom Blech"]
    before = await _plan(essen_link)

    copy = await _data(essen_link, "plan_entry_copy", {"id": curry, "day": "2026-12-22", "slot": "frueh"})
    assert copy["id"] not in before
    assert copy == before[curry] | {"id": copy["id"], "day": "2026-12-22", "slot": "frueh"}
    assert await _plan(essen_link) == before | {copy["id"]: copy}

    assert await _data(essen_link, "plan_entry_delete", {"id": copy["id"]}) == {"id": copy["id"]}
    assert await _plan(essen_link) == before
    assert await _error(essen_link, "plan_entry_delete", {"id": copy["id"]}) == "not_found"
    gone = {"id": copy["id"], "day": "2026-12-22", "slot": "frueh"}
    assert await _error(essen_link, "plan_entry_copy", gone) == "not_found"
    assert await _plan(essen_link) == before


async def test_copying_wakes_only_for_what_the_groomer_has_not_seen(essen_link, wakes):
    ids = await _seed_week()
    [leftovers] = await _add(_entry("Reste", groomed_at=GROOMED))  # looked at: needs no dish
    target = {"day": "2026-12-22", "slot": "frueh"}

    await _data(essen_link, "plan_entry_copy", {"id": ids["Curry vom Blech"]} | target)
    copy = await _data(essen_link, "plan_entry_copy", {"id": leftovers} | target)
    assert copy["pending"] is False
    assert await _groomed_at(copy["id"]) == GROOMED
    assert wakes == []
    copy = await _data(essen_link, "plan_entry_copy", {"id": ids["Pizza"]} | target)
    assert copy["pending"] is True
    assert wakes == ["ass3"]


# ── plan_proposals_accept, plan_proposals_discard ──


async def _seed_proposals() -> tuple[int, int, int]:
    """Three proposed drafts, today, tomorrow and in two weeks, and one entry that is none."""
    drafts = [Dish(name=name, draft=True) for name in ("Curry", "Dal", "Quiche")]
    curry, dal, quiche = await _add(*drafts)
    ids = await _add(
        _entry("Curry", proposed=True, dish_id=curry),
        _entry("Dal", TOMORROW, proposed=True, dish_id=dal),
        _entry("Quiche", TODAY + timedelta(days=14), proposed=True, dish_id=quiche),
        _entry("Reste", groomed_at=GROOMED),
    )
    return ids[0], ids[1], ids[2]


async def _proposed(link: Ass3Link) -> set[int]:
    weeks = [await _data(link, "plan_week", {"start": start, "days": 14}) for start in ("2026-12-21", "2027-01-04")]
    return {e["id"] for week in weeks for e in week["entries"] if e["proposed"]}


async def test_accepting_wakes_only_when_something_was_accepted(essen_link, wakes):
    await _seed_proposals()
    week = {"start": "2026-12-21", "end": "2026-12-27"}

    assert await _data(essen_link, "plan_proposals_accept", {"start": "2026-12-23", "end": "2026-12-27"}) == {
        "accepted": 0}
    assert wakes == []
    assert await _data(essen_link, "plan_proposals_accept", week) == {"accepted": 2}
    assert wakes == ["ass3"]
    # The dishes belong to the household now.
    assert [d["name"] for d in (await _data(essen_link, "dishes_list"))["dishes"]] == ["Curry", "Dal"]
    assert await _data(essen_link, "plan_proposals_accept", week) == {"accepted": 0}
    assert await _data(essen_link, "plan_proposals_discard", {"start": "2027-01-04", "end": "2027-01-04"}) == {
        "discarded": 1}
    assert wakes == ["ass3"]


async def test_proposals_range_and_ids(essen_link):
    curry, dal, quiche = await _seed_proposals()
    two_weeks = {"start": "2026-12-21", "end": "2027-01-03"}

    for action in ("plan_proposals_accept", "plan_proposals_discard"):
        for args in [
            {"start": "2026-12-21", "end": "2027-01-04"},  # 15 days
            {"start": "2026-12-21", "end": "2026-12-20"},
            {"start": "2026-12-21"},
            two_weeks | {"ids": list(range(51))},
        ]:
            assert await _error(essen_link, action, args) == "bad_args", args
    assert await _proposed(essen_link) == {curry, dal, quiche}

    # What is named but outside the range stays a proposal.
    assert await _data(essen_link, "plan_proposals_accept", two_weeks | {"ids": [curry, quiche]}) == {"accepted": 1}
    assert await _proposed(essen_link) == {dal, quiche}
    assert await _data(essen_link, "plan_proposals_discard", two_weeks) == {"discarded": 1}
    assert await _proposed(essen_link) == {quiche}
    assert [e["title"] for e in (await _plan(essen_link)).values()] == ["Curry", "Reste"]


async def test_proposals_with_an_empty_id_list_change_nothing(essen_link, wakes):
    """`ids: []` is none of them; only a missing or null `ids` is all."""
    curry, dal, quiche = await _seed_proposals()
    week = {"start": "2026-12-21", "end": "2026-12-27"}

    assert await _data(essen_link, "plan_proposals_accept", week | {"ids": []}) == {"accepted": 0}
    assert await _data(essen_link, "plan_proposals_discard", week | {"ids": []}) == {"discarded": 0}
    assert await _proposed(essen_link) == {curry, dal, quiche}
    assert wakes == []

    assert await _data(essen_link, "plan_proposals_accept", week | {"ids": None}) == {"accepted": 2}
    assert await _proposed(essen_link) == {quiche}


# ── Around the writes: the groomer after the commit, expiry, the snapshot ──


async def test_the_groomer_is_woken_after_the_commit(essen_link, monkeypatch):
    """Woken before, it could read the plan without the change."""
    await _seed_proposals()
    [pizza] = await _add(_entry("Pizza"))
    order: list[str] = []

    def committed(_conn) -> None:
        order.append("commit")

    monkeypatch.setattr(runner, "request_run", order.append)
    event.listen(engine.sync_engine, "commit", committed)
    try:
        for action, args in [
            ("plan_entry_add", {"day": "2026-12-21", "slot": "abend", "title": "Lasagne"}),
            ("plan_entry_update", {"id": pizza, "title": "Calzone"}),
            ("plan_entry_copy", {"id": pizza, "day": "2026-12-22", "slot": "abend"}),
            ("plan_proposals_accept", {"start": "2026-12-21", "end": "2026-12-27"}),
        ]:
            order.clear()
            await _data(essen_link, action, args)
            assert order == ["commit", "ass3"], action
    finally:
        event.remove(engine.sync_engine, "commit", committed)


async def test_a_command_expired_by_its_turn_in_the_batch_is_not_run(essen_link, stub, monkeypatch):
    async def slow(_args) -> dict:
        await asyncio.sleep(0.1)
        return {}

    monkeypatch.setitem(essen_link._commands, "plan_week", (PlanWeekArgs, slow))
    stub.commands = [
        _cmd("plan_week", WEEK, cmd_id="c1"),
        _cmd("plan_entry_add", {"day": "2026-12-21", "slot": "abend", "title": "Pizza"},
             expires_in=0.05, cmd_id="c2"),
    ]
    await essen_link.poll_once()

    assert stub.results == [
        {"id": "c1", "ok": True, "data": {}},
        {"id": "c2", "ok": False, "error": "expired"},
    ]
    async with TestingSessionLocal() as db:
        assert await groomer_entries.pending_count(db, TODAY) == 0
    assert stub.snapshots == []


async def test_plan_writes_push_one_snapshot_without_picnic(essen_link, stub):
    cell = {"day": "2026-12-21", "slot": "abend"}
    stub.commands = [
        _cmd("plan_entry_add", cell | {"title": "Pizza"}, cmd_id="c1"),
        _cmd("plan_entry_delete", {"id": 999}, cmd_id="c2"),
        _cmd("plan_entry_add", cell | {"title": "Salat"}, cmd_id="c3"),
    ]
    await essen_link.poll_once()
    assert [r["ok"] for r in stub.results] == [True, False, True]
    [snapshot] = stub.snapshots
    assert "cart" not in snapshot

    stub.commands = [_cmd("plan_entry_delete", {"id": 999})]
    await essen_link.poll_once()
    assert len(stub.snapshots) == 1


async def test_every_plan_write_pushes_a_snapshot(essen_link, stub):
    curry, _dal, _quiche = await _seed_proposals()
    cell = {"day": "2026-12-21", "slot": "abend"}
    week = {"start": "2026-12-21", "end": "2026-12-27"}
    for action, args in [
        ("plan_entry_add", cell | {"title": "Pizza"}),
        ("plan_entry_update", {"id": curry, "note": "mild"}),
        ("plan_entry_copy", {"id": curry} | cell),
        ("plan_entry_delete", {"id": curry}),
        ("plan_proposals_accept", week),
        ("plan_proposals_discard", week),
    ]:
        stub.results, stub.snapshots = [], []
        stub.commands = [_cmd(action, args)]
        await essen_link.poll_once()
        assert [r["ok"] for r in stub.results] == [True], stub.results
        assert len(stub.snapshots) == 1, action


@pytest.fixture
def database_gone_after_a_commit():
    """From the next commit on, every statement fails."""
    gone = False

    def committed(_conn) -> None:
        nonlocal gone
        gone = True

    def refuse(*_args) -> None:
        if gone:
            raise RuntimeError("the database is gone")

    event.listen(engine.sync_engine, "commit", committed)
    event.listen(engine.sync_engine, "before_cursor_execute", refuse)
    yield
    event.remove(engine.sync_engine, "commit", committed)
    event.remove(engine.sync_engine, "before_cursor_execute", refuse)


PIZZA = ("plan_entry_add", {"day": "2026-12-21", "slot": "abend", "title": "Pizza", "note": "scharf"})
ON_ENTRY_1 = [
    PIZZA,
    ("plan_entry_update", {"id": 1, "note": "mild"}),
    ("plan_entry_copy", {"id": 1, "day": "2026-12-22", "slot": "mittag"}),
    ("plan_entry_delete", {"id": 1}),
    ("plan_proposals_accept", NEEDS),
]


@pytest.mark.parametrize(("action", "args"), ON_ENTRY_1, ids=[action for action, _ in ON_ENTRY_1])
async def test_a_stored_plan_change_is_never_answered_as_an_error(
    essen_link, stub, request, action, args
):
    """Whatever fails once it is stored, the push that follows included: the
    apps would let the person do it again."""
    assert await _add(_entry("Auflauf", proposed=action == "plan_proposals_accept")) == [1]
    request.getfixturevalue("database_gone_after_a_commit")
    stub.commands = [_cmd(action, args)]
    await essen_link.poll_once()

    [result] = stub.results
    assert result["ok"], result
    if "note" in args:
        assert result["data"]["note"] == args["note"]
    assert stub.snapshots == []


async def test_a_push_ass3_refuses_after_a_plan_write_goes_with_the_next(fake_picnic):
    class Flaky(Ass3Stub):
        takes_snapshots = False

        def handler(self, request: httpx.Request) -> httpx.Response:
            if not self.takes_snapshots and request.url.path.endswith("/snapshot"):
                return httpx.Response(502)
            return super().handler(request)

    stub = Flaky([_cmd(*PIZZA)])
    link = _link(stub, fake_picnic)
    try:
        await link.poll_once()
        assert [r["ok"] for r in stub.results] == [True]
        assert stub.snapshots == []

        stub.takes_snapshots = True
        await link.push_snapshot()
    finally:
        await link.aclose()
    [snapshot] = stub.snapshots
    assert [m["title"] for m in snapshot["meals"]["entries"]] == ["Pizza"]


async def test_a_plan_write_and_a_feeding_share_one_snapshot(essen_link, stub):
    [food_id] = await _add(CatFood(name="Nassfutter", unit="g", amounts="[50, 100]"))
    stub.commands = [
        _cmd("cat_feed", {"food_id": food_id, "amount": 50}, cmd_id="c1"),
        _cmd(*PIZZA, cmd_id="c2"),
    ]
    await essen_link.poll_once()
    assert [r["ok"] for r in stub.results] == [True, True]
    [snapshot] = stub.snapshots
    assert [m["title"] for m in snapshot["meals"]["entries"]] == ["Pizza"]
    assert [f["amount"] for f in snapshot["cat_feedings"]] == [50]


async def test_a_plan_write_and_a_cart_command_share_one_snapshot(essen_link, stub):
    stub.commands = [
        _cmd("cart_add", {"picnic_id": "s1", "count": 1}, cmd_id="c1"),
        _cmd("plan_entry_add", {"day": "2026-12-21", "slot": "abend", "title": "Pizza"}, cmd_id="c2"),
    ]
    await essen_link.poll_once()
    assert [r["ok"] for r in stub.results] == [True, True]
    [snapshot] = stub.snapshots
    assert "cart" in snapshot


# ── needs_get ──

NO_LOGIN = "Picnic-Anmeldung fehlt oder ist abgelaufen."


def _spaghetti(packs: float = 4, **columns) -> DishIngredient:
    return DishIngredient(name="Spaghetti", picnic_id="s200", picnic_name="Barilla Spaghetti",
                          packs=packs, **{"link_state": "manual"} | columns)


async def _seed_bolognese() -> None:
    """One dinner today that needs four packs of s200; one is at home."""
    [dish_id] = await _add(Dish(name="Bolognese", servings=2, ingredients=[_spaghetti()]))
    await _add(_entry("Bolognese", dish_id=dish_id, servings=2))
    async with TestingSessionLocal() as db:
        db.add_all([
            PicnicProduct(picnic_id="s200", name="Barilla Spaghetti Nr. 5", unit_quantity="500 g",
                          image_id="img-200", last_price_cents=149),
            PicnicEanLink(ean="8000270013122", picnic_id="s200"),
            InventoryItem(barcode="8000270013122", name="Barilla Spaghetti", quantity=1),
        ])
        await db.commit()


def _fill_picnic(fake_picnic: FakePicnicClient) -> list[str]:
    """One s200 in the cart, one on its way; the returned list grows with every cart read."""
    fake_picnic.cart_items = {"s200": 1}
    fake_picnic.deliveries_summary = [{"delivery_id": "del-1", "status": "CURRENT"}]
    reads: list[str] = []
    get_cart = fake_picnic.get_cart

    async def counted() -> dict:
        reads.append("cart")
        return await get_cart()

    fake_picnic.get_cart = counted
    return reads


def _while_reading_orders(fake_picnic: FakePicnicClient, change: Callable[[], Awaitable[object]]) -> None:
    """`change` happens during the next live read: the cart is read by then, the orders not yet."""
    get_deliveries = fake_picnic.get_deliveries

    async def overlapped() -> list[dict]:
        fake_picnic.get_deliveries = get_deliveries
        await change()
        return await get_deliveries()

    fake_picnic.get_deliveries = overlapped


def _slots(link: Ass3Link) -> int:
    """How many Picnic commands the window holds."""
    return len(link._picnic_commands)


def _need_reads(link: Ass3Link) -> int:
    """How many live reads of the need their own window holds."""
    return len(link._need_reads)


def _bought(needs: dict) -> tuple[int, int, int, int]:
    [item] = needs["items"]
    return item["stock"], item["in_cart"], item["incoming"], item["missing"]


async def test_needs_get_subtracts_cart_and_orders_and_uses_one_slot(essen_link, fake_picnic):
    await _seed_bolognese()
    await _add(_entry("Reste", TOMORROW))
    reads = _fill_picnic(fake_picnic)

    assert await _data(essen_link, "needs_get", NEEDS) == {
        "start": "2026-12-21",
        "end": "2026-12-27",
        "items": [{
            "picnic_id": "s200", "name": "Barilla Spaghetti Nr. 5", "unit_quantity": "500 g",
            "image_url": picnic_image_url("img-200"), "price_cents": 149,
            "packs": 4.0, "needed": 4, "stock": 1, "in_cart": 1, "incoming": 1, "missing": 1,
            "uses": [{"title": "Bolognese", "day": "2026-12-21", "packs": 4.0}],
            "similar_stock": [], "unsure": False, "equivalent_stock": [],
        }],
        "unlinked": [],
        "entries": 1,
        "entries_without_dish": 1,
        "picnic_live": True,
        "picnic_error": None,
        "groomer_enabled": True,
        "cart_job": None,
    }
    assert len(reads) == 1
    assert (_need_reads(essen_link), _slots(essen_link)) == (1, 0)


async def test_needs_get_reuses_the_shared_cache_without_a_slot(essen_link, fake_picnic, monkeypatch):
    await _seed_bolognese()
    reads = _fill_picnic(fake_picnic)

    for _ in range(2):
        assert _bought(await _data(essen_link, "needs_get", NEEDS)) == (1, 1, 1, 1)
    assert (len(reads), _need_reads(essen_link)) == (1, 1)

    with monkeypatch.context() as a_minute_later:
        a_minute_later.setattr(plan_ops, "LIVE_MAX_AGE", 0.0)
        await _data(essen_link, "needs_get", NEEDS)
    assert (len(reads), _need_reads(essen_link)) == (2, 2)

    # What the planner page has just read serves the link too.
    plan_ops.forget_live_cart()
    async with TestingSessionLocal() as db:
        await plan_ops.cart_and_orders(db, fake_picnic, enabled=True)
    assert (await _data(essen_link, "needs_get", NEEDS))["picnic_live"] is True
    assert (len(reads), _need_reads(essen_link)) == (3, 2)


async def test_needs_get_sees_what_a_cart_command_changed(essen_link, fake_picnic):
    await _seed_bolognese()
    _fill_picnic(fake_picnic)
    assert _bought(await _data(essen_link, "needs_get", NEEDS)) == (1, 1, 1, 1)

    await _data(essen_link, "cart_add", {"picnic_id": "s200", "count": 1})
    assert _bought(await _data(essen_link, "needs_get", NEEDS)) == (1, 2, 1, 0)

    await _data(essen_link, "cart_remove", {"picnic_id": "s200", "count": 2})
    assert _bought(await _data(essen_link, "needs_get", NEEDS)) == (1, 0, 1, 2)


@pytest.mark.parametrize(("action", "bought"), [
    ("cart_add", (1, 2, 1, 0)), ("cart_remove", (1, 0, 1, 2))])
async def test_needs_get_after_a_cart_change_that_could_not_be_read_back(
    essen_link, fake_picnic, monkeypatch, action, bought
):
    await _seed_bolognese()
    _fill_picnic(fake_picnic)
    assert _bought(await _data(essen_link, "needs_get", NEEDS)) == (1, 1, 1, 1)

    async def unreadable() -> dict:
        raise RuntimeError("429")

    with monkeypatch.context() as broken:
        broken.setattr(fake_picnic, "get_cart", unreadable)
        change = {"picnic_id": "s200", "count": 1}
        assert await _error(essen_link, action, change) == "cart_changed_but_unreadable"
    assert plan_ops.live_cart_fresh() is False
    assert _bought(await _data(essen_link, "needs_get", NEEDS)) == bought


@pytest.mark.parametrize(("action", "method", "bought"), [
    ("cart_add", "add_product", (1, 2, 1, 0)), ("cart_remove", "remove_product", (1, 0, 1, 2))])
async def test_needs_get_after_a_cart_change_whose_answer_was_lost(
    essen_link, fake_picnic, monkeypatch, action, method, bought
):
    await _seed_bolognese()
    _fill_picnic(fake_picnic)
    assert _bought(await _data(essen_link, "needs_get", NEEDS)) == (1, 1, 1, 1)
    change = getattr(fake_picnic, method)

    async def unanswered(picnic_id: str, count: int = 1) -> dict:
        await change(picnic_id, count)
        raise TimeoutError

    monkeypatch.setattr(fake_picnic, method, unanswered)
    assert await _error(essen_link, action, {"picnic_id": "s200", "count": 1}) == "picnic_error"
    assert _bought(await _data(essen_link, "needs_get", NEEDS)) == bought


async def test_needs_get_after_a_cart_change_during_somebody_elses_read(essen_link, fake_picnic):
    await _seed_bolognese()
    _fill_picnic(fake_picnic)
    _while_reading_orders(
        fake_picnic, lambda: _data(essen_link, "cart_add", {"picnic_id": "s200", "count": 1}))

    async with TestingSessionLocal() as db:  # the planner page, say
        cart, _incoming, _problem = await plan_ops.cart_and_orders(db, fake_picnic, enabled=True)
    assert cart == {"s200": 1}

    assert _bought(await _data(essen_link, "needs_get", NEEDS)) == (1, 2, 1, 0)


async def test_needs_get_with_a_full_window_still_answers(essen_link, fake_picnic):
    await _seed_bolognese()
    reads = _fill_picnic(fake_picnic)
    for _ in range(10):
        essen_link._admit(essen_link._need_reads, ass3_link.NEED_READS_PER_WINDOW, 1)

    needs = await _data(essen_link, "needs_get", NEEDS)
    assert (needs["picnic_live"], needs["picnic_error"]) == (False, NEEDS_RATE_LIMITED)
    assert _bought(needs) == (1, 0, 0, 3)
    assert (len(reads), _need_reads(essen_link)) == (0, 10)

    # A cart that is already known takes no slot, so it still counts.
    async with TestingSessionLocal() as db:
        await plan_ops.cart_and_orders(db, fake_picnic, enabled=True)
    needs = await _data(essen_link, "needs_get", NEEDS)
    assert (needs["picnic_live"], needs["picnic_error"]) == (True, None)
    assert _bought(needs) == (1, 1, 1, 1)


async def test_needs_get_without_picnic_login(stub):
    await _seed_bolognese()

    def nobody_logged_in() -> FakePicnicClient:
        raise PicnicReauthRequired("2FA login required")

    async def refused() -> dict:
        nobody_logged_in()

    logged_out = FakePicnicClient()  # as the real client does it: only the call fails
    logged_out.get_cart = refused
    for factory in (nobody_logged_in, lambda: logged_out):
        link = Ass3Link(_settings(), session_factory=TestingSessionLocal, picnic_factory=factory,
                        transport=httpx.MockTransport(stub.handler))
        try:
            needs = await _data(link, "needs_get", NEEDS)
        finally:
            await link.aclose()
        assert (needs["picnic_live"], needs["picnic_error"]) == (False, NO_LOGIN)
        assert _bought(needs) == (1, 0, 0, 3)
        assert _need_reads(link) == 1  # failed attempts count, or retries would be unlimited


async def test_needs_get_without_picnic_configured(stub, fake_picnic):
    await _seed_bolognese()
    reads = _fill_picnic(fake_picnic)
    link = Ass3Link(_settings(picnic=False), session_factory=TestingSessionLocal,
                    picnic_factory=lambda: fake_picnic, transport=httpx.MockTransport(stub.handler))
    try:
        needs = await _data(link, "needs_get", NEEDS)
    finally:
        await link.aclose()
    assert (needs["picnic_live"], needs["picnic_error"]) == (False, "Picnic ist nicht eingerichtet.")
    assert _bought(needs) == (1, 0, 0, 3)
    assert (len(reads), _need_reads(link)) == (0, 0)


async def test_needs_get_range_limits(essen_link):
    for args in [
        {"start": "2026-12-21", "end": "2027-01-04"},  # 15 days
        {"start": "2026-12-21", "end": "2026-12-20"},
        {"start": "2026-12-21 ", "end": "2026-12-27"},
        {"start": "2026-12-21"},
        NEEDS | {"include_proposed": "true"},
        NEEDS | {"days": 7},
    ]:
        assert await _error(essen_link, "needs_get", args) == "bad_args", args
    assert _need_reads(essen_link) == 0

    for start, end in [("2026-12-21", "2027-01-03"), ("2026-12-21", "2026-12-21")]:
        needs = await _data(essen_link, "needs_get", {"start": start, "end": end})
        assert (needs["start"], needs["end"]) == (start, end)


async def test_needs_get_counts_proposals_only_on_request(essen_link):
    [dish_id] = await _add(Dish(name="Bolognese", ingredients=[_spaghetti()]))
    await _add(_entry("Bolognese", dish_id=dish_id, proposed=True))

    for args in (NEEDS, NEEDS | {"include_proposed": False}):
        needs = await _data(essen_link, "needs_get", args)
        assert (needs["entries"], needs["items"]) == (0, []), args
    needs = await _data(essen_link, "needs_get", NEEDS | {"include_proposed": True})
    assert (needs["entries"], len(needs["items"])) == (1, 1)


async def test_needs_get_carries_unsure_equivalents_and_flags(essen_link):
    [dish_id] = await _add(Dish(name="Bolognese", servings=2, ingredients=[
        _spaghetti(link_state="unsure"),
        DishIngredient(name="Lauch", amount="1 Stange", link_state="new"),
        DishIngredient(name="Oregano", link_state="none"),
    ]))
    await _add(_entry("Bolognese", dish_id=dish_id, servings=2))
    async with TestingSessionLocal() as db:
        db.add_all([
            PicnicEanLink(ean="4337256114567", picnic_id="s200", source="equivalent"),
            InventoryItem(barcode="4337256114567", name="ja! Spaghetti", quantity=2),
        ])
        await db.commit()

    needs = await _data(essen_link, "needs_get", NEEDS)

    [item] = needs["items"]
    assert item["unsure"] is True
    assert item["equivalent_stock"] == [{"name": "ja! Spaghetti", "quantity": 2}]
    assert (item["stock"], item["missing"]) == (2, 2)
    # The groomer still looks for one of them, the other it gave up on.
    assert [(row["name"], row["auto_pending"]) for row in needs["unlinked"]] == [
        ("Lauch", True), ("Oregano", False)]
    assert needs["groomer_enabled"] is True
    assert needs["cart_job"] is None


async def test_needs_get_says_when_the_groomer_is_off(stub, fake_picnic):
    link = _link(stub, fake_picnic, groomer=False)
    try:
        assert (await _data(link, "needs_get", NEEDS))["groomer_enabled"] is False
    finally:
        await link.aclose()


# ── needs_to_cart, cart_job_get ──

UNREACHABLE = "Picnic nicht erreichbar"
NOT_TRIED = "nicht mehr versucht"


def _lines(*picnic_ids: str) -> dict:
    return {"items": [{"picnic_id": picnic_id, "count": 1} for picnic_id in picnic_ids]}


def _added(*picnic_ids: str) -> list[dict]:
    """The job's lines for products the catalog doesn't know, one of each."""
    return [{"picnic_id": picnic_id, "name": picnic_id, "count": 1} for picnic_id in picnic_ids]


def _failed(**errors: str) -> list[dict]:
    return [{"picnic_id": picnic_id, "name": picnic_id, "error": e} for picnic_id, e in errors.items()]


async def _job(link: Ass3Link) -> dict | None:
    return (await _data(link, "cart_job_get"))["job"]


async def _start(link: Ass3Link, *picnic_ids: str) -> dict:
    """The job as needs_to_cart answers, without waiting for Picnic. The need is
    read right before, as the apps do."""
    await _data(link, "needs_get", NEEDS)
    async with asyncio.timeout(1):
        return (await _data(link, "needs_to_cart", _lines(*picnic_ids)))["job"]


async def _finish(link: Ass3Link) -> dict:
    """Wait until the job and the push after it are through; the job."""
    await asyncio.wait_for(link._cart_task, 5)
    return await _job(link)


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(1):
        while not condition():
            await asyncio.sleep(0)


def _hold_adds(fake_picnic: FakePicnicClient) -> tuple[list[str], asyncio.Event]:
    """Picnic answers an add only once the event is set; the list says what was asked."""
    asked: list[str] = []
    answer = asyncio.Event()
    add_product = fake_picnic.add_product

    async def held(picnic_id: str, count: int = 1) -> dict:
        asked.append(picnic_id)
        await answer.wait()
        return await add_product(picnic_id, count)

    fake_picnic.add_product = held
    return asked, answer


def _fail_adds(fake_picnic: FakePicnicClient, failures: dict[str, Exception]) -> list[str]:
    """Adding these products fails; the returned list says what was asked."""
    asked: list[str] = []
    add_product = fake_picnic.add_product

    async def failing(picnic_id: str, count: int = 1) -> dict:
        asked.append(picnic_id)
        if picnic_id in failures:
            raise failures[picnic_id]
        return await add_product(picnic_id, count)

    fake_picnic.add_product = failing
    return asked


async def test_needs_to_cart_answers_at_once_and_fills_the_cart_behind(essen_link, fake_picnic):
    async with TestingSessionLocal() as db:
        db.add(PicnicProduct(picnic_id="s200", name="Barilla Spaghetti Nr. 5"))
        await db.commit()
    assert await _job(essen_link) is None

    await _data(essen_link, "needs_get", NEEDS)
    job = (await _data(essen_link, "needs_to_cart", {
        "items": [{"picnic_id": "s200", "count": 3}, {"picnic_id": "s300", "count": 20}]}))["job"]
    assert isinstance(job["id"], str) and job["id"]
    assert datetime.fromisoformat(job["started_at"]).tzinfo is not None
    assert job == {
        "id": job["id"], "state": "running", "total": 2, "done": 0, "added": [], "failed": [],
        "reason": None, "started_at": job["started_at"], "finished_at": None,
    }
    assert fake_picnic.added_products == []

    finished = await _finish(essen_link)
    assert fake_picnic.added_products == [("s200", 3), ("s300", 20)]
    assert finished == job | {
        "state": "done",
        "done": 2,
        "added": [
            {"picnic_id": "s200", "name": "Barilla Spaghetti Nr. 5", "count": 3},
            {"picnic_id": "s300", "name": "s300", "count": 20},  # not in the catalog
        ],
        "finished_at": finished["finished_at"],
    }
    assert datetime.fromisoformat(finished["finished_at"]) >= datetime.fromisoformat(job["started_at"])


async def test_the_loop_and_the_restock_go_on_while_a_job_works(essen_link, fake_picnic, monkeypatch):
    monkeypatch.setattr(ass3_essen, "CART_JOB_PAUSE_S", 60)  # never waited out: the fixture closes the link
    asked, answer = _hold_adds(fake_picnic)

    await _start(essen_link, "s1", "s2")
    await _until(lambda: asked == ["s1"])
    assert restock_lock.locked()
    async with asyncio.timeout(1):
        await _data(essen_link, "plan_week", WEEK)
        job = await _job(essen_link)
    assert (job["state"], job["done"], job["added"]) == ("running", 0, [])

    answer.set()
    await _until(lambda: essen_link._cart_job.done == 1)
    async with asyncio.timeout(0.2), restock_lock:
        pass
    await asyncio.sleep(0.05)  # the second line would be in by now without the pause
    job = await _job(essen_link)
    assert (job["state"], job["done"], job["added"]) == ("running", 1, _added("s1"))
    assert asked == ["s1"]


async def test_a_job_pauses_before_every_line_but_the_first(fake_picnic):
    assert CART_JOB_PAUSE_S == 2.5
    loop = asyncio.get_running_loop()
    at: list[float] = []

    async def add_product(picnic_id: str, count: int = 1) -> dict:
        at.append(loop.time())
        if picnic_id == "s2":  # a refusal is a request too
            raise PicnicAPIError("PRODUCT_NOT_AVAILABLE", "")
        return {}

    fake_picnic.add_product = add_product
    job = ass3_essen.CartJob(id="j1", total=3, started_at=datetime.now(UTC))
    lines = [(picnic_id, 1, picnic_id) for picnic_id in ("s1", "s2", "s3")]
    await ass3_essen.run_cart_job(job, lines, picnic_factory=lambda: fake_picnic, pause_s=0.1)

    # That the first line doesn't wait is in the test above.
    first, second, third = at
    assert min(second - first, third - second) > 0.09


async def test_closing_the_link_ends_a_running_job(stub, fake_picnic, monkeypatch):
    monkeypatch.setattr(ass3_essen, "CART_JOB_PAUSE_S", 60)
    link = _link(stub, fake_picnic)
    await _start(link, "s1", "s2")
    await _until(lambda: link._cart_job.done == 1)

    await link.aclose()

    assert link._cart_task.cancelled()
    assert fake_picnic.added_products == [("s1", 1)]
    assert stub.snapshots == []


async def test_slots_are_reserved_all_or_nothing(essen_link, fake_picnic):
    essen_link._take_picnic_slots(35)
    await _data(essen_link, "needs_get", NEEDS)
    assert await _error(essen_link, "needs_to_cart", _lines(*"abcdef")) == "rate_limited"
    assert _slots(essen_link) == 35
    assert await _job(essen_link) is None
    assert fake_picnic.added_products == []

    await _start(essen_link, *"abcde")
    assert (await _finish(essen_link))["added"] == _added(*"abcde")
    assert _slots(essen_link) == PICNIC_COMMANDS_PER_WINDOW == 40
    await _data(essen_link, "needs_get", NEEDS)
    assert await _error(essen_link, "needs_to_cart", _lines("f")) == "rate_limited"

    # Once those are out of the window, the longest job fits exactly.
    later = essen_link._clock() + PICNIC_COMMAND_WINDOW_S
    essen_link._clock = lambda: later
    await _start(essen_link, *(f"s{n}" for n in range(40)))
    assert (await _finish(essen_link))["done"] == 40
    assert _slots(essen_link) == 40


async def test_the_longest_need_goes_right_after_reading_it(essen_link, fake_picnic):
    """As the apps do it: look, tap, look again, send."""
    ids = [f"s{n}" for n in range(ass3_essen.CART_JOB_MAX_LINES)]
    for _ in range(4):
        plan_ops.forget_live_cart()
        await _data(essen_link, "needs_get", NEEDS)
    await _start(essen_link, *ids)
    assert (await _finish(essen_link))["added"] == _added(*ids)


async def test_a_job_gives_back_the_lines_it_never_tried(essen_link, fake_picnic):
    essen_link._take_picnic_slots(3)
    failures = {"s2": TimeoutError()}
    _fail_adds(fake_picnic, failures)
    ids = [f"s{n}" for n in range(1, 38)]
    await _start(essen_link, *ids)
    assert _slots(essen_link) == 40
    assert (await _finish(essen_link))["done"] == 2
    assert _slots(essen_link) == 3 + 2

    failures.clear()
    await _start(essen_link, *ids[2:])
    assert (await _finish(essen_link))["done"] == 35
    assert _slots(essen_link) == 40


async def test_a_job_that_could_not_start_takes_no_slots(essen_link):
    def no_database():
        raise RuntimeError("the database is gone")

    essen_link._sessions = no_database
    assert await _error(essen_link, "needs_to_cart", _lines("s1", "s2")) == "internal_error"
    assert _slots(essen_link) == 0


async def test_a_second_job_is_busy(essen_link, fake_picnic):
    _asked, answer = _hold_adds(fake_picnic)
    first = await _start(essen_link, "s1")
    assert await _error(essen_link, "needs_to_cart", _lines("s2")) == "busy"
    assert _slots(essen_link) == 1
    # Said before the window is looked at, which would refuse this one too.
    assert await _error(essen_link, "needs_to_cart", _lines(*(f"s{n}" for n in range(40)))) == "busy"

    answer.set()
    finished = await _finish(essen_link)
    assert (finished["id"], finished["state"]) == (first["id"], "done")
    assert fake_picnic.added_products == [("s1", 1)]

    # The finished one stays readable until the next starts.
    second = await _start(essen_link, "s2")
    assert second["id"] != first["id"]
    assert (await _finish(essen_link))["id"] == second["id"]
    assert fake_picnic.added_products == [("s1", 1), ("s2", 1)]


async def test_a_rejected_line_is_noted_and_the_rest_goes_on(essen_link, fake_picnic):
    asked = _fail_adds(fake_picnic, {
        "s1": PicnicAPIError("PRODUCT_NOT_AVAILABLE", "Nicht verfügbar"),
        "s3": PicnicAPIError("MAX_COUNT_REACHED", ""),
    })
    await _start(essen_link, "s1", "s2", "s3", "s4")

    job = await _finish(essen_link)
    assert (job["state"], job["reason"], job["done"], job["total"]) == ("done", None, 4, 4)
    assert job["added"] == _added("s2", "s4")
    assert job["failed"] == _failed(s1="Nicht verfügbar", s3="MAX_COUNT_REACHED")
    assert asked == ["s1", "s2", "s3", "s4"]


async def test_unreachable_picnic_stops_and_marks_the_rest(essen_link, fake_picnic):
    await _data(essen_link, "needs_get", NEEDS)
    assert plan_ops.live_cart_fresh()
    asked = _fail_adds(fake_picnic, {"s2": TimeoutError()})
    await _start(essen_link, "s1", "s2", "s3", "s4")

    job = await _finish(essen_link)
    assert (job["state"], job["reason"], job["done"], job["total"]) == ("stopped", UNREACHABLE, 2, 4)
    assert job["finished_at"] is not None
    assert job["added"] == _added("s1")
    assert job["failed"] == _failed(s2=UNREACHABLE, s3=NOT_TRIED, s4=NOT_TRIED)
    assert asked == ["s1", "s2"]  # never a second time: it may have arrived
    assert not plan_ops.live_cart_fresh()


# The library warns on every read of the deliveries, which the push after a job does.
@pytest.mark.filterwarnings("ignore:The option to show unsummarized deliveries")
async def test_an_add_that_is_never_answered_fails_and_frees_everything(stub, picnic_wire):
    picnic_wire.silent = {"/cart/add_product"}
    link = _link(stub, PicnicClient())
    try:
        await _start(link, "s1", "s2")
        job = await _finish(link)
        assert (job["state"], job["reason"], job["done"]) == ("stopped", UNREACHABLE, 1)
        assert (job["added"], job["failed"]) == ([], _failed(s1=UNREACHABLE, s2=NOT_TRIED))
        assert picnic_wire.paths.count("/cart/add_product") == 1
        assert not restock_lock.locked()
        assert _slots(link) == 1  # s2 was never sent

        picnic_wire.silent = set()
        await _start(link, "s2")
        assert (await _finish(link))["state"] == "done"
    finally:
        await link.aclose()


@pytest.mark.filterwarnings("ignore:The option to show unsummarized deliveries")
async def test_a_push_that_is_never_answered_lets_the_next_job_start(stub, picnic_wire):
    picnic_wire.answers = {"/deliveries/summary": []}
    link = _link(stub, PicnicClient())
    try:
        await _start(link, "s1")
        picnic_wire.silent = {"/cart"}
        assert (await _finish(link))["added"] == _added("s1")
        assert picnic_wire.paths == ["/cart", "/deliveries/summary", "/cart/add_product", "/cart"]
        assert ["cart" in snapshot for snapshot in stub.snapshots] == [False]

        picnic_wire.silent = set()
        await _start(link, "s2")
        assert (await _finish(link))["added"] == _added("s2")
    finally:
        await link.aclose()


@pytest.mark.parametrize("missing", [PicnicReauthRequired, PicnicNotConfigured])
async def test_missing_login_stops_with_its_reason(essen_link, fake_picnic, missing):
    asked = _fail_adds(fake_picnic, {"s2": missing("no login")})
    await _start(essen_link, "s1", "s2", "s3")
    job = await _finish(essen_link)
    assert (job["state"], job["reason"], job["done"]) == ("stopped", NO_LOGIN, 1)
    assert job["added"] == _added("s1")
    assert job["failed"] == _failed(s2=NOT_TRIED, s3=NOT_TRIED)
    assert asked == ["s1", "s2"]

    def nobody_logged_in() -> FakePicnicClient:
        raise missing("no login")

    await _data(essen_link, "needs_get", NEEDS)
    essen_link._picnic_factory = nobody_logged_in  # gone since the need was read
    await _data(essen_link, "needs_to_cart", _lines("s1", "s2"))
    job = await _finish(essen_link)
    assert (job["state"], job["reason"], job["done"]) == ("stopped", NO_LOGIN, 0)
    assert (job["added"], job["failed"]) == ([], _failed(s1=NOT_TRIED, s2=NOT_TRIED))


async def test_a_crash_in_the_job_stops_it_and_never_gets_out(fake_picnic):
    job = ass3_essen.CartJob(id="j1", total=2, started_at=datetime.now(UTC))
    lines = [("s1", 1, "s1"), ("s2", 1, "s2")]
    await ass3_essen.run_cart_job(job, lines, picnic_factory=lambda: fake_picnic, pause_s=None)

    crashed = job.payload()
    assert (crashed["state"], crashed["reason"]) == ("stopped", "Zuhause ist ein Fehler passiert.")
    assert crashed["finished_at"] is not None
    assert (crashed["added"], crashed["failed"]) == (_added("s1"), _failed(s2=NOT_TRIED))


async def test_the_end_forgets_the_cart_cache_and_pushes_with_picnic(essen_link, stub, fake_picnic):
    await _seed_bolognese()
    _fill_picnic(fake_picnic)
    assert _bought(await _data(essen_link, "needs_get", NEEDS)) == (1, 1, 1, 1)

    stub.commands = [_cmd("needs_to_cart", _lines("s200"))]
    await essen_link.poll_once()
    assert [r["ok"] for r in stub.results] == [True]
    await _finish(essen_link)

    [snapshot] = stub.snapshots
    assert [(i["picnic_id"], i["count"]) for i in snapshot["cart"]["items"]] == [("s200", 2)]
    assert _bought(await _data(essen_link, "needs_get", NEEDS)) == (1, 2, 1, 0)

    # Within a minute of that read the next job's push goes without the cart.
    await _start(essen_link, "s200")
    await _finish(essen_link)
    assert ["cart" in snapshot for snapshot in stub.snapshots] == [True, False]


def _mirrored(stub: Ass3Stub) -> list[dict[str, int]]:
    """The carts ass3 was sent, in order."""
    return [{i["picnic_id"]: i["count"] for i in s["cart"]["items"]} for s in stub.snapshots if "cart" in s]


async def test_a_cart_command_during_the_read_for_a_snapshot_wins(essen_link, stub, fake_picnic):
    _fill_picnic(fake_picnic)
    _while_reading_orders(
        fake_picnic, lambda: _data(essen_link, "cart_add", {"picnic_id": "s200", "count": 1}))

    await essen_link.push_snapshot(picnic=True)

    assert _mirrored(stub) == [{"s200": 2}]
    assert "orders" in stub.snapshots[-1]


async def test_a_job_right_after_a_live_read_still_reaches_the_mirror(stub, fake_picnic, monkeypatch):
    monkeypatch.setattr(ass3_link, "FINGERPRINT_EVERY_S", 0)
    link = _link(stub, fake_picnic)
    now = 1000.0
    link._clock = lambda: now
    loop = asyncio.create_task(link._snapshot_loop())

    async def quiet_at(moment: float) -> None:
        """The loop has a few looks then, and reads nothing."""
        nonlocal now
        now, carts = moment, len(_mirrored(stub))
        await asyncio.sleep(0.2)
        assert len(_mirrored(stub)) == carts

    async def read_at(moment: float) -> dict[str, int]:
        nonlocal now
        now, carts = moment, len(_mirrored(stub))
        await _until(lambda: len(_mirrored(stub)) > carts)
        return _mirrored(stub)[-1]

    try:
        await _until(lambda: len(stub.snapshots) == 1)
        now = 1010.0
        await _start(link, "s1")
        await _finish(link)
        await quiet_at(1059)                    # not twice within a minute
        assert _mirrored(stub) == [{}]
        assert await read_at(1060) == {"s1": 1}
        await quiet_at(1060 + 1799)             # and from then on every half an hour, as before
        assert await read_at(1060 + 1800) == {"s1": 1}
    finally:
        loop.cancel()
        await link.aclose()


async def test_needs_to_cart_without_picnic_configured(stub, fake_picnic):
    link = Ass3Link(_settings(picnic=False), session_factory=TestingSessionLocal,
                    picnic_factory=lambda: fake_picnic, transport=httpx.MockTransport(stub.handler))
    try:
        assert await _error(link, "needs_to_cart", _lines("s1")) == "picnic_not_configured"
        assert await _job(link) is None
    finally:
        await link.aclose()
    assert fake_picnic.added_products == []


async def test_needs_to_cart_limits(essen_link):
    for items in [
        [],
        _lines(*(f"s{n}" for n in range(41)))["items"],
        [{"picnic_id": "s1", "count": 21}],
        [{"picnic_id": "s1", "count": 0}],
        [{"picnic_id": "s1", "count": "2"}],
        [{"picnic_id": "s1"}],
        [{"picnic_id": "", "count": 1}],
        [{"picnic_id": "s" * 65, "count": 1}],
        [{"picnic_id": "s1", "count": 1, "name": "Milch"}],
        [{"picnic_id": "s1", "count": 1}, {"picnic_id": "", "count": 1}],
    ]:
        assert await _error(essen_link, "needs_to_cart", {"items": items}) == "bad_args", items
    assert await _error(essen_link, "needs_to_cart") == "bad_args"
    assert await _error(essen_link, "cart_job_get", {"id": "j1"}) == "bad_args"
    assert _slots(essen_link) == 0
    assert await _job(essen_link) is None


async def test_needs_get_carries_the_running_job(essen_link, fake_picnic):
    _asked, answer = _hold_adds(fake_picnic)
    job = await _start(essen_link, "s1")
    assert (await _data(essen_link, "needs_get", NEEDS))["cart_job"] == job

    answer.set()
    finished = await _finish(essen_link)
    assert finished["state"] == "done"
    assert (await _data(essen_link, "needs_get", NEEDS))["cart_job"] == finished


async def test_needs_get_during_the_end_of_a_job_never_says_done_with_the_old_cart(essen_link, fake_picnic):
    """The apps fill the cart with what is still missing unless a job is running,
    so an answer from before the last add has to say that one was."""
    await _seed_bolognese()
    _fill_picnic(fake_picnic)
    _asked, answer = _hold_adds(fake_picnic)
    await _start(essen_link, "s200")
    plan_ops.forget_live_cart()  # a minute later, say: the next need is read live

    async def the_job_ends() -> None:
        answer.set()
        await _until(lambda: essen_link._cart_job.state == "done")

    _while_reading_orders(fake_picnic, the_job_ends)
    needs = await _data(essen_link, "needs_get", NEEDS)
    assert (_bought(needs), needs["cart_job"]["state"]) == ((1, 1, 1, 1), "running")

    needs = await _data(essen_link, "needs_get", NEEDS)
    assert (_bought(needs), needs["cart_job"]["state"]) == ((1, 2, 1, 0), "done")


# ── The meals in the snapshot ──


async def _change(model: type, row_id: int, **values) -> None:
    async with TestingSessionLocal() as db:
        row = await db.get(model, row_id)
        for name, value in values.items():
            setattr(row, name, value)
        await db.commit()


async def test_snapshot_carries_three_days_of_meals(essen_link):
    ids = await _seed_week()  # with yesterday's "Zu früh" and "Pizza" in six days
    await _add(
        _entry("Vier Tage", TODAY + timedelta(days=3)),
        _entry("Müsli", slot="frueh"),
        _entry("Salat", position=1),
        _entry("Suppe", TOMORROW),
    )
    async with TestingSessionLocal() as db:
        meals = (await build_snapshot(db, today=TODAY, groomer_enabled=True))["meals"]

    assert set(meals) == {"start", "days", "persons", "entries"}
    assert (meals["start"], meals["days"]) == ("2026-12-21", 3)
    assert meals["persons"] == [{"id": ids["Anna"], "name": "Anna"}, {"id": ids["Ben"], "name": "Ben"}]
    # In plan order, with the proposal, and each entry just as plan_week has it.
    assert [e["title"] for e in meals["entries"]] == ["Müsli", "Curry vom Blech", "Salat", "Suppe", "Auflauf"]
    week = await _data(essen_link, "plan_week", {"start": "2026-12-21", "days": 3})
    assert meals["entries"] == week["entries"]
    assert [e["title"] for e in meals["entries"] if e["pending"]] == ["Müsli", "Salat", "Suppe"]


async def test_the_link_pushes_meals_for_its_today(essen_link, stub):
    await _add(_entry("Pizza"))
    await essen_link.push_snapshot()
    meals = stub.snapshots[-1]["meals"]
    assert (meals["start"], meals["days"]) == ("2026-12-21", 3)
    assert [(e["title"], e["pending"]) for e in meals["entries"]] == [("Pizza", True)]


async def test_the_link_pushes_no_pending_meals_with_the_groomer_off(stub, fake_picnic):
    await _add(_entry("Pizza"))
    link = _link(stub, fake_picnic, groomer=False)
    try:
        await link.push_snapshot()
    finally:
        await link.aclose()
    assert [e["pending"] for e in stub.snapshots[-1]["meals"]["entries"]] == [False]


async def test_fingerprint_changes_with_the_plan_and_at_midnight(stub, fake_picnic):
    link = _link(stub, fake_picnic)
    after_midnight = _link(stub, fake_picnic, today=TOMORROW)
    try:
        empty = await link._fingerprint()
        assert await link._fingerprint() == empty
        assert await after_midnight._fingerprint() != empty  # though no meal is planned

        [pizza] = await _add(_entry("Pizza"))
        planned = await link._fingerprint()
        assert planned != empty

        async with TestingSessionLocal() as db:
            await db.delete(await db.get(MealPlanEntry, pizza))
            await db.commit()
        assert await link._fingerprint() == empty
    finally:
        await link.aclose()
        await after_midnight.aclose()


#: Per field of an entry in `meals`: which row to change, and how, for only that field to differ.
FIELD_CHANGES = {
    "day": ("Curry vom Blech", {"day": TOMORROW}),
    "slot": ("Curry vom Blech", {"slot": "mittag"}),
    "position": ("Curry vom Blech", {"position": 3}),
    "title": ("Curry vom Blech", {"title": "Curry aus dem Ofen"}),
    "note": ("Curry vom Blech", {"note": "mild"}),
    "servings": ("Curry vom Blech", {"servings": None}),
    "proposed": ("Curry vom Blech", {"proposed": True}),
    "dish_name": ("Curry", {"name": "Thai-Curry"}),
    "unsure": ("Kokosmilch", {"link_state": "manual"}),
    "pending": ("Pizza", {"groomed_at": GROOMED}),
}


@pytest.mark.parametrize("field", FIELD_CHANGES)
async def test_fingerprint_changes_with_each_field_that_is_sent(essen_link, field):
    async def meals() -> dict[int, dict]:
        async with TestingSessionLocal() as db:
            sent = await ass3_essen.build_meals(db, TODAY, groomer_enabled=True)
        return {e["id"]: e for e in sent["entries"]}

    milk = DishIngredient(name="Kokosmilch", link_state="unsure", picnic_id="s2")
    curry = Dish(name="Curry", ingredients=[milk])
    await _add(curry)
    rows = [_entry("Curry vom Blech", dish_id=curry.id, note="scharf", servings=3), _entry("Pizza", TOMORROW)]
    await _add(*rows)
    row = {"Curry": curry, "Kokosmilch": milk} | {r.title: r for r in rows}
    fingerprint, before = await essen_link._fingerprint(), await meals()

    name, change = FIELD_CHANGES[field]
    await _change(type(row[name]), row[name].id, **change)

    after = await meals()
    assert {key for i in before for key in before[i] if before[i][key] != after[i][key]} == {field}
    assert await essen_link._fingerprint() != fingerprint


async def test_fingerprint_changes_with_the_dish_and_who_eats(essen_link):
    ids = await _seed_week()
    seen = [await essen_link._fingerprint()]

    async def differs() -> bool:
        seen.append(await essen_link._fingerprint())
        return seen[-1] not in seen[:-1]

    await _data(essen_link, "plan_entry_update", {"id": ids["Curry vom Blech"], "person_ids": [ids["Ben"]]})
    assert await differs()
    await _change(MealPlanEntry, ids["Curry vom Blech"], dish_id=None)
    assert await differs()
    await _change(Person, ids["Anna"], name="Anne")  # she eats nothing planned here any more
    assert await differs()
    await _add(Person(name="Cem"))
    assert await differs()


async def test_fingerprint_ignores_what_is_not_sent(essen_link):
    ids = await _seed_week()
    before = await essen_link._fingerprint()
    await _add(_entry("Nächsten Monat", TODAY + timedelta(days=31)), _entry("Gestern", YESTERDAY), Dish(name="Suppe"))
    await _change(Person, ids["Anna"], preferences="vegan")
    await _change(Dish, ids["Curry"], instructions="Kochen.")
    await _change(MealPlanEntry, ids["Curry vom Blech"], groomed_at=GROOMED)  # has a dish: never pending
    assert await essen_link._fingerprint() == before
