"""Groomer task "Einträge -> Gericht": typed plan entries get a saved or a new dish.

Claude is a fake (tests.groomer_fakes); dishes are saved through apply_dish
like the planner does, so new ingredients get their real link states.
"""

import json
from datetime import UTC, date, datetime, timedelta
from itertools import product

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.models.groom import GroomLog
from app.models.meal_plan import Dish, MealPlanEntry
from app.models.person import Person
from app.schemas.planner import DishIn, IngredientIn
from app.services import ai_planner
from app.services.ai_json import AIError
from app.services.groomer import entries, entry_prompt, ingredients
from app.services.groomer.base import TaskResult
from app.services.meal_plan import apply_dish
from tests.conftest import TestingSessionLocal
from tests.groomer_fakes import FakeAI

TODAY = date(2026, 12, 21)
YESTERDAY = date(2026, 12, 20)
TUESDAY = date(2026, 12, 22)
SUNDAY = date(2026, 12, 27)

NO_DISH = {"name": "", "portionen": 0, "zubereitung": "", "zutaten": []}


def link(entry_id: int, dish_id: int, *, sicher: bool = True, grund: str = "Dasselbe Essen.") -> dict:
    return {"id": entry_id, "gericht_id": dish_id, "neues_gericht": NO_DISH, "sicher": sicher,
            "grund": grund}


def new(entry_id: int, name: str, *zutaten: tuple, portionen: int = 2, sicher: bool = True,
        grund: str = "Lässt sich kochen.", zubereitung: str = "1. Kochen.") -> dict:
    """A new-dish answer; each of `zutaten` is (name, menge, grundzutat)."""
    return {"id": entry_id, "gericht_id": 0,
            "neues_gericht": {"name": name, "portionen": portionen, "zubereitung": zubereitung,
                              "zutaten": [{"name": n, "menge": m, "grundzutat": g} for n, m, g in zutaten]},
            "sicher": sicher, "grund": grund}


def nothing(entry_id: int, grund: str = "Reste brauchen kein Rezept.") -> dict:
    return {"id": entry_id, "gericht_id": 0, "neues_gericht": NO_DISH, "sicher": True, "grund": grund}


def answer(*items: dict) -> dict:
    return {"eintraege": list(items)}


async def _dish(name: str, *ingredient_names: str, draft: bool = False) -> int:
    async with TestingSessionLocal() as db:
        dish = Dish(draft=draft)
        await apply_dish(db, dish, DishIn(name=name, ingredients=[IngredientIn(name=n) for n in ingredient_names]))
        db.add(dish)
        await db.commit()
        return dish.id


async def _persons(*names: str) -> list[int]:
    async with TestingSessionLocal() as db:
        persons = [Person(name=name) for name in names]
        db.add_all(persons)
        await db.commit()
        return [p.id for p in persons]


async def _entry(title: str, day: date = TUESDAY, *, slot: str = "abend", note: str = "",
                 persons: tuple[int, ...] = (), proposed: bool = False, dish_id: int | None = None,
                 groomed_at: datetime | None = None) -> int:
    async with TestingSessionLocal() as db:
        entry = MealPlanEntry(day=day, slot=slot, title=title, note=note, proposed=proposed,
                              dish_id=dish_id, groomed_at=groomed_at)
        entry.persons = [await db.get(Person, p) for p in persons]
        db.add(entry)
        await db.commit()
        return entry.id


async def _hand_link(entry_id: int, dish_id: int) -> None:
    """A dish put on the entry by someone else (a person, another run): not through the groomer."""
    async with TestingSessionLocal() as db:
        (await db.get(MealPlanEntry, entry_id)).dish_id = dish_id
        await db.commit()


async def _run(ai, **kwargs) -> TaskResult:
    async with TestingSessionLocal() as db:
        return await entries.run(db, ai, run_id="r1", today=TODAY, **kwargs)


async def _get(entry_id: int) -> MealPlanEntry | None:
    async with TestingSessionLocal() as db:
        return await db.get(MealPlanEntry, entry_id)


async def _entries() -> list[MealPlanEntry]:
    async with TestingSessionLocal() as db:
        return list((await db.execute(select(MealPlanEntry).order_by(MealPlanEntry.id))).scalars())


async def _dishes() -> dict[str, Dish]:
    """Every dish by name, ingredients loaded."""
    async with TestingSessionLocal() as db:
        return {d.name: d for d in (await db.execute(select(Dish).order_by(Dish.id))).scalars()}


async def _log() -> list[GroomLog]:
    async with TestingSessionLocal() as db:
        return list((await db.execute(select(GroomLog).order_by(GroomLog.id))).scalars())


async def _pending() -> int:
    async with TestingSessionLocal() as db:
        return await entries.pending_count(db, TODAY)


def _sent(ai: FakeAI, index: int = 0) -> dict:
    return json.loads(ai.requests[index]["messages"][0]["content"])


def _just_now(value: datetime | None) -> bool:
    """Set by this test run, in the codebase's naive UTC."""
    return value is not None and abs(datetime.now(UTC).replace(tzinfo=None) - value) < timedelta(minutes=1)


async def _log_for(entry_id: int) -> GroomLog:
    [row] = [row for row in await _log() if row.target == f"entry:{entry_id}"]
    return row


async def _act(client: AsyncClient, row: GroomLog, action: str):
    return await client.post(f"/api/groomer/log/{row.id}/{action}")


