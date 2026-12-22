"""The week plan's writers, shared by the planner page and the ass3 link.

The endpoints on top of them are covered in test_planner*.py; here it is what
a second caller relies on: nothing commits, the errors, the return values.
"""

from datetime import date, datetime

import pytest
from sqlalchemy import select

from app.models.meal_plan import Dish, MealPlanEntry
from app.schemas.planner import EntryIn, EntryUpdate
from app.services import plan_ops
from app.services.meal_plan import PlanError, UnknownPerson
from app.services.picnic.client import PicnicAPIError, PicnicNotConfigured, PicnicReauthRequired
from tests.conftest import TestingSessionLocal
from tests.fixtures.picnic.fake_client import FakePicnicClient

MONDAY = date(2026, 12, 21)
TUESDAY = date(2026, 12, 22)
SUNDAY = date(2026, 12, 27)
NEXT_WEEK = date(2026, 12, 28)
GROOMED = datetime(2026, 12, 20, 8, 0)


@pytest.fixture(autouse=True)
def no_cached_cart():
    plan_ops.forget_live_cart()
    yield
    plan_ops.forget_live_cart()


async def _dish(name: str, *, draft: bool = False) -> int:
    async with TestingSessionLocal() as db:
        dish = Dish(name=name, draft=draft)
        db.add(dish)
        await db.commit()
        return dish.id


async def _entry(title: str, day: date = MONDAY, **columns) -> int:
    async with TestingSessionLocal() as db:
        entry = MealPlanEntry(day=day, slot="abend", title=title, **columns)
        db.add(entry)
        await db.commit()
        return entry.id


async def _entries() -> dict[str, MealPlanEntry]:
    """What is stored, by title."""
    async with TestingSessionLocal() as db:
        return {e.title: e for e in (await db.execute(select(MealPlanEntry))).scalars()}


async def _dishes() -> dict[str, bool]:
    """The stored dishes: name -> draft."""
    async with TestingSessionLocal() as db:
        return {d.name: d.draft for d in (await db.execute(select(Dish))).scalars()}


async def _update(entry_id: int, **fields) -> bool:
    async with TestingSessionLocal() as db:
        reopened = await plan_ops.update_entry(
            db, await db.get(MealPlanEntry, entry_id), EntryUpdate(**fields)
        )
        await db.commit()
        return reopened


# --- Entries ---


async def test_create_entry_takes_the_title_and_only_flushes():
    dish_id = await _dish("Bolognese")
    async with TestingSessionLocal() as db:
        typed = await plan_ops.create_entry(db, EntryIn(day=MONDAY, slot="abend", title=" Pizza ", note=" scharf "))
        named = await plan_ops.create_entry(db, EntryIn(day=MONDAY, slot="abend", dish_id=dish_id))
        assert (typed.title, typed.note, typed.dish_id, typed.position) == ("Pizza", "scharf", None, 0)
        assert (named.title, named.dish_id, named.position) == ("Bolognese", dish_id, 1)
        assert typed.id and named.id
        await db.rollback()
    assert await _entries() == {}


async def test_create_entry_with_an_unknown_dish_is_not_found():
    async with TestingSessionLocal() as db:
        with pytest.raises(plan_ops.NotFound) as caught:
            await plan_ops.create_entry(db, EntryIn(day=MONDAY, slot="abend", dish_id=999, title="Pizza"))
    assert caught.value.what == "dish"
    assert await _entries() == {}


async def test_unknown_person_is_its_own_plan_error():
    entry_id = await _entry("Suppe")
    async with TestingSessionLocal() as db:
        with pytest.raises(UnknownPerson) as creating:
            await plan_ops.create_entry(db, EntryIn(day=MONDAY, slot="abend", title="x", person_ids=[999]))
        with pytest.raises(UnknownPerson) as updating:
            await plan_ops.update_entry(
                db, await db.get(MealPlanEntry, entry_id), EntryUpdate(person_ids=[999]))
    for caught in (creating, updating):
        assert isinstance(caught.value, PlanError)
        assert str(caught.value) == "Unbekannte Person"