async def test_links_a_saved_dish_and_keeps_the_typed_title():
    bolognese = await _dish("Spaghetti Bolognese", "Spaghetti")
    curry = await _dish("Linsencurry", "Linsen")
    await _dish("Entwurf des Assistenten", "Reis", draft=True)
    anna, ben = await _persons("Anna", "Ben")
    entry_id = await _entry("Spaghetti Bolo", TUESDAY, note="extra scharf", persons=(anna, ben))
    assert await _pending() == 1
    ai = FakeAI([answer(link(entry_id, bolognese, grund="„Bolo“ ist die Kurzform."))])

    result = await _run(ai)

    assert result == TaskResult(done=1, changed=1, suggested=0, more=False, error=None)
    entry = await _get(entry_id)
    assert (entry.dish_id, entry.title) == (bolognese, "Spaghetti Bolo")
    assert _just_now(entry.groomed_at)
    [row] = await _log()
    assert (row.kind, row.target, row.status, row.unsure, row.run_id) == (
        "entry_dish", f"entry:{entry_id}", "applied", False, "r1")
    assert (row.before, row.after) == (
        {"dish_id": None, "title": "Spaghetti Bolo"}, {"dish_id": bolognese, "created": False})
    assert row.summary == "„Spaghetti Bolo“ am 22.12. → Gericht „Spaghetti Bolognese“"
    assert row.reason == "„Bolo“ ist die Kurzform."
    assert await _pending() == 0

    [request] = ai.requests
    assert request["system"] == entries.ENTRY_PROMPT
    assert request["output_config"] == {
        "effort": "medium",
        "format": {"type": "json_schema", "schema": entries.ENTRY_SCHEMA},
    }
    # Saved dishes by name, drafts left out.
    assert _sent(ai) == {
        "gerichte": [{"id": curry, "name": "Linsencurry"}, {"id": bolognese, "name": "Spaghetti Bolognese"}],
        "eintraege": [{"id": entry_id, "titel": "Spaghetti Bolo", "notiz": "extra scharf", "personen": 2}],
    }


async def test_creates_a_dish_whose_ingredients_wait_for_linking():
    anna, ben = await _persons("Anna", "Ben")
    entry_id = await _entry("Kartoffelpuffer mit Apfelmus", SUNDAY, persons=(anna, ben))
    ai = FakeAI([answer(new(entry_id, "Kartoffelpuffer mit Apfelmus",
                            ("Kartoffeln", "800 g", False), ("Apfelmus", "1 Glas", False),
                            zubereitung="1. Reiben.\n2. Braten.", grund="Lässt sich gut kochen."))])

    result = await _run(ai)

    assert result == TaskResult(done=1, changed=1, suggested=0, more=False, error=None)
    dish = (await _dishes())["Kartoffelpuffer mit Apfelmus"]
    assert (dish.draft, dish.servings, dish.instructions) == (False, 2, "1. Reiben.\n2. Braten.")
    assert [(i.name, i.amount, i.staple, i.picnic_id, i.link_state) for i in dish.ingredients] == [
        ("Kartoffeln", "800 g", False, None, "new"), ("Apfelmus", "1 Glas", False, None, "new")]
    entry = await _get(entry_id)
    assert (entry.dish_id, entry.title) == (dish.id, "Kartoffelpuffer mit Apfelmus")
    assert _just_now(entry.groomed_at)
    [row] = await _log()
    assert (row.status, row.unsure, row.target) == ("applied", False, f"entry:{entry_id}")
    assert row.summary == "„Kartoffelpuffer mit Apfelmus“ am 27.12.: Gericht mit 2 Zutaten angelegt"
    assert row.before == {"dish_id": None, "title": "Kartoffelpuffer mit Apfelmus"}
    assert (row.after["dish_id"], row.after["created"]) == (dish.id, True)
    # What the groomer made, so undo can tell whether a person has changed it since.
    assert row.after["dish"]["name"] == "Kartoffelpuffer mit Apfelmus"
    assert [i["name"] for i in row.after["dish"]["ingredients"]] == ["Kartoffeln", "Apfelmus"]
    # The ingredient task, next in the same run, finds them open.
    async with TestingSessionLocal() as db:
        assert await ingredients.pending_count(db) == 2


async def test_leftovers_get_no_dish_and_are_not_asked_again():
    reste = await _entry("Reste", note="vom Sonntagsbraten")
    oma = await _entry("Essen bei Oma", SUNDAY)
    ai = FakeAI([answer(nothing(reste), nothing(oma, grund="Eingeladen."))])

    result = await _run(ai)

    assert result == TaskResult(done=2, changed=0, suggested=0, more=False, error=None)
    assert [(e.dish_id, _just_now(e.groomed_at)) for e in await _entries()] == [(None, True), (None, True)]
    assert await _log() == []
    assert await _dishes() == {}
    assert await _pending() == 0

    again = await _run(ai)

    assert again == TaskResult()
    assert len(ai.requests) == 1


async def test_unsure_is_only_suggested_and_accept_applies_it(client: AsyncClient):
    bolognese = await _dish("Spaghetti Bolognese", "Spaghetti")
    nudeln = await _entry("Nudeln mit Soße")
    curry = await _entry("Gemüsecurry", SUNDAY)
    ai = FakeAI([answer(
        link(nudeln, bolognese, sicher=False, grund="Welche Soße, ist offen."),
        new(curry, "Gemüsecurry", ("Kokosmilch", "400 ml", False), ("Paprika", "2", False), ("Salz", "", True),
            sicher=False, grund="Das Gemüse ist geraten."),
    )])

    result = await _run(ai)

    assert result == TaskResult(done=2, changed=0, suggested=2, more=False, error=None)
    assert [(e.id, e.dish_id, _just_now(e.groomed_at)) for e in await _entries()] == [
        (nudeln, None, True), (curry, None, True)]
    assert list(await _dishes()) == ["Spaghetti Bolognese"]          # nothing made yet
    link_row, new_row = await _log()
    assert (link_row.status, link_row.unsure, link_row.reason) == ("suggested", True, "Welche Soße, ist offen.")
    assert (link_row.before, link_row.after) == (
        {"dish_id": None, "title": "Nudeln mit Soße"}, {"dish_id": bolognese, "created": False})
    assert link_row.summary == "„Nudeln mit Soße“ am 22.12. → Gericht „Spaghetti Bolognese“"
    assert (new_row.status, new_row.unsure) == ("suggested", True)
    assert new_row.after == {"dish": DishIn(
        name="Gemüsecurry", instructions="1. Kochen.", servings=2,
        ingredients=[IngredientIn(name="Kokosmilch", amount="400 ml"), IngredientIn(name="Paprika", amount="2"),
                     IngredientIn(name="Salz", staple=True)],
    ).model_dump(), "created": True}
    assert new_row.summary == "„Gemüsecurry“ am 27.12.: Gericht mit 3 Zutaten anlegen"
    r = await client.get("/api/groomer/log", params={"open": "true"})
    assert {row["id"] for row in r.json()} == {link_row.id, new_row.id}

    r = await _act(client, link_row, "accept")
    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["unsure"]) == ("applied", False)
    assert (await _get(nudeln)).dish_id == bolognese

    r = await _act(client, new_row, "accept")
    assert r.status_code == 200, r.text
    dish = (await _dishes())["Gemüsecurry"]
    assert (dish.draft, dish.servings) == (False, 2)
    assert [(i.name, i.amount, i.staple, i.link_state) for i in dish.ingredients] == [
        ("Kokosmilch", "400 ml", False, "new"), ("Paprika", "2", False, "new"), ("Salz", "", True, "none")]
    entry = await _get(curry)
    assert (entry.dish_id, entry.title) == (dish.id, "Gemüsecurry")
    assert (await _log())[1].after["dish_id"] == dish.id

    # Accepted, it can be undone like a sure one: the dish goes again.
    r = await _act(client, new_row, "undo")
    assert r.status_code == 200, r.text
    assert "Gemüsecurry" not in await _dishes()
    assert (await _get(curry)).dish_id is None


async def test_accept_refuses_when_the_entry_is_gone_or_has_a_dish(client: AsyncClient):
    bolognese = await _dish("Spaghetti Bolognese", "Spaghetti")
    curry = await _dish("Linsencurry", "Linsen")
    gone = await _entry("Spaghetti Bolo")
    taken = await _entry("Gemüsecurry", SUNDAY)
    orphaned = await _entry("Curry")
    retitled = await _entry("Kartoffelpuffer", SUNDAY, slot="mittag")
    await _run(FakeAI([answer(link(gone, bolognese, sicher=False),
                              new(taken, "Gemüsecurry", ("Kokosmilch", "400 ml", False), sicher=False),
                              link(orphaned, curry, sicher=False),
                              new(retitled, "Kartoffelpuffer", ("Kartoffeln", "1 kg", False), sicher=False))]))
    rows = [await _log_for(e) for e in (gone, taken, orphaned, retitled)]
    assert rows[3].before == {"dish_id": None, "title": "Kartoffelpuffer"}

    # Changed behind the planner's back (the API would dismiss the suggestions of gone and retitled).
    async with TestingSessionLocal() as db:
        await db.delete(await db.get(MealPlanEntry, gone))
        (await db.get(MealPlanEntry, retitled)).title = "Pfannkuchen"
        await db.commit()
    await _hand_link(taken, bolognese)
    assert (await client.delete(f"/api/planner/dishes/{curry}")).status_code == 200

    for row, message in zip(rows, ("Den Eintrag gibt es nicht mehr.",
                                   "Der Eintrag hat inzwischen ein Gericht.",
                                   "Das Gericht gibt es nicht mehr.",
                                   "Der Eintrag wurde inzwischen geändert.")):
        r = await _act(client, row, "accept")
        assert r.status_code == 409
        assert r.json()["detail"]["error"] == message
    assert list(await _dishes()) == ["Spaghetti Bolognese"]          # no dish made for nothing
    assert (await _get(taken)).dish_id == bolognese
    assert (await _get(orphaned)).dish_id is None
    assert (await _get(retitled)).dish_id is None
    assert [row.status for row in await _log()] == ["suggested"] * 4