async def test_update_reports_reopened_only_for_a_new_title_without_dish():
    typed = await _entry("Pizza", groomed_at=GROOMED)
    cooked = await _entry("Bolognese", dish_id=await _dish("Bolognese"), groomed_at=GROOMED)

    assert await _update(typed, note="mit Salat", day=TUESDAY, servings=3) is False
    assert (await _entries())["Pizza"].groomed_at == GROOMED
    assert await _update(typed, title="Pizza Margherita") is True
    assert await _update(cooked, title="Bolognese für Gäste") is False

    stored = await _entries()
    assert stored["Pizza Margherita"].groomed_at is None
    assert stored["Bolognese für Gäste"].groomed_at == GROOMED

    with pytest.raises(PlanError, match="Der Titel darf nicht leer sein."):
        await _update(typed, title="  ")
    assert "Pizza Margherita" in await _entries()


async def test_update_with_the_unchanged_title_does_not_reopen():
    """The apps send the title with every change."""
    entry_id = await _entry("Pizza", groomed_at=GROOMED)

    assert await _update(entry_id, title="Pizza", note="mit Salat") is False
    assert await _update(entry_id, title="  Pizza ", servings=3) is False

    entry = (await _entries())["Pizza"]
    assert (entry.groomed_at, entry.note, entry.servings) == (GROOMED, "mit Salat", 3)


async def test_the_other_writers_only_flush_too():
    entry_id = await _entry("Pizza", proposed=True)
    async with TestingSessionLocal() as db:
        entry = await db.get(MealPlanEntry, entry_id)
        copy = await plan_ops.copy_entry(db, entry, TUESDAY, "mittag")
        assert (copy.title, copy.day, copy.slot, copy.proposed) == ("Pizza", TUESDAY, "mittag", True)
        assert copy.id != entry_id
        await plan_ops.update_entry(db, entry, EntryUpdate(title="Suppe"))
        await plan_ops.set_proposals(db, MONDAY, MONDAY, None, accept=True)
        await plan_ops.delete_entry(db, entry)
        await db.rollback()
    stored = await _entries()
    assert [(e.id, e.day, e.proposed) for e in stored.values()] == [(entry_id, MONDAY, True)]
    assert list(stored) == ["Pizza"]


# --- Proposals ---


async def _proposals() -> tuple[int, int]:
    """Two proposed drafts in the week; around them what must stay as it is."""
    curry = await _entry("Curry", proposed=True, dish_id=await _dish("Curry", draft=True))
    dal = await _entry("Dal", TUESDAY, proposed=True, dish_id=await _dish("Dal", draft=True))
    await _entry("Reste")
    await _entry("Quiche", NEXT_WEEK, proposed=True, dish_id=await _dish("Quiche", draft=True))
    return curry, dal


async def _set_proposals(ids: list[int] | None, *, accept: bool) -> int:
    async with TestingSessionLocal() as db:
        changed = await plan_ops.set_proposals(db, MONDAY, SUNDAY, ids, accept=accept)
        await db.commit()
        return changed


async def test_set_proposals_accepts_or_discards_and_cleans_up_drafts():
    curry, _dal = await _proposals()

    assert await _set_proposals([curry], accept=True) == 1
    assert {title: e.proposed for title, e in (await _entries()).items()} == {
        "Curry": False, "Dal": True, "Reste": False, "Quiche": True}
    assert await _dishes() == {"Curry": False, "Dal": True, "Quiche": True}

    # Accepted is no proposal any more: naming it discards nothing.
    assert await _set_proposals([curry], accept=False) == 0
    assert await _set_proposals(None, accept=False) == 1
    assert set(await _entries()) == {"Curry", "Reste", "Quiche"}
    assert await _dishes() == {"Curry": False, "Quiche": True}