async def test_retitling_or_deleting_an_entry_dismisses_its_open_suggestions(client: AsyncClient):
    bolognese = await _dish("Spaghetti Bolognese", "Spaghetti")
    retitled = await _entry("Nudeln mit Soße")
    deleted = await _entry("Gemüsecurry", SUNDAY)
    other = await _entry("Pasta")
    await _run(FakeAI([answer(link(retitled, bolognese, sicher=False),
                              new(deleted, "Gemüsecurry", ("Kokosmilch", "400 ml", False), sicher=False),
                              link(other, bolognese, sicher=False))]))

    r = await client.put(f"/api/planner/plan/entries/{retitled}", json={"title": "Spaghetti Carbonara"})
    assert r.status_code == 200, r.text
    assert (await client.delete(f"/api/planner/plan/entries/{deleted}")).status_code == 200

    assert [(await _log_for(e)).status for e in (retitled, deleted, other)] == [
        "dismissed", "dismissed", "suggested"]
    r = await client.get("/api/groomer/log", params={"open": "true"})
    assert [row["target"] for row in r.json()] == [f"entry:{other}"]
    assert (await _get(retitled)).dish_id is None


async def test_unknown_ids_are_ignored():
    bolognese = await _dish("Spaghetti Bolognese", "Spaghetti")
    hidden = await _dish("Entwurf des Assistenten", "Reis", draft=True)
    past = await _entry("Spaghetti", date(2026, 12, 1))             # not in the batch
    asked = await _entry("Spaghetti Bolo")
    drafted = await _entry("Reispfanne")
    missing = await _entry("Pizza")
    ai = FakeAI([answer(link(past, bolognese), link(asked, 4242), link(drafted, hidden), link(9999, bolognese))])

    result = await _run(ai)

    assert [e["id"] for e in _sent(ai)["eintraege"]] == [asked, drafted, missing]
    assert result == TaskResult()
    assert [(e.dish_id, e.groomed_at) for e in await _entries()] == [(None, None)] * 4
    assert await _log() == []
    assert await _pending() == 3          # asked again next time


async def test_past_and_proposed_entries_are_skipped():
    bolognese = await _dish("Spaghetti Bolognese", "Spaghetti")
    await _entry("Vorgestern", date(2026, 12, 19))
    yesterday = await _entry("Gestern", YESTERDAY)
    await _entry("Vorschlag des Assistenten", proposed=True)
    await _entry("Mit Gericht", dish_id=bolognese)
    await _entry("Schon gepflegt", groomed_at=datetime(2026, 12, 20, 8, 0))
    assert await _pending() == 1
    ai = FakeAI([answer(nothing(yesterday))])

    result = await _run(ai)

    assert [e["id"] for e in _sent(ai)["eintraege"]] == [yesterday]
    assert result.done == 1


async def test_open_is_one_rule_for_a_loaded_entry_and_for_a_query():
    """What the apps show as "pending" is what the groomer looks at."""
    dish_id = await _dish("Curry")
    days = (YESTERDAY - timedelta(days=1), YESTERDAY, TODAY, SUNDAY)
    for day, dish, proposed, groomed_at in product(days, (None, dish_id), (False, True), (None, datetime(2026, 12, 20))):
        await _entry("Essen", day, dish_id=dish, proposed=proposed, groomed_at=groomed_at)

    async with TestingSessionLocal() as db:
        queried = (await db.execute(select(MealPlanEntry).where(entries.is_open(MealPlanEntry, TODAY)))).scalars().all()
    loaded = [e for e in await _entries() if entries.is_open(e, TODAY) is True]

    assert [e.id for e in loaded] == [e.id for e in queried]
    assert [(e.day, e.dish_id, e.proposed, e.groomed_at) for e in loaded] == [
        (day, None, False, None) for day in days[1:]]
    assert await _pending() == 3


async def test_undo_unlinks_and_deletes_a_dish_only_the_groomer_made(client: AsyncClient):
    bolognese = await _dish("Spaghetti Bolognese", "Spaghetti")
    bolo = await _entry("Spaghetti Bolo")
    puffer = await _entry("Kartoffelpuffer", SUNDAY)
    suppe = await _entry("Linsensuppe", SUNDAY, slot="mittag")
    curry = await _entry("Linsencurry")
    await _run(FakeAI([answer(link(bolo, bolognese),
                              new(puffer, "Kartoffelpuffer", ("Kartoffeln", "1 kg", False)),
                              new(suppe, "Linsensuppe", ("Linsen", "250 g", False)),
                              new(curry, "Linsencurry", ("Linsen", "200 g", False)))]))

    # A saved dish stays; only the entry lets go of it.
    r = await _act(client, await _log_for(bolo), "undo")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "undone"
    assert (await _get(bolo)).dish_id is None
    assert "Spaghetti Bolognese" in await _dishes()

    # A dish the groomer made for this entry alone goes with it; the title stays.
    r = await _act(client, await _log_for(puffer), "undo")
    assert r.status_code == 200, r.text
    entry = await _get(puffer)
    assert (entry.dish_id, entry.title) == (None, "Kartoffelpuffer")
    assert "Kartoffelpuffer" not in await _dishes()

    # Copied to another day meanwhile, the dish is in use: it stays.
    suppe_dish = (await _get(suppe)).dish_id
    r = await client.post(f"/api/planner/plan/entries/{suppe}/copy", json={"day": "2026-12-28", "slot": "mittag"})
    assert r.status_code == 201
    copy = r.json()["id"]
    r = await _act(client, await _log_for(suppe), "undo")
    assert r.status_code == 200, r.text
    assert (await _get(suppe)).dish_id is None
    assert (await _get(copy)).dish_id == suppe_dish
    assert "Linsensuppe" in await _dishes()

    # Another dish on the entry by now: undo refuses and changes nothing.
    await _hand_link(curry, bolognese)
    r = await _act(client, await _log_for(curry), "undo")
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "Der Eintrag hat inzwischen ein anderes Gericht."
    assert (await _get(curry)).dish_id == bolognese
    assert "Linsencurry" in await _dishes()
    assert (await _log_for(curry)).status == "applied"
    # Undone entries keep their mark: a person has decided, the groomer stays away.
    assert await _pending() == 0


async def test_undo_keeps_a_dish_a_person_has_edited_since(client: AsyncClient):
    puffer = await _entry("Kartoffelpuffer", SUNDAY)
    suppe = await _entry("Linsensuppe")
    await _run(FakeAI([answer(new(puffer, "Kartoffelpuffer", ("Kartoffeln", "1 kg", False)),
                              new(suppe, "Linsensuppe", ("Linsen", "250 g", False)))]))
    puffer_row, suppe_row = await _log_for(puffer), await _log_for(suppe)
    dishes = await _dishes()

    # One person adds an ingredient, another renames the soup.
    r = await client.put(f"/api/planner/dishes/{dishes['Kartoffelpuffer'].id}", json={
        "name": "Kartoffelpuffer",
        "ingredients": [{"name": "Kartoffeln", "amount": "1 kg"}, {"name": "Zwiebel", "amount": "1"}]})
    assert r.status_code == 200, r.text
    r = await client.put(f"/api/planner/dishes/{dishes['Linsensuppe'].id}", json={
        "name": "Linseneintopf", "ingredients": [{"name": "Linsen", "amount": "250 g"}]})
    assert r.status_code == 200, r.text

    for row in (puffer_row, suppe_row):
        r = await _act(client, row, "undo")
        assert r.status_code == 200, r.text

    assert (await _get(puffer)).dish_id is None
    assert (await _get(suppe)).dish_id is None
    dishes = await _dishes()
    assert [i.name for i in dishes["Kartoffelpuffer"].ingredients] == ["Kartoffeln", "Zwiebel"]
    assert "Linseneintopf" in dishes


PUFFER = {"name": "Kartoffelpuffer", "description": "", "instructions": "1. Reiben.", "servings": 2,
          "ingredients": [{"name": "Kartoffeln", "amount": "1 kg"}, {"name": "Salz", "staple": True}]}


def _puffer(**ingredient) -> list[dict]:
    """PUFFER's ingredients, the potatoes changed."""
    return [{**PUFFER["ingredients"][0], **ingredient}, PUFFER["ingredients"][1]]


@pytest.mark.parametrize("change", [
    {"instructions": "1. Reiben.\n2. Mit Apfelmus servieren."},
    {"description": "Omas Rezept"},
    {"servings": 4},
    {"ingredients": _puffer(amount="1,5 kg")},
    {"ingredients": [*_puffer(), {"name": "Apfelmus"}]},
    {"ingredients": _puffer(staple=True)},
    {"ingredients": _puffer(picnic_id="k1", picnic_name="Drillinge")},      # linked by hand: "manual"
])
async def test_undo_keeps_a_dish_with_any_work_of_a_person_in_it(client: AsyncClient, change: dict):
    entry_id = await _entry("Kartoffelpuffer", SUNDAY)
    await _run(FakeAI([answer(new(entry_id, "Kartoffelpuffer", ("Kartoffeln", "1 kg", False), ("Salz", "", True),
                                  zubereitung="1. Reiben."))]))
    dish_id = (await _get(entry_id)).dish_id
    assert (await client.put(f"/api/planner/dishes/{dish_id}", json={**PUFFER, **change})).status_code == 200

    r = await _act(client, await _log_for(entry_id), "undo")

    assert r.status_code == 200, r.text
    assert (await _get(entry_id)).dish_id is None
    assert "Kartoffelpuffer" in await _dishes()


async def test_undo_deletes_a_dish_saved_again_without_a_change(client: AsyncClient):
    """Also when the groomer has linked its ingredients since, and Claude's text ended in a blank line."""
    entry_id = await _entry("Kartoffelpuffer", SUNDAY)
    await _run(FakeAI([answer(new(entry_id, "Kartoffelpuffer", ("Kartoffeln", "1 kg", False), ("Salz", "", True),
                                  zubereitung="1. Reiben.\n"))]))
    dish_id = (await _get(entry_id)).dish_id
    body = {**PUFFER, "ingredients": _puffer(picnic_id="k1", picnic_name="Drillinge", packs=0.5, link_state="auto")}
    assert (await client.put(f"/api/planner/dishes/{dish_id}", json=body)).status_code == 200

    assert (await _act(client, await _log_for(entry_id), "undo")).status_code == 200

    assert await _dishes() == {}


async def test_undo_after_the_entry_or_its_dish_was_deleted_does_nothing(client: AsyncClient):
    bolognese = await _dish("Spaghetti Bolognese", "Spaghetti")
    bolo = await _entry("Spaghetti Bolo")
    puffer = await _entry("Kartoffelpuffer", SUNDAY)
    await _run(FakeAI([answer(link(bolo, bolognese), new(puffer, "Kartoffelpuffer", ("Kartoffeln", "1 kg", False)))]))
    bolo_row, puffer_row = await _log_for(bolo), await _log_for(puffer)

    assert (await client.delete(f"/api/planner/plan/entries/{bolo}")).status_code == 200
    puffer_dish = (await _dishes())["Kartoffelpuffer"].id
    assert (await client.delete(f"/api/planner/dishes/{puffer_dish}")).status_code == 200

    for row in (bolo_row, puffer_row):
        r = await _act(client, row, "undo")
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "undone"
    assert list(await _dishes()) == ["Spaghetti Bolognese"]
    assert (await _get(puffer)).dish_id is None