async def test_set_proposals_with_an_empty_id_list_changes_nothing():
    await _proposals()

    for accept in (True, False):
        assert await _set_proposals([], accept=accept) == 0
        assert {t for t, e in (await _entries()).items() if e.proposed} == {"Curry", "Dal", "Quiche"}

    assert await _set_proposals(None, accept=True) == 2          # None: all in the range
    assert {t for t, e in (await _entries()).items() if e.proposed} == {"Quiche"}


# --- Cart and open orders ---


async def test_cart_cache_is_shared_and_can_be_forgotten(monkeypatch):
    picnic = FakePicnicClient()
    picnic.deliveries_summary = []
    picnic.cart_items = {"s200": 1}

    async def read(client=picnic, enabled=True):
        async with TestingSessionLocal() as db:
            return await plan_ops.cart_and_orders(db, client, enabled=enabled)

    # What could not be read is not remembered.
    assert await read(enabled=False) == ({}, {}, "Picnic ist nicht eingerichtet.")
    assert await read(client=None) == ({}, {}, "Picnic-Anmeldung fehlt oder ist abgelaufen.")
    assert plan_ops.live_cart_fresh() is False

    assert await read() == ({"s200": 1}, {}, None)
    assert plan_ops.live_cart_fresh() is True
    picnic.cart_items = {"s200": 5}
    assert await read() == ({"s200": 1}, {}, None)               # still the first answer

    plan_ops.forget_live_cart()
    assert plan_ops.live_cart_fresh() is False
    assert await read() == ({"s200": 5}, {}, None)

    monkeypatch.setattr(plan_ops, "LIVE_MAX_AGE", 0.0)           # a minute later
    assert plan_ops.live_cart_fresh() is False


async def test_a_read_the_cart_changed_under_is_not_cached(monkeypatch):
    picnic = FakePicnicClient()
    picnic.deliveries_summary = []
    picnic.cart_items = {"s200": 1}

    async def read():
        async with TestingSessionLocal() as db:
            return await plan_ops.cart_and_orders(db, picnic, enabled=True)

    async def changed_meanwhile():
        picnic.cart_items = {"s200": 2}
        plan_ops.forget_live_cart()
        return []

    with monkeypatch.context() as overlap:
        overlap.setattr(picnic, "get_deliveries", changed_meanwhile)  # read after the cart
        assert await read() == ({"s200": 1}, {}, None)  # what it found, from before the change
    assert plan_ops.live_cart_fresh() is False
    assert await read() == ({"s200": 2}, {}, None)
    assert plan_ops.live_cart_fresh() is True


@pytest.mark.parametrize("call", ["get_cart", "get_deliveries"])
@pytest.mark.parametrize(("failure", "reason"), [
    (PicnicReauthRequired("2FA login required"), "Picnic-Anmeldung fehlt oder ist abgelaufen."),
    (PicnicNotConfigured("not set"), "Picnic-Anmeldung fehlt oder ist abgelaufen."),
    (PicnicAPIError("BLOCKED", "Zu viele Anfragen"), "Picnic hat die Anfrage abgelehnt: Zu viele Anfragen"),
    (PicnicAPIError("HTTP_429", ""), "Picnic hat die Anfrage abgelehnt: HTTP_429"),
    (RuntimeError("connection reset"), "Korb und offene Bestellungen konnten nicht gelesen werden."),
])
async def test_a_failed_read_gives_the_reason_and_is_not_cached(monkeypatch, call, failure, reason):
    picnic = FakePicnicClient()
    picnic.deliveries_summary = []
    picnic.cart_items = {"s200": 1}

    async def fails():
        raise failure

    async def read():
        async with TestingSessionLocal() as db:
            return await plan_ops.cart_and_orders(db, picnic, enabled=True)

    with monkeypatch.context() as broken:
        broken.setattr(picnic, call, fails)
        # Nothing counts, not even a cart that was read before the orders failed.
        assert await read() == ({}, {}, reason)
    assert plan_ops.live_cart_fresh() is False
    assert await read() == ({"s200": 1}, {}, None)  # the next one asks again