async def _planned_then_deleted(client: AsyncClient) -> int:
    """An entry planned with a saved dish through the API, whose dish a person then deletes."""
    r = await client.post("/api/planner/dishes", json={
        "name": "Spaghetti Bolognese", "ingredients": [{"name": "Spaghetti", "amount": "250 g"}]})
    assert r.status_code == 201, r.text
    dish_id = r.json()["id"]
    r = await client.post("/api/planner/plan/entries", json={"day": "2026-12-22", "slot": "abend",
                                                             "dish_id": dish_id})
    assert r.status_code == 201, r.text
    entry_id = r.json()["id"]
    assert (await client.delete(f"/api/planner/dishes/{dish_id}")).status_code == 200
    return entry_id


async def test_deleting_a_dish_does_not_make_the_groomer_bring_it_back(client: AsyncClient):
    entry_id = await _planned_then_deleted(client)
    ai = FakeAI([answer(new(entry_id, "Spaghetti Bolognese", ("Spaghetti", "250 g", False)))])

    result = await _run(ai)

    assert (ai.requests, result) == ([], TaskResult())
    assert await _dishes() == {}
    entry = await _get(entry_id)
    assert (entry.title, entry.dish_id, _just_now(entry.groomed_at)) == ("Spaghetti Bolognese", None, True)
    assert await _pending() == 0


async def test_retitling_an_entry_whose_dish_was_deleted_reopens_it(client: AsyncClient):
    entry_id = await _planned_then_deleted(client)
    assert await _pending() == 0

    r = await client.put(f"/api/planner/plan/entries/{entry_id}", json={"title": "Spaghetti Carbonara"})
    assert r.status_code == 200, r.text

    assert (await _get(entry_id)).groomed_at is None
    assert await _pending() == 1


async def test_retitling_a_dishless_entry_reopens_it(client: AsyncClient):
    bolognese = await _dish("Spaghetti Bolognese", "Spaghetti")
    reste = await _entry("Reste")
    bolo = await _entry("Spaghetti Bolo")
    await _run(FakeAI([answer(nothing(reste), link(bolo, bolognese))]))
    assert await _pending() == 0

    # Nothing the groomer decided on has changed.
    for body in ({"note": "vom Sonntag"}, {"title": " Reste "}, {"day": "2026-12-23"}):
        r = await client.put(f"/api/planner/plan/entries/{reste}", json=body)
        assert r.status_code == 200, r.text
    assert (await _get(reste)).groomed_at is not None

    r = await client.put(f"/api/planner/plan/entries/{reste}", json={"title": "Pizza Margherita"})
    assert r.status_code == 200, r.text
    assert r.json()["title"] == "Pizza Margherita"
    assert (await _get(reste)).groomed_at is None
    assert await _pending() == 1

    # The title the groomer found the dish for, sent again with a note: nothing to look for.
    r = await client.put(f"/api/planner/plan/entries/{bolo}", json={"title": "Spaghetti Bolo", "note": "scharf"})
    assert r.status_code == 200, r.text
    entry = await _get(bolo)
    assert (entry.dish_id, entry.groomed_at is not None) == (bolognese, True)


async def test_retitling_an_entry_takes_back_the_dish_the_groomer_gave_it(client: AsyncClient):
    """A page still showing the entry without a dish saves another title: the
    dish was for the old one."""
    bolognese = await _dish("Spaghetti Bolognese", "Spaghetti")
    saved = await _entry("Spaghetti Bolo")
    made = await _entry("Kartoffelpuffer", SUNDAY)
    await _run(FakeAI([answer(link(saved, bolognese), new(made, "Kartoffelpuffer", ("Kartoffeln", "1 kg", False)))]))
    assert await _pending() == 0

    for entry_id, title in ((saved, "Lasagne"), (made, "Rösti")):
        r = await client.put(f"/api/planner/plan/entries/{entry_id}", json={"title": title, "note": "für vier"})
        assert r.status_code == 200, r.text
        assert (r.json()["title"], r.json()["dish_id"], r.json()["note"]) == (title, None, "für vier")
        entry = await _get(entry_id)
        assert (entry.title, entry.dish_id, entry.groomed_at) == (title, None, None)
        assert (await _log_for(entry_id)).status == "undone"        # the log says so too
    assert await _pending() == 2                                    # new questions for the groomer
    # As with undo: the saved dish stays, the one made for this entry alone goes.
    assert list(await _dishes()) == ["Spaghetti Bolognese"]


async def test_retitling_an_entry_leaves_a_persons_dish_alone(client: AsyncClient):
    lasagne = await _dish("Lasagne", "Hack")
    bolognese = await _dish("Spaghetti Bolognese", "Spaghetti")
    planned = await _entry("Spaghetti Bolognese", dish_id=bolognese)
    swapped = await _entry("Spaghetti Bolo")
    await _run(FakeAI([answer(link(swapped, bolognese))]))
    await _hand_link(swapped, lasagne)                              # no longer the groomer's choice

    for entry_id, dish_id in ((planned, bolognese), (swapped, lasagne)):
        r = await client.put(f"/api/planner/plan/entries/{entry_id}", json={"title": "Sonntagsessen"})
        assert (r.json()["title"], r.json()["dish_id"]) == ("Sonntagsessen", dish_id)
    assert (await _log_for(swapped)).status == "applied"
    assert await _pending() == 0


async def test_a_copy_is_not_asked_about_again(client: AsyncClient):
    reste = await _entry("Reste")
    await _run(FakeAI([answer(nothing(reste))]))
    pizza = await _entry("Pizza")

    for entry_id in (reste, pizza):
        r = await client.post(f"/api/planner/plan/entries/{entry_id}/copy", json={"day": "2026-12-23", "slot": "abend"})
        assert r.status_code == 201, r.text

    assert [(e.title, e.groomed_at is None) for e in await _entries()] == [
        ("Reste", False), ("Pizza", True), ("Reste", False), ("Pizza", True)]


class MeanwhileAI(FakeAI):
    """Runs `meanwhile` (a person's requests, each committed) while Claude is being asked."""

    def __init__(self, answers: list[dict], meanwhile) -> None:
        super().__init__(answers)
        self.meanwhile = meanwhile

    async def _create(self, **kwargs):
        await self.meanwhile()
        return await super()._create(**kwargs)


async def test_entries_changed_while_claude_is_asked_are_left_alone():
    bolognese = await _dish("Spaghetti Bolognese", "Spaghetti")
    retitled = await _entry("Spaghetti Bolo")
    deleted = await _entry("Reste")
    linked = await _entry("Nudeln")
    kept = await _entry("Kartoffelpuffer", SUNDAY)

    async def meanwhile():
        # These writes only go through if the run holds no write of its own.
        async with TestingSessionLocal() as other:
            (await other.get(MealPlanEntry, retitled)).title = "Pizza"
            await other.delete(await other.get(MealPlanEntry, deleted))
            (await other.get(MealPlanEntry, linked)).dish_id = bolognese
            await other.commit()

    ai = MeanwhileAI([answer(link(retitled, bolognese), nothing(deleted),
                             new(linked, "Nudeln mit Tomatensoße", ("Spaghetti", "250 g", False)),
                             new(kept, "Kartoffelpuffer", ("Kartoffeln", "1 kg", False)))], meanwhile)

    result = await _run(ai)

    assert result == TaskResult(done=1, changed=1, suggested=0, more=False, error=None)
    assert await _get(deleted) is None
    entry = await _get(retitled)
    assert (entry.title, entry.dish_id, entry.groomed_at) == ("Pizza", None, None)   # a new question
    entry = await _get(linked)
    assert (entry.dish_id, entry.groomed_at) == (bolognese, None)
    assert sorted(await _dishes()) == ["Kartoffelpuffer", "Spaghetti Bolognese"]
    assert [row.target for row in await _log()] == [f"entry:{kept}"]
    assert await _pending() == 1


async def test_limit_takes_the_soonest_entries_and_reports_more():
    late = await _entry("Pizza", SUNDAY)
    soon = await _entry("Reste", TUESDAY)
    sooner = await _entry("Brotzeit", YESTERDAY)
    ai = FakeAI([answer(nothing(sooner), nothing(soon))])

    result = await _run(ai, limit=2)

    assert [e["id"] for e in _sent(ai)["eintraege"]] == [sooner, soon]
    assert (result.done, result.more) == (2, True)
    assert (await _get(late)).groomed_at is None
    assert await _pending() == 1


async def test_a_run_that_settles_nothing_asks_for_no_follow_up():
    first = await _entry("Spaghetti Bolo")
    await _entry("Reste")
    await _entry("Pizza", SUNDAY)
    ai = FakeAI([answer(link(first, 4242))])            # the second entry is not answered at all

    result = await _run(ai, limit=2)

    assert (result.done, result.more) == (0, False)
    assert await _pending() == 3


@pytest.mark.parametrize("ai", [
    FakeAI([]),                                           # no answer at all
    FakeAI([{"eintraege": [{"id": "keine Zahl"}]}]),      # an answer the app cannot read
], ids=["empty", "unreadable"])
async def test_an_ai_error_propagates_and_marks_nothing(ai: FakeAI):
    await _entry("Reste")

    with pytest.raises(AIError):
        await _run(ai)

    assert [e.groomed_at for e in await _entries()] == [None]
    assert await _log() == []
    assert await _pending() == 1


async def test_a_new_dish_is_kept_within_the_dish_forms_limits():
    buffet = await _entry("Buffet für die Feier")
    toast = await _entry("Toast Hawaii")
    leer = await _entry("Eintopf")
    ai = FakeAI([answer(
        new(buffet, "Buffet", *[(f"Zutat {i}", "1", False) for i in range(85)], portionen=120),
        new(toast, "Toast Hawaii", ("Toastbrot", "4 Scheiben", False), ("  ", "", False), portionen=0),
        new(leer, "Eintopf", ("  ", "", False), portionen=2),   # no ingredients: counts as no dish
    )])

    result = await _run(ai)

    dishes = await _dishes()
    assert (dishes["Buffet"].servings, len(dishes["Buffet"].ingredients)) == (50, 80)
    assert (dishes["Toast Hawaii"].servings, [i.name for i in dishes["Toast Hawaii"].ingredients]) == (
        1, ["Toastbrot"])
    assert "Eintopf" not in dishes
    entry = await _get(leer)
    assert (entry.dish_id, _just_now(entry.groomed_at)) == (None, True)      # not asked again
    assert [row.target for row in await _log()] == [f"entry:{buffet}", f"entry:{toast}"]
    assert (await _log_for(toast)).summary == "„Toast Hawaii“ am 22.12.: Gericht mit 1 Zutat angelegt"
    assert (result.done, result.changed) == (3, 2)


async def test_entries_are_asked_in_batches_each_committed_before_the_next():
    ids = [await _entry(f"Eintrag {i}", TUESDAY) for i in range(8)]
    saved: list[str] = []

    async def meanwhile():
        # A person saving a dish during each request: only goes through if the
        # run holds no write, and the next batch is offered what was saved.
        async with TestingSessionLocal() as other:
            dish = Dish()
            await apply_dish(other, dish, DishIn(name=f"Zwischendurch {len(saved) + 1}"))
            other.add(dish)
            await other.commit()
        saved.append(dish.name)

    ai = MeanwhileAI([
        answer(new(ids[0], "Kartoffelpuffer", ("Kartoffeln", "1 kg", False)), *map(nothing, ids[1:6])),
        answer(*map(nothing, ids[6:])),
    ], meanwhile)

    result = await _run(ai)

    assert [[e["id"] for e in _sent(ai, i)["eintraege"]] for i in (0, 1)] == [ids[:6], ids[6:]]
    assert _sent(ai, 0)["gerichte"] == []
    assert [d["name"] for d in _sent(ai, 1)["gerichte"]] == ["Kartoffelpuffer", "Zwischendurch 1"]
    assert result == TaskResult(done=8, changed=1, suggested=0, more=False, error=None)
    assert await _pending() == 0


async def test_an_error_in_a_later_batch_keeps_the_earlier_ones():
    ids = [await _entry(f"Eintrag {i}", TUESDAY) for i in range(8)]
    # No second answer: the second request fails with AIError.
    ai = FakeAI([answer(new(ids[0], "Kartoffelpuffer", ("Kartoffeln", "1 kg", False)), *map(nothing, ids[1:6]))])

    with pytest.raises(AIError):
        await _run(ai)

    assert len(ai.requests) == 2
    assert [e.groomed_at is not None for e in await _entries()] == [True] * 6 + [False] * 2
    assert (await _get(ids[0])).dish_id == (await _dishes())["Kartoffelpuffer"].id
    assert [row.target for row in await _log()] == [f"entry:{ids[0]}"]
    assert await _pending() == 2


async def test_the_same_new_dish_for_several_entries_is_made_once(client: AsyncClient):
    days = [date(2026, 12, 22), date(2026, 12, 23), date(2026, 12, 24)]
    ids = [await _entry("Müsli", day, slot="frueh") for day in days]
    muesli = ("Haferflocken", "100 g", False), ("Milch", "300 ml", False)

    result = await _run(FakeAI([answer(*(new(e, "Müsli", *muesli) for e in ids))]))

    assert result == TaskResult(done=3, changed=3, suggested=0, more=False, error=None)
    dishes = await _dishes()
    assert list(dishes) == ["Müsli"]
    assert [(await _get(e)).dish_id for e in ids] == [dishes["Müsli"].id] * 3
    assert [(await _log_for(e)).summary for e in ids] == [
        "„Müsli“ am 22.12.: Gericht mit 2 Zutaten angelegt",
        "„Müsli“ am 23.12. → Gericht „Müsli“",
        "„Müsli“ am 24.12. → Gericht „Müsli“",
    ]

    # Undone one by one, the dish goes with the last entry that used it.
    for e in ids[1:]:
        assert (await _act(client, await _log_for(e), "undo")).status_code == 200
    assert "Müsli" in await _dishes()
    assert (await _act(client, await _log_for(ids[0]), "undo")).status_code == 200
    assert await _dishes() == {}


def test_the_schema_matches_what_the_app_parses():
    """ENTRY_SCHEMA is what Claude is held to; the answer models are what the app reads."""
    item = entries.ENTRY_SCHEMA["properties"]["eintraege"]["items"]
    dish = item["properties"]["neues_gericht"]
    ingredient = dish["properties"]["zutaten"]["items"]
    for schema, model in ((entries.ENTRY_SCHEMA, entry_prompt.Antwort), (item, entry_prompt.Eintrag),
                          (dish, entry_prompt.NeuesGericht), (ingredient, entry_prompt.Zutat)):
        assert set(schema["required"]) == set(schema["properties"]) == set(model.model_fields)
        assert schema["additionalProperties"] is False


def test_the_prompt_carries_the_planners_ingredient_rules():
    """Word for word, so dishes from the groomer and from the planning assistant read alike."""
    def flat(text: str) -> str:
        return " ".join(text.split())

    rules = (
        'Zutaten eines neuen Gerichts: Mengen für die angegebenen Portionen. Der Name so, wie man die '
        'Zutat im Laden sucht ("Spaghetti", nicht "gekochte Spaghetti"). "grundzutat" ist wahr für das, '
        'was man ohnehin im Haus hat und nicht für ein Gericht einkauft: Salz, Pfeffer, Öl, Essig, '
        'Gewürze, Mehl, Zucker, Brühe.',
        "Zubereitung knapp, als nummerierte Markdown-Liste mit drei bis sechs Schritten.",
    )
    for rule in rules:
        assert rule in flat(ai_planner.SYSTEM_PROMPT)
        assert rule in flat(entries.ENTRY_PROMPT)
