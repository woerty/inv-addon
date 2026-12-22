"""Groomer task "Zutaten -> Picnic-Produkt": ingredients get a product and packs per amount.

Claude and Picnic are fakes (tests.groomer_fakes); dishes are saved through
apply_dish like the planner does, so the link states are the real ones.
"""

import asyncio
import json

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.models.groom import GroomLog
from app.models.meal_plan import Dish, DishIngredient
from app.models.picnic import PicnicProduct
from app.schemas.planner import DishIn, IngredientIn
from app.services.ai_json import AIError
from app.services.groomer import ingredient_prompt, ingredients
from app.services.groomer.base import TaskResult
from app.services.meal_plan import apply_dish
from app.services.picnic import catalog
from tests.conftest import TestingSessionLocal
from tests.groomer_fakes import FakeAI, FakePicnic


def hit(picnic_id: str, name: str, unit: str = "500 g", price: int = 199) -> dict:
    return {"id": picnic_id, "name": name, "unit_quantity": unit, "image_id": None,
            "display_price": price}


SPAGHETTI = hit("s1", "Barilla Spaghetti")


def link(key: str, produkt_id: str = "", packs: tuple = (), *, sicher: bool = True,
         grund: str = "Passt.", neue_suche: str = "") -> dict:
    return {"schluessel": key, "produkt_id": produkt_id,
            "packungen": [{"menge": menge, "packungen": value} for menge, value in packs],
            "sicher": sicher, "grund": grund, "neue_suche": neue_suche}


def answer(*links: dict) -> dict:
    return {"zuordnungen": list(links)}


async def _dish(name: str, *items: dict, draft: bool = False) -> Dish:
    async with TestingSessionLocal() as db:
        dish = Dish(draft=draft)
        await apply_dish(db, dish, DishIn(name=name, ingredients=[IngredientIn(**i) for i in items]))
        db.add(dish)
        await db.commit()
        return dish


async def _seed(*rows) -> None:
    async with TestingSessionLocal() as db:
        db.add_all(rows)
        await db.commit()


async def _run(picnic, ai, **kwargs) -> TaskResult:
    async with TestingSessionLocal() as db:
        return await ingredients.run(db, picnic, ai, run_id="r1", pause_s=0, **kwargs)


async def _rows() -> dict[str, list[DishIngredient]]:
    """Ingredient rows by name, in id order."""
    async with TestingSessionLocal() as db:
        rows = (await db.execute(select(DishIngredient).order_by(DishIngredient.id))).scalars()
        by_name: dict[str, list[DishIngredient]] = {}
        for row in rows:
            by_name.setdefault(row.name, []).append(row)
        return by_name


async def _log() -> list[GroomLog]:
    async with TestingSessionLocal() as db:
        return list((await db.execute(select(GroomLog).order_by(GroomLog.id))).scalars())


async def _pending() -> int:
    async with TestingSessionLocal() as db:
        return await ingredients.pending_count(db)


def _sent(ai: FakeAI, index: int = 0) -> list[dict]:
    return json.loads(ai.requests[index]["messages"][0]["content"])


def _state(row: DishIngredient) -> tuple:
    return (row.picnic_id, row.packs, row.link_state)


async def test_links_all_rows_of_a_name_with_packs_per_amount():
    await _dish("Bolognese", {"name": "Spaghetti", "amount": "250 g"}, {"name": "Salz", "staple": True})
    await _dish("Carbonara", {"name": "spaghetti", "amount": "500 g"}, draft=True)
    assert await _pending() == 1                       # one name, two rows
    picnic = FakePicnic({"Spaghetti": [SPAGHETTI]})
    ai = FakeAI([answer(link("spaghetti", "s1", [("250 g", 0.5), ("500 g", 1.0)],
                             grund="Gängige 500-g-Packung."))])

    result = await _run(picnic, ai)

    assert result == TaskResult(done=1, changed=1, suggested=0, more=False, error=None)
    assert picnic.searches == ["Spaghetti"]
    rows = await _rows()
    assert [(r.picnic_id, r.picnic_name, r.packs, r.link_state)
            for r in rows["Spaghetti"] + rows["spaghetti"]] == [
        ("s1", "Barilla Spaghetti", 0.5, "auto"), ("s1", "Barilla Spaghetti", 1.0, "auto")]
    assert _state(rows["Salz"][0]) == (None, 1.0, "none")
    [entry] = await _log()
    assert (entry.kind, entry.target, entry.status, entry.unsure, entry.run_id) == (
        "ingredient_link", "zutat:spaghetti", "applied", False, "r1")
    assert entry.after == {"key": "spaghetti", "picnic_id": "s1", "picnic_name": "Barilla Spaghetti",
                           "packs": {"250 g": 0.5, "500 g": 1.0}}
    assert entry.summary == "„Spaghetti“ → Barilla Spaghetti (500 g), 0,5 / 1 Packungen"
    assert entry.reason == "Gängige 500-g-Packung."
    assert await _pending() == 0

    [request] = ai.requests
    assert request["system"] == ingredients.INGREDIENT_PROMPT
    assert request["output_config"] == {
        "effort": "medium",
        "format": {"type": "json_schema", "schema": ingredients.INGREDIENT_SCHEMA},
    }
    assert _sent(ai) == [{"schluessel": "spaghetti", "zutat": "Spaghetti", "mengen": ["250 g", "500 g"],
                          "festgelegt": False,
                          "kandidaten": [{"id": "s1", "name": "Barilla Spaghetti", "packung": "500 g",
                                          "preis_cent": 199, "bekannt": False}]}]


async def test_unsure_answer_is_applied_and_flagged():
    await _dish("Ofenkäse", {"name": "Käse", "amount": "200 g"})
    picnic = FakePicnic({"Käse": [hit("k1", "Gouda jung", "400 g")]})
    ai = FakeAI([answer(link("käse", "k1", [("200 g", 0.5)], sicher=False, grund="Sorte geraten."))])

    result = await _run(picnic, ai)

    assert (result.done, result.changed, result.suggested) == (1, 1, 1)
    assert _state((await _rows())["Käse"][0]) == ("k1", 0.5, "unsure")
    [entry] = await _log()
    assert (entry.status, entry.unsure, entry.target) == ("applied", True, "zutat:käse")
    assert entry.summary == "„Käse“ → Gouda jung (400 g), 0,5 Packungen"


async def test_an_amount_without_an_answer_asks_to_be_checked(client: AsyncClient):
    await _dish("Bolognese", {"name": "Spaghetti", "amount": "250 g"}, {"name": "Spaghetti", "amount": "1 Handvoll"},
                {"name": "Spaghetti", "amount": "ein Rest"})
    ai = FakeAI([answer(link("spaghetti", "s1", [("250 g", 0.5)]))])

    result = await _run(FakePicnic({"Spaghetti": [SPAGHETTI]}), ai)

    assert (result.done, result.changed, result.suggested) == (1, 1, 1)
    assert [_state(r) for r in (await _rows())["Spaghetti"]] == [
        ("s1", 0.5, "auto"), ("s1", 1.0, "unsure"), ("s1", 1.0, "unsure")]
    [entry] = await _log()
    assert (entry.status, entry.unsure) == ("applied", True)        # listed under "Zu prüfen"
    assert entry.summary == ("„Spaghetti“ → Barilla Spaghetti (500 g), 0,5 / 1 Packungen; "
                             "„1 Handvoll“, „ein Rest“ nicht geschätzt, bitte prüfen")

    assert (await client.post(f"/api/groomer/log/{entry.id}/accept")).status_code == 200
    assert {r.link_state for r in (await _rows())["Spaghetti"]} == {"auto"}


@pytest.mark.parametrize("echoed", ["weisskohl", "Weißkohl", "weißkohl"])
async def test_the_key_counts_in_either_spelling(echoed: str):
    """Asked about "weisskohl", Claude may answer with the name as people write it."""
    await _dish("Krautsalat", {"name": "Weißkohl", "amount": "1 Kopf"})
    ai = FakeAI([answer(link(echoed, "w1", [("1 Kopf", 1.0)]))])
    await _run(FakePicnic({"Weißkohl": [hit("w1", "Weißkohl", "1 Stück")]}), ai)
    assert _sent(ai)[0]["schluessel"] == "weisskohl"
    assert _state((await _rows())["Weißkohl"][0]) == ("w1", 1.0, "auto")


async def test_names_that_differ_in_brackets_are_cases_of_their_own():
    """Canned and fresh tomatoes are two products; the brackets say which."""
    await _dish("Salat", {"name": "Tomaten", "amount": "500 g"})
    await _dish("Pizza", {"name": "Tomaten (Dose, gehackt)", "amount": "400 g"},
                {"name": "tomaten  (dose, gehackt)", "amount": "800 g"})
    assert await _pending() == 2                       # one per name, spelling and spaces aside
    picnic = FakePicnic({"Tomaten": [hit("t1", "Rispentomaten")],
                         "Tomaten (Dose, gehackt)": [hit("t2", "Gehackte Tomaten", "400 g")]})
    ai = FakeAI([answer(link("tomaten", "t1", [("500 g", 1.0)]),
                        link("tomaten (dose, gehackt)", "t2", [("400 g", 1.0), ("800 g", 2.0)]))])

    result = await _run(picnic, ai)

    assert picnic.searches == ["Tomaten", "Tomaten (Dose, gehackt)"]
    assert [(case["zutat"], case["mengen"]) for case in _sent(ai)] == [
        ("Tomaten", ["500 g"]), ("Tomaten (Dose, gehackt)", ["400 g", "800 g"])]
    rows = await _rows()
    assert _state(rows["Tomaten"][0]) == ("t1", 1.0, "auto")
    assert _state(rows["Tomaten (Dose, gehackt)"][0]) == ("t2", 1.0, "auto")
    assert _state(rows["tomaten  (dose, gehackt)"][0]) == ("t2", 2.0, "auto")
    assert (result.done, await _pending()) == (2, 0)


async def test_product_outside_the_candidates_is_ignored():
    await _dish("Bolognese", {"name": "Spaghetti", "amount": "250 g"})
    ai = FakeAI([answer(link("spaghetti", "s999", [("250 g", 0.5)]),
                        link("gibt-es-nicht", "s1", [("250 g", 0.5)]))])

    result = await _run(FakePicnic({"Spaghetti": [SPAGHETTI]}), ai)

    assert (result.done, result.changed) == (0, 0)
    assert _state((await _rows())["Spaghetti"][0]) == (None, 1.0, "new")
    assert await _log() == []


class ResavingAI(FakeAI):
    """Saves the dish again while Claude is thinking, as the dish form would:
    its ingredient rows are deleted and built anew, with new ids."""

    def __init__(self, answers: list[dict], db, dish_id: int) -> None:
        super().__init__(answers)
        self.db, self.dish_id = db, dish_id

    async def _create(self, **kwargs):
        dish = await self.db.get(Dish, self.dish_id)
        await apply_dish(self.db, dish, DishIn(name=dish.name, ingredients=[
            IngredientIn(name="Spaghetti", amount="250 g"),
            IngredientIn(name="Spaghetti", amount="300 g"),
        ]))
        await self.db.flush()
        return await super()._create(**kwargs)


async def test_rows_replaced_while_the_model_was_asked_are_still_linked():
    dish = await _dish("Bolognese", {"name": "Spaghetti", "amount": "250 g"})
    [old] = (await _rows())["Spaghetti"]
    async with TestingSessionLocal() as db:
        ai = ResavingAI([answer(link("spaghetti", "s1", [("250 g", 0.5)]))], db, dish.id)
        result = await ingredients.run(db, FakePicnic({"Spaghetti": [SPAGHETTI]}), ai,
                                       run_id="r1", pause_s=0)

    assert result.changed == 1
    rows = (await _rows())["Spaghetti"]
    assert old.id not in {r.id for r in rows}
    # The amount nobody answered for counts as one pack, which is a guess.
    assert [(r.amount, *_state(r)) for r in rows] == [
        ("250 g", "s1", 0.5, "auto"), ("300 g", "s1", 1.0, "unsure")]
    [entry] = await _log()
    assert entry.after["packs"] == {"250 g": 0.5, "300 g": 1.0}


async def test_second_search_with_the_models_term_then_gives_up():
    await _dish("Risotto", {"name": "Safranfäden", "amount": "1 Prise"})
    picnic = FakePicnic({"Safran": [hit("k9", "Kurkuma gemahlen", "40 g", 129)]})
    ai = FakeAI([
        answer(link("safranfäden", neue_suche="Safran", grund="Unter dem Namen nichts gefunden.")),
        answer(link("safranfäden", grund="Auch unter „Safran“ nur Kurkuma.")),
    ])

    result = await _run(picnic, ai)

    assert picnic.searches == ["Safranfäden", "Safran"]
    assert _sent(ai, 0)[0]["kandidaten"] == []
    assert [c["id"] for c in _sent(ai, 1)[0]["kandidaten"]] == ["k9"]
    assert _state((await _rows())["Safranfäden"][0]) == (None, 1.0, "none")
    [entry] = await _log()
    assert (entry.status, entry.unsure, entry.after) == (
        "applied", False, {"key": "safranfäden", "picnic_id": None})
    assert entry.summary == "„Safranfäden“: kein passendes Picnic-Produkt gefunden"
    assert entry.reason == "Auch unter „Safran“ nur Kurkuma."
    assert (result.done, result.changed, result.suggested) == (1, 1, 0)


async def test_same_product_other_amount_only_estimates_packs():
    await _seed(PicnicProduct(picnic_id="s1", name="Barilla Spaghetti", unit_quantity="500 g",
                              last_price_cents=199))
    await _dish("Bolognese", {"name": "Spaghetti", "amount": "500 g", "picnic_id": "s1",
                              "picnic_name": "Barilla Spaghetti", "packs": 1.0})
    await _dish("Aglio e Olio", {"name": "Spaghetti", "amount": "250 g"})   # takes s1, packs open
    picnic = FakePicnic()
    ai = FakeAI([answer(link("spaghetti", "s1", [("250 g", 0.5)]))])

    await _run(picnic, ai)

    assert picnic.searches == []
    assert _sent(ai) == [{"schluessel": "spaghetti", "zutat": "Spaghetti", "mengen": ["250 g"],
                          "festgelegt": True,
                          "kandidaten": [{"id": "s1", "name": "Barilla Spaghetti", "packung": "500 g",
                                          "preis_cent": 199, "bekannt": True}]}]
    by_hand, estimated = (await _rows())["Spaghetti"]
    assert _state(by_hand) == ("s1", 1.0, "manual")
    assert _state(estimated) == ("s1", 0.5, "auto")


async def test_an_inherited_product_is_never_taken_away():
    """Rows that inherited a product from a same-named link keep it, whatever the answer."""
    await _seed(PicnicProduct(picnic_id="s1", name="Barilla Spaghetti", unit_quantity="500 g"))
    await _dish("Bolognese",
                {"name": "Spaghetti", "amount": "500 g", "picnic_id": "s1",
                 "picnic_name": "Barilla Spaghetti"},
                {"name": "Reis", "amount": "1 kg", "picnic_id": "r1", "picnic_name": "Langkornreis"})
    await _dish("Pilaw", {"name": "Spaghetti", "amount": "250 g"}, {"name": "Reis", "amount": "125 g"})
    picnic = FakePicnic()
    ai = FakeAI([answer(link("spaghetti", grund="Unklar.", neue_suche="Nudeln"),
                        link("reis", "r9", [("125 g", 0.1)]))])

    result = await _run(picnic, ai)

    assert picnic.searches == [] and len(ai.requests) == 1          # no second search round
    rows = await _rows()
    assert _state(rows["Spaghetti"][0]) == ("s1", 1.0, "manual")
    assert _state(rows["Spaghetti"][1]) == ("s1", 1.0, "unsure")
    assert _state(rows["Reis"][1]) == ("r1", 1.0, "unsure")
    spaghetti, reis = await _log()
    assert (spaghetti.status, spaghetti.unsure, spaghetti.reason) == ("applied", True, "Unklar.")
    assert spaghetti.after == {"key": "spaghetti", "picnic_id": "s1", "picnic_name": "Barilla Spaghetti",
                               "packs": {"250 g": 1.0}}
    assert spaghetti.summary == (
        "„Spaghetti“ → Barilla Spaghetti (500 g): Packungen nicht geschätzt, bitte prüfen")
    assert reis.summary == "„Reis“ → Langkornreis: Packungen nicht geschätzt, bitte prüfen"
    assert (result.done, result.changed, result.suggested) == (2, 2, 2)


MIXED = ({"name": "Spaghetti", "amount": "1 kg", "picnic_id": "s1", "picnic_name": "Barilla Spaghetti",
          "link_state": "new"},
         {"name": "spaghetti", "amount": "250 g"})


async def test_a_pick_for_a_name_leaves_an_inherited_product_alone():
    await _dish("Carbonara", *MIXED)
    picnic = FakePicnic({"spaghetti": [hit("s2", "De Cecco Spaghetti")]})
    ai = FakeAI([answer(link("spaghetti", "s2", [("250 g", 0.5)])),
                 answer(link("spaghetti", "s1", [("1 kg", 2.0)]))])

    first = await _run(picnic, ai)

    # Only the row without a product took the pick; the inherited one still waits.
    assert _sent(ai, 0)[0]["mengen"] == ["250 g"]
    inherited, bare = (await _rows())["Spaghetti"] + (await _rows())["spaghetti"]
    assert _state(bare) == ("s2", 0.5, "auto")
    assert _state(inherited) == ("s1", 1.0, "new")
    assert (first.done, first.changed) == (1, 1)

    second = await _run(picnic, ai)

    assert _sent(ai, 1) == [{"schluessel": "spaghetti", "zutat": "Spaghetti", "mengen": ["1 kg"],
                             "festgelegt": True,
                             "kandidaten": [{"id": "s1", "name": "Barilla Spaghetti", "packung": None,
                                             "preis_cent": None, "bekannt": False}]}]
    assert _state((await _rows())["Spaghetti"][0]) == ("s1", 2.0, "auto")
    assert second.done == 1
    assert picnic.searches == ["spaghetti"]


async def test_nothing_fits_leaves_an_inherited_product_alone():
    await _dish("Carbonara", *MIXED)
    ai = FakeAI([answer(link("spaghetti", grund="Nichts Passendes."))])

    result = await _run(FakePicnic(), ai)

    inherited, bare = (await _rows())["Spaghetti"] + (await _rows())["spaghetti"]
    assert _state(bare) == (None, 1.0, "none")
    assert _state(inherited) == ("s1", 1.0, "new")
    [entry] = await _log()
    assert entry.after == {"key": "spaghetti", "picnic_id": None}
    assert result.done == 1


async def test_different_inherited_products_are_settled_one_product_per_run():
    await _dish("Zwei Sorten",
                {"name": "Reis", "amount": "1 kg", "picnic_id": "r1", "picnic_name": "Langkorn",
                 "link_state": "new"},
                {"name": "Reis", "amount": "250 g", "picnic_id": "r2", "picnic_name": "Basmati",
                 "link_state": "new"})
    ai = FakeAI([answer(link("reis", "r1", [("1 kg", 1.0)])), answer(link("reis", "r2", [("250 g", 0.5)]))])

    await _run(FakePicnic(), ai)
    assert [_state(r) for r in (await _rows())["Reis"]] == [("r1", 1.0, "auto"), ("r2", 1.0, "new")]
    await _run(FakePicnic(), ai)
    assert [_state(r) for r in (await _rows())["Reis"]] == [("r1", 1.0, "auto"), ("r2", 0.5, "auto")]
    assert [[c["id"] for c in _sent(ai, i)[0]["kandidaten"]] for i in (0, 1)] == [["r1"], ["r2"]]


async def test_picnic_failure_stops_searching_and_marks_nothing():
    await _dish("Bolognese", {"name": "Spaghetti", "amount": "250 g"},
                {"name": "Tomaten", "amount": "400 g"}, {"name": "Basilikum"})
    picnic = FakePicnic({"Spaghetti": [SPAGHETTI]}, fail_after=2)
    ai = FakeAI([answer(link("spaghetti", "s1", [("250 g", 0.5)]))])

    result = await _run(picnic, ai)

    assert len(picnic.searches) == 2
    assert result.error and (result.done, result.changed) == (1, 1)
    assert [case["schluessel"] for case in _sent(ai)] == ["spaghetti"]
    rows = await _rows()
    assert _state(rows["Spaghetti"][0]) == ("s1", 0.5, "auto")
    assert _state(rows["Tomaten"][0]) == (None, 1.0, "new")
    assert _state(rows["Basilikum"][0]) == (None, 1.0, "new")
    assert [entry.target for entry in await _log()] == ["zutat:spaghetti"]


async def test_a_search_that_fails_in_the_database_leaves_the_session_usable(monkeypatch):
    """Another request cached the same hit between our look and our insert."""
    await _seed(PicnicProduct(picnic_id="t1", name="Rispentomaten"))
    await _dish("Bolognese", {"name": "Spaghetti", "amount": "250 g"}, {"name": "Tomaten"})
    look = catalog.get_product

    async def not_there_yet(session, picnic_id):
        return None if picnic_id == "t1" else await look(session, picnic_id)

    monkeypatch.setattr(catalog, "get_product", not_there_yet)
    picnic = FakePicnic({"Spaghetti": [SPAGHETTI], "Tomaten": [hit("t1", "Rispentomaten")]})
    ai = FakeAI([answer(link("spaghetti", "s1", [("250 g", 0.5)]))])

    result = await _run(picnic, ai)

    assert (result.done, result.error) == (1, ingredients.PICNIC_FAILED)
    rows = await _rows()
    assert _state(rows["Spaghetti"][0]) == ("s1", 0.5, "auto")      # what was asked and paid for is kept
    assert _state(rows["Tomaten"][0]) == (None, 1.0, "new")


async def test_picnic_failure_in_the_second_search_keeps_the_case_open():
    await _dish("Risotto", {"name": "Safranfäden", "amount": "1 Prise"}, {"name": "Spaghetti"})
    picnic = FakePicnic({"Spaghetti": [SPAGHETTI]}, fail_after=3)
    ai = FakeAI([answer(link("safranfäden", neue_suche="Safran"), link("spaghetti", "s1", [("", 1.0)]))])

    result = await _run(picnic, ai)

    assert picnic.searches == ["Safranfäden", "Spaghetti", "Safran"]
    assert len(ai.requests) == 1
    assert result.error and result.changed == 1
    rows = await _rows()
    assert _state(rows["Safranfäden"][0]) == (None, 1.0, "new")
    assert _state(rows["Spaghetti"][0]) == ("s1", 1.0, "auto")


async def _save_another_dish() -> None:
    """A person saving a dish meanwhile; blocks, then fails, while the run holds a write."""
    async with TestingSessionLocal() as other:
        dish = Dish()
        await apply_dish(other, dish, DishIn(name="Zwischendurch",
                                             ingredients=[IngredientIn(name="Zwiebel")]))
        other.add(dish)
        await other.commit()


class SavingPicnic(FakePicnic):
    async def search(self, query):
        await _save_another_dish()
        return await super().search(query)


class SavingAI(FakeAI):
    async def _create(self, **kwargs):
        await _save_another_dish()
        return await super()._create(**kwargs)


async def test_nothing_is_held_uncommitted_while_waiting_on_picnic_or_claude():
    await _dish("Risotto", {"name": "Spaghetti"}, {"name": "Safranfäden"})
    picnic = SavingPicnic({"Spaghetti": [SPAGHETTI], "Safran": [hit("k9", "Kurkuma gemahlen", "40 g")]})
    ai = SavingAI([answer(link("spaghetti", "s1", [("", 1.0)]), link("safranfäden", neue_suche="Safran")),
                   answer(link("safranfäden"))])

    result = await _run(picnic, ai)

    assert picnic.searches == ["Spaghetti", "Safranfäden", "Safran"] and len(ai.requests) == 2
    assert (result.done, result.error) == (2, None)
    assert len((await _rows())["Zwiebel"]) == 5          # every save went through at once


async def test_round_one_survives_an_error_in_the_extra_round():
    await _dish("Risotto", {"name": "Spaghetti"}, {"name": "Safranfäden"})
    picnic = FakePicnic({"Spaghetti": [SPAGHETTI]})
    # No second answer: the extra round's request fails with AIError.
    ai = FakeAI([answer(link("spaghetti", "s1", [("", 1.0)]), link("safranfäden", neue_suche="Safran"))])

    async with TestingSessionLocal() as db:
        with pytest.raises(AIError):
            await ingredients.run(db, picnic, ai, run_id="r1", pause_s=0)
        await db.rollback()

    rows = await _rows()
    assert _state(rows["Spaghetti"][0]) == ("s1", 1.0, "auto")
    assert _state(rows["Safranfäden"][0]) == (None, 1.0, "new")
    assert [entry.target for entry in await _log()] == ["zutat:spaghetti"]


async def test_without_picnic_only_local_suggestions():
    await _seed(PicnicProduct(picnic_id="z1", name="Bio Zitronen", unit_quantity="500 g",
                              last_price_cents=249),
                PicnicProduct(picnic_id="m1", name="Kokosmilch", unit_quantity="400 ml"),
                PicnicProduct(picnic_id="b1", name="Erdnussbutter", unit_quantity="350 g"))
    await _dish("Tarte", {"name": "Zitrone", "amount": "1"}, {"name": "Milch", "amount": "200 ml"},
                {"name": "Butter", "amount": "125 g"}, {"name": "Safranfäden", "amount": "1 Prise"})
    ai = FakeAI([answer(link("zitrone", "z1", [("1", 0.25)]),
                        link("milch", grund="Kokosmilch ist keine Milch."),
                        link("butter", grund="Erdnussbutter ist keine Butter.", neue_suche="Butter"))])

    result = await _run(None, ai)

    # Safranfäden has nothing to choose from without Picnic: not asked, kept for later.
    assert [(case["schluessel"], [c["id"] for c in case["kandidaten"]]) for case in _sent(ai)] == [
        ("zitrone", ["z1"]), ("milch", ["m1"]), ("butter", ["b1"])]
    rows = await _rows()
    assert _state(rows["Zitrone"][0]) == ("z1", 0.25, "auto")
    # Only the local cache was looked at, so "nothing fits" is no verdict yet,
    # and the better search term has to wait for Picnic.
    assert _state(rows["Milch"][0]) == (None, 1.0, "new")
    assert _state(rows["Butter"][0]) == (None, 1.0, "new")
    assert _state(rows["Safranfäden"][0]) == (None, 1.0, "new")
    assert [entry.target for entry in await _log()] == ["zutat:zitrone"]
    assert (result.done, result.changed, result.error) == (1, 1, None)


class KeyGoneAI(FakeAI):
    """Answers the first request; then the API key is gone (the SDK refuses before sending)."""

    async def _create(self, **kwargs):
        if self.requests:
            self.error = TypeError("Could not resolve authentication method.")
        return await super()._create(**kwargs)


async def test_a_missing_api_key_propagates_and_settles_nothing_more(monkeypatch):
    monkeypatch.setattr(ingredients, "BATCH", 1)
    await _dish("Bolognese", {"name": "Spaghetti"}, {"name": "Tomaten"})
    picnic = FakePicnic({"Spaghetti": [SPAGHETTI], "Tomaten": [hit("t1", "Rispentomaten")]})
    ai = KeyGoneAI([answer(link("spaghetti", "s1", [("", 1.0)]))])

    with pytest.raises(AIError) as caught:
        await _run(picnic, ai)

    assert caught.value.kind == "no_key"
    rows = await _rows()
    assert _state(rows["Spaghetti"][0]) == ("s1", 1.0, "auto")     # its batch was committed
    assert _state(rows["Tomaten"][0]) == (None, 1.0, "new")
    assert [entry.target for entry in await _log()] == ["zutat:spaghetti"]


async def test_without_an_api_key_picnic_is_not_searched():
    await _dish("Bolognese", {"name": "Spaghetti"})
    picnic, ai = FakePicnic({"Spaghetti": [SPAGHETTI]}), FakeAI([], api_key=None)

    with pytest.raises(AIError) as caught:
        await _run(picnic, ai)

    assert caught.value.kind == "no_key"
    assert (picnic.searches, ai.requests) == ([], [])


async def _linked(*answers: dict, results: dict | None = None) -> list[GroomLog]:
    await _run(FakePicnic(results or {}), FakeAI(list(answers)))
    return await _log()


async def test_undo_clears_the_link_and_refuses_after_a_manual_change(client: AsyncClient):
    await _dish("Bolognese", {"name": "Spaghetti", "amount": "250 g"}, {"name": "Tomaten", "amount": "400 g"})
    spaghetti, tomaten = await _linked(
        answer(link("spaghetti", "s1", [("250 g", 0.5)]), link("tomaten", "t1", [("400 g", 0.8)])),
        results={"Spaghetti": [SPAGHETTI], "Tomaten": [hit("t1", "Rispentomaten")]},
    )

    r = await client.post(f"/api/groomer/log/{spaghetti.id}/undo")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "undone"
    assert _state((await _rows())["Spaghetti"][0]) == (None, 1.0, "none")

    # A person links the tomatoes to another product: undo must not take that back.
    row = (await _rows())["Tomaten"][0]
    r = await client.put(f"/api/planner/ingredients/{row.id}/link",
                         json={"picnic_id": "t2", "picnic_name": "Cherrytomaten", "packs": 1})
    assert r.status_code == 200
    r = await client.post(f"/api/groomer/log/{tomaten.id}/undo")
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "Die Zutat wurde inzwischen von Hand geändert."
    assert _state((await _rows())["Tomaten"][0]) == ("t2", 1.0, "manual")
    assert (await _log())[1].status == "applied"


async def test_an_undone_product_is_not_offered_again_for_that_name(client: AsyncClient):
    """Butter became Erdnussbutter and was undone; the next dish with butter must not get it again."""
    peanut, butter = hit("e1", "Erdnussbutter", "350 g"), hit("b1", "Deutsche Markenbutter", "250 g")
    await _dish("Kuchen", {"name": "Butter", "amount": "125 g"})
    [entry] = await _linked(answer(link("butter", "e1", [("125 g", 0.4)])), results={"Butter": [peanut]})
    assert (await client.post(f"/api/groomer/log/{entry.id}/undo")).status_code == 200

    await _dish("Kekse", {"name": "butter", "amount": "200 g"}, {"name": "Erdnussbutter", "amount": "1 Glas"})
    picnic = FakePicnic({"butter": [peanut], "Erdnussbutter": [peanut], "Markenbutter": [peanut, butter]})
    ai = FakeAI([answer(link("butter", "e1", [("200 g", 0.6)], neue_suche="Markenbutter"),
                        link("erdnussbutter", "e1", [("1 Glas", 1.0)])),
                 answer(link("butter", "b1", [("200 g", 0.8)]))])
    # Claude names it although it was not offered: ignored, the case stays open.
    await _run(picnic, ai)
    offered = {case["schluessel"]: [c["id"] for c in case["kandidaten"]] for case in _sent(ai)}
    assert offered == {"butter": [], "erdnussbutter": ["e1"]}       # for another name it is still right
    assert _state((await _rows())["butter"][0]) == (None, 1.0, "new")

    # Nor does it come back through a second search.
    ai = FakeAI([answer(link("butter", neue_suche="Markenbutter")), answer(link("butter", "b1", [("200 g", 0.8)]))])
    await _run(picnic, ai)
    assert [[c["id"] for c in _sent(ai, i)[0]["kandidaten"]] for i in (0, 1)] == [[], ["b1"]]
    rows = await _rows()
    assert _state(rows["butter"][0]) == ("b1", 0.8, "auto")
    assert _state(rows["Butter"][0]) == (None, 1.0, "none")         # the undone row is left alone


async def test_an_undone_product_does_not_come_back_through_a_similar_name(client: AsyncClient):
    """Both names had the product, one was undone: the next dish must not copy it from the other."""
    await _dish("Salat", {"name": "Tomaten", "amount": "500 g"}, {"name": "Tomaten (Dose)", "amount": "500 g"})
    fresh, _canned = await _linked(
        answer(link("tomaten", "c1", [("500 g", 1.0)]), link("tomaten (dose)", "c1", [("500 g", 1.0)])),
        results={"Tomaten": [hit("c1", "Dosentomaten")], "Tomaten (Dose)": [hit("c1", "Dosentomaten")]})
    assert (await client.post(f"/api/groomer/log/{fresh.id}/undo")).status_code == 200

    await _dish("Suppe", {"name": "Tomaten", "amount": "500 g"}, {"name": "Tomaten (Dose)", "amount": "500 g"})

    rows = await _rows()
    assert [_state(r) for r in rows["Tomaten"]] == [(None, 1.0, "none"), (None, 1.0, "new")]
    assert [_state(r) for r in rows["Tomaten (Dose)"]] == [("c1", 1.0, "auto")] * 2


async def test_an_undone_product_does_not_come_back_through_a_staple(client: AsyncClient):
    """„Grundzutat“ is ticked where the butter is always in the house; the product stays on that row."""
    peanut = {"picnic_id": "e1", "picnic_name": "Erdnussbutter"}
    await _dish("Kuchen", {"name": "Butter", "amount": "125 g"})
    [entry] = await _linked(answer(link("butter", "e1", [("125 g", 0.4)])),
                            results={"Butter": [hit("e1", "Erdnussbutter", "350 g")]})
    await _dish("Brot", {"name": "Butter", "amount": "125 g", "staple": True, **peanut})
    assert (await client.post(f"/api/groomer/log/{entry.id}/undo")).status_code == 200

    await _dish("Kekse", {"name": "Butter", "amount": "125 g"}, {"name": "Butter", "amount": "200 g"})

    assert [_state(r) for r in (await _rows())["Butter"]] == [
        (None, 1.0, "none"), ("e1", 1.0, "none"), (None, 1.0, "new"), (None, 1.0, "new")]
    r = await client.get("/api/planner/link-suggestions", params={"name": "Butter"})
    assert [s for s in r.json() if s["used_before"]] == []


async def test_a_similar_name_in_a_later_dish_is_a_case_for_the_groomer():
    await _dish("Salat", {"name": "Tomaten", "amount": "500 g"})
    await _linked(answer(link("tomaten", "t1", [("500 g", 1.0)])), results={"Tomaten": [hit("t1", "Rispentomaten")]})

    await _dish("Pizza", {"name": "Tomaten (Dose, gehackt)", "amount": "500 g"})

    assert _state((await _rows())["Tomaten (Dose, gehackt)"][0]) == (None, 1.0, "new")
    assert await _pending() == 1


async def test_undoing_a_pack_estimate_does_not_rule_the_product_out(client: AsyncClient):
    """There the product was the household's own; only the packs were taken back."""
    await _dish("Bolognese", {"name": "Spaghetti", "amount": "500 g", "picnic_id": "s1",
                              "picnic_name": "Barilla Spaghetti"})
    await _dish("Aglio e Olio", {"name": "Spaghetti", "amount": "250 g"})
    [entry] = await _linked(answer(link("spaghetti", "s1", [("250 g", 0.5)])))
    assert (await client.post(f"/api/groomer/log/{entry.id}/undo")).status_code == 200
    dish = await _dish("Leer")
    r = await client.put(f"/api/planner/dishes/{dish.id}",          # saving a dish copies no product
                         json={"name": "Carbonara", "ingredients": [{"name": "Spaghetti", "amount": "1 kg"}]})
    assert r.json()["ingredients"][0]["link_state"] == "new"

    ai = FakeAI([answer(link("spaghetti", "s1", [("1 kg", 2.0)]))])
    await _run(FakePicnic({"Spaghetti": [SPAGHETTI]}), ai)

    assert [c["id"] for c in _sent(ai)[0]["kandidaten"]] == ["s1"]
    assert _state((await _rows())["Spaghetti"][2]) == ("s1", 2.0, "auto")


async def test_what_the_dish_form_sends_after_an_edit(client: AsyncClient):
    """The form sends "new" with the product when the amount of an automatic link
    changes, and no product when such an ingredient is renamed."""
    dish = await _dish("Bolognese", {"name": "Spaghetti", "amount": "250 g"}, {"name": "Tomaten", "amount": "400 g"})
    await _linked(answer(link("spaghetti", "s1", [("250 g", 0.5)]), link("tomaten", "t1", [("400 g", 0.8)])),
                  results={"Spaghetti": [SPAGHETTI], "Tomaten": [hit("t1", "Rispentomaten")]})

    r = await client.put(f"/api/planner/dishes/{dish.id}", json={"name": "Bolognese", "ingredients": [
        {"name": "Spaghetti", "amount": "1 kg", "picnic_id": "s1", "picnic_name": "Barilla Spaghetti",
         "packs": 0.5, "link_state": "new"},
        {"name": "Reis", "amount": "400 g", "picnic_id": None, "picnic_name": None, "packs": 1}]})
    assert r.status_code == 200, r.text
    picnic = FakePicnic({"Reis": [hit("r1", "Langkornreis", "1 kg")]})
    ai = FakeAI([answer(link("spaghetti", "s1", [("1 kg", 2.0)]), link("reis", "r1", [("400 g", 0.4)]))])
    await _run(picnic, ai)

    assert picnic.searches == ["Reis"]                 # for the amount only the packs are asked
    assert [(c["schluessel"], c["festgelegt"], c["mengen"]) for c in _sent(ai)] == [
        ("spaghetti", True, ["1 kg"]), ("reis", False, ["400 g"])]
    rows = await _rows()
    assert _state(rows["Spaghetti"][0]) == ("s1", 2.0, "auto")
    assert _state(rows["Reis"][0]) == ("r1", 0.4, "auto")


async def test_undo_of_a_pack_estimate_keeps_the_product(client: AsyncClient):
    await _dish("Bolognese", {"name": "Spaghetti", "amount": "500 g", "picnic_id": "s1",
                              "picnic_name": "Barilla Spaghetti"})
    await _dish("Aglio e Olio", {"name": "Spaghetti", "amount": "250 g"})
    [entry] = await _linked(answer(link("spaghetti", "s1", [("250 g", 0.5)])))
    assert entry.before == {"key": "spaghetti", "picnic_id": "s1"}

    r = await client.post(f"/api/groomer/log/{entry.id}/undo")
    assert r.status_code == 200, r.text
    by_hand, estimated = (await _rows())["Spaghetti"]
    # The product was there before the groomer came; a person has the last word now.
    assert _state(estimated) == ("s1", 1.0, "manual")
    assert _state(by_hand) == ("s1", 1.0, "manual")


async def _change_amount(client: AsyncClient, dish_id: int, amount: str) -> None:
    """Save the dish as the form does after another amount for the groomer's spaghetti."""
    r = await client.put(f"/api/planner/dishes/{dish_id}", json={"name": "Bolognese", "ingredients": [
        {"name": "Spaghetti", "amount": amount, "picnic_id": "s1", "picnic_name": "Barilla Spaghetti",
         "packs": 0.5, "link_state": "new"}]})
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("pressed", [0, 1], ids=["the link", "the pack estimate"])
async def test_undo_after_an_amount_change_takes_the_groomers_product_away(client: AsyncClient, pressed: int):
    """The new amount wrote a second log row; both are about the groomer's one link."""
    dish = await _dish("Bolognese", {"name": "Spaghetti", "amount": "250 g"})
    await _linked(answer(link("spaghetti", "s1", [("250 g", 0.5)])), results={"Spaghetti": [SPAGHETTI]})
    await _change_amount(client, dish.id, "1 kg")
    log = await _linked(answer(link("spaghetti", "s1", [("1 kg", 2.0)])))
    assert [entry.before["picnic_id"] for entry in log] == [None, "s1"]

    r = await client.post(f"/api/groomer/log/{log[pressed].id}/undo")

    assert (r.status_code, r.json().get("status")) == (200, "undone"), r.text
    assert _state((await _rows())["Spaghetti"][0]) == (None, 1.0, "none")
    # The other row is settled with it, not left to complain about a change by hand.
    assert [entry.status for entry in await _log()] == ["undone", "undone"]
    r = await client.post(f"/api/groomer/log/{log[1 - pressed].id}/undo")
    assert (r.status_code, r.json()["detail"]["error"]) == (409, "Das ist schon erledigt.")

    await _dish("Carbonara", {"name": "Spaghetti", "amount": "500 g"})
    ai = FakeAI([answer(link("spaghetti"))])
    await _run(FakePicnic({"Spaghetti": [SPAGHETTI]}), ai)
    assert _sent(ai)[0]["kandidaten"] == []             # not offered again


async def test_undo_while_the_new_amount_waits_for_its_packs(client: AsyncClient):
    dish = await _dish("Bolognese", {"name": "Spaghetti", "amount": "250 g"})
    [entry] = await _linked(answer(link("spaghetti", "s1", [("250 g", 0.5)])), results={"Spaghetti": [SPAGHETTI]})
    await _change_amount(client, dish.id, "1 kg")

    r = await client.post(f"/api/groomer/log/{entry.id}/undo")

    assert r.status_code == 200, r.text
    assert _state((await _rows())["Spaghetti"][0]) == (None, 1.0, "none")
    assert await _pending() == 0


@pytest.mark.parametrize("pressed", [0, 1], ids=["the link", "the pack estimate"])
async def test_undo_leaves_the_product_a_person_chose_for_the_name(client: AsyncClient, pressed: int):
    """The groomer found it first, then a person set it for the name: what copies it since is theirs."""
    await _dish("Bolognese", {"name": "Spaghetti", "amount": "250 g"})
    await _linked(answer(link("spaghetti", "s1", [("250 g", 0.5)])), results={"Spaghetti": [SPAGHETTI]})
    await _dish("Carbonara", {"name": "Spaghetti", "amount": "500 g", "picnic_id": "s1",
                              "picnic_name": "Barilla Spaghetti", "link_state": "manual"})
    await _dish("Aglio e Olio", {"name": "Spaghetti", "amount": "1 kg"})
    log = await _linked(answer(link("spaghetti", "s1", [("1 kg", 2.0)])))
    await _dish("Pesto", {"name": "Spaghetti", "amount": "2 kg"})

    assert (await client.post(f"/api/groomer/log/{log[pressed].id}/undo")).status_code == 200

    gone = (None, 1.0, "none")
    bolognese, carbonara, aglio, pesto = map(_state, (await _rows())["Spaghetti"])
    assert carbonara == ("s1", 1.0, "manual")
    assert pesto == ("s1", 1.0, "new")                   # still waits for its packs
    if pressed == 1:                                     # only these packs were estimated wrong
        assert (bolognese, aglio) == (("s1", 0.5, "auto"), ("s1", 1.0, "manual"))
        assert [entry.status for entry in await _log()] == ["applied", "undone"]
    else:
        assert (bolognese, aglio) == (gone, gone)
        assert [entry.status for entry in await _log()] == ["undone", "undone"]


async def test_undo_of_the_packs_leaves_the_other_estimates_alone(client: AsyncClient):
    """Each estimate is undone by itself; none calls the other one a change by hand."""
    await _dish("Bolognese", {"name": "Spaghetti", "amount": "500 g", "picnic_id": "s1",
                              "picnic_name": "Barilla Spaghetti"})
    await _dish("Aglio e Olio", {"name": "Spaghetti", "amount": "250 g"})
    await _linked(answer(link("spaghetti", "s1", [("250 g", 0.5)])))
    await _dish("Carbonara", {"name": "Spaghetti", "amount": "1 kg"}, {"name": "Spaghetti", "amount": "1  KG"})
    log = await _linked(answer(link("spaghetti", "s1", [("1 kg", 2.0)])))
    assert [entry.after["packs"] for entry in log] == [{"250 g": 0.5}, {"1 kg": 2.0, "1  KG": 2.0}]

    assert (await client.post(f"/api/groomer/log/{log[1].id}/undo")).status_code == 200
    by_hand = ("s1", 1.0, "manual")
    assert [*map(_state, (await _rows())["Spaghetti"])] == [by_hand, ("s1", 0.5, "auto"), by_hand, by_hand]

    r = await client.post(f"/api/groomer/log/{log[0].id}/undo")
    assert r.status_code == 200, r.text
    assert [*map(_state, (await _rows())["Spaghetti"])] == [by_hand] * 4
    assert [entry.status for entry in await _log()] == ["undone", "undone"]


async def test_undo_of_packs_no_dish_needs_any_more_touches_nothing(client: AsyncClient):
    await _dish("Bolognese", {"name": "Spaghetti", "amount": "500 g", "picnic_id": "s1",
                              "picnic_name": "Barilla Spaghetti"})
    await _dish("Aglio e Olio", {"name": "Spaghetti", "amount": "250 g"})
    await _linked(answer(link("spaghetti", "s1", [("250 g", 0.5)])))
    carbonara = await _dish("Carbonara", {"name": "Spaghetti", "amount": "1 kg"})
    log = await _linked(answer(link("spaghetti", "s1", [("1 kg", 2.0)])))
    assert (await client.delete(f"/api/planner/dishes/{carbonara.id}")).status_code == 200

    r = await client.post(f"/api/groomer/log/{log[1].id}/undo")
    assert r.status_code == 200, r.text                  # nobody has changed anything by hand
    assert [*map(_state, (await _rows())["Spaghetti"])] == [("s1", 1.0, "manual"), ("s1", 0.5, "auto")]


async def test_undo_of_the_packs_after_the_person_changed_to_another_product(client: AsyncClient):
    """They had set s1 when the packs were estimated, and have replaced it since:
    s1 is the groomer's alone again, and nobody wants it."""
    await _dish("Bolognese", {"name": "Spaghetti", "amount": "250 g"})
    await _linked(answer(link("spaghetti", "s1", [("250 g", 0.5)])), results={"Spaghetti": [SPAGHETTI]})
    carbonara = await _dish("Carbonara", {"name": "Spaghetti", "amount": "500 g", "picnic_id": "s1",
                                          "picnic_name": "Barilla Spaghetti", "link_state": "manual"})
    await _dish("Aglio e Olio", {"name": "Spaghetti", "amount": "1 kg"})
    log = await _linked(answer(link("spaghetti", "s1", [("1 kg", 2.0)])))
    assert log[1].before.get("by_hand") is True
    r = await client.put(f"/api/planner/dishes/{carbonara.id}", json={"name": "Carbonara", "ingredients": [
        {"name": "Spaghetti", "amount": "500 g", "picnic_id": "s2", "picnic_name": "De Cecco Spaghetti",
         "packs": 1, "link_state": "manual"}]})
    assert r.status_code == 200, r.text

    assert (await client.post(f"/api/groomer/log/{log[1].id}/undo")).status_code == 200

    states = sorted(map(_state, (await _rows())["Spaghetti"]), key=str)
    assert states == [("s2", 1.0, "manual"), (None, 1.0, "none"), (None, 1.0, "none")]
    assert [entry.status for entry in await _log()] == ["undone", "undone"]


async def test_undo_of_the_packs_keeps_a_persons_product_when_their_dish_is_gone(client: AsyncClient):
    """As above, but the dish the person set it in is deleted by then; also
    when another amount has written one more estimate since."""
    await _dish("Bolognese", {"name": "Spaghetti", "amount": "250 g"})
    await _linked(answer(link("spaghetti", "s1", [("250 g", 0.5)])), results={"Spaghetti": [SPAGHETTI]})
    carbonara = await _dish("Carbonara", {"name": "Spaghetti", "amount": "500 g", "picnic_id": "s1",
                                          "picnic_name": "Barilla Spaghetti", "link_state": "manual"})
    aglio = await _dish("Aglio e Olio", {"name": "Spaghetti", "amount": "1 kg"})
    await _linked(answer(link("spaghetti", "s1", [("1 kg", 2.0)])))
    assert (await client.delete(f"/api/planner/dishes/{carbonara.id}")).status_code == 200
    await _change_amount(client, aglio.id, "2 kg")
    log = await _linked(answer(link("spaghetti", "s1", [("2 kg", 4.0)])))
    assert [entry.before["picnic_id"] for entry in log] == [None, "s1", "s1"]

    assert (await client.post(f"/api/groomer/log/{log[2].id}/undo")).status_code == 200

    bolognese, aglio_row = map(_state, (await _rows())["Spaghetti"])
    assert (bolognese, aglio_row) == (("s1", 0.5, "auto"), ("s1", 1.0, "manual"))
    assert [entry.status for entry in await _log()] == ["applied", "applied", "undone"]


async def test_undo_of_the_packs_keeps_a_product_the_groomer_found_only_later(client: AsyncClient):
    """The estimate was made for a person's product; that the groomer has
    linked the same one since, for another dish, does not make it the groomer's."""
    bolognese = await _dish("Bolognese", {"name": "Spaghetti", "amount": "500 g", "picnic_id": "s1",
                                          "picnic_name": "Barilla Spaghetti"})
    await _dish("Aglio e Olio", {"name": "Spaghetti", "amount": "250 g"})
    await _linked(answer(link("spaghetti", "s1", [("250 g", 0.5)])))
    assert (await client.delete(f"/api/planner/dishes/{bolognese.id}")).status_code == 200
    dish = await _dish("Leer")
    r = await client.put(f"/api/planner/dishes/{dish.id}",          # saving a dish copies no product
                         json={"name": "Carbonara", "ingredients": [{"name": "Spaghetti", "amount": "1 kg"}]})
    assert r.status_code == 200, r.text
    log = await _linked(answer(link("spaghetti", "s1", [("1 kg", 2.0)])), results={"Spaghetti": [SPAGHETTI]})
    assert [entry.before["picnic_id"] for entry in log] == ["s1", None]

    assert (await client.post(f"/api/groomer/log/{log[0].id}/undo")).status_code == 200

    aglio, carbonara = map(_state, (await _rows())["Spaghetti"])
    assert (aglio, carbonara) == (("s1", 1.0, "manual"), ("s1", 2.0, "auto"))
    assert [entry.status for entry in await _log()] == ["undone", "applied"]


async def test_undo_of_no_product_lets_the_groomer_try_again(client: AsyncClient):
    await _dish("Risotto", {"name": "Safranfäden", "amount": "1 Prise"}, {"name": "Salz", "staple": True})
    [entry] = await _linked(answer(link("safranfäden", grund="Gibt es bei Picnic nicht.")))
    assert _state((await _rows())["Safranfäden"][0]) == (None, 1.0, "none")

    r = await client.post(f"/api/groomer/log/{entry.id}/undo")
    assert r.status_code == 200, r.text
    rows = await _rows()
    assert rows["Safranfäden"][0].link_state == "new"
    assert rows["Salz"][0].link_state == "none"        # staples stay out of it
    assert await _pending() == 1


async def test_accept_confirms_an_unsure_link(client: AsyncClient):
    await _dish("Ofenkäse", {"name": "Käse", "amount": "200 g"})
    [entry] = await _linked(answer(link("käse", "k1", [("200 g", 0.5)], sicher=False)),
                            results={"Käse": [hit("k1", "Gouda jung", "400 g")]})

    r = await client.post(f"/api/groomer/log/{entry.id}/accept")
    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["unsure"]) == ("applied", False)
    assert _state((await _rows())["Käse"][0]) == ("k1", 0.5, "auto")
    # Confirmed, it can still be undone.
    assert (await client.post(f"/api/groomer/log/{entry.id}/undo")).status_code == 200
    assert _state((await _rows())["Käse"][0]) == (None, 1.0, "none")


async def test_staples_and_settled_rows_are_left_alone():
    await _dish("Bolognese",
                {"name": "Salz", "staple": True},
                {"name": "Spaghetti", "picnic_id": "s1", "picnic_name": "Barilla", "link_state": "manual"},
                {"name": "Tomaten", "picnic_id": "t1", "picnic_name": "Rispe", "link_state": "auto"},
                {"name": "Parmesan", "picnic_id": "p1", "picnic_name": "Parmigiano", "link_state": "unsure"},
                {"name": "Safranfäden", "link_state": "none"})
    picnic, ai = FakePicnic(), FakeAI([])

    result = await _run(picnic, ai)

    assert result == TaskResult()
    assert picnic.searches == [] and ai.requests == []
    assert await _pending() == 0
    assert [row.link_state for rows in (await _rows()).values() for row in rows] == [
        "none", "manual", "auto", "unsure", "none"]


async def test_limit_caps_the_cases_and_reports_more():
    await _dish("Bolognese", {"name": "Spaghetti"}, {"name": "Tomaten"}, {"name": "Basilikum"})
    picnic = FakePicnic({"Spaghetti": [SPAGHETTI], "Tomaten": [hit("t1", "Rispentomaten")]})
    ai = FakeAI([answer(link("spaghetti", "s1", [("", 1.0)]), link("tomaten", "t1", [("", 1.0)]))])

    result = await _run(picnic, ai, limit=2)

    assert (result.done, result.more) == (2, True)
    assert picnic.searches == ["Spaghetti", "Tomaten"]
    assert await _pending() == 1


async def test_a_run_that_settles_nothing_asks_for_no_follow_up():
    await _dish("Bolognese", {"name": "Spaghetti"}, {"name": "Tomaten"}, {"name": "Basilikum"})
    picnic = FakePicnic({"Spaghetti": [SPAGHETTI], "Tomaten": [hit("t1", "Rispentomaten")]})
    ai = FakeAI([answer(link("spaghetti", "s999"), link("tomaten", "t999"))])

    result = await _run(picnic, ai, limit=2)

    assert (result.done, result.more) == (0, False)
    assert await _pending() == 3


async def test_without_picnic_only_workable_cases_take_up_the_limit():
    await _seed(PicnicProduct(picnic_id="z1", name="Bio Zitronen", unit_quantity="500 g"),
                PicnicProduct(picnic_id="m1", name="Kokosmilch", unit_quantity="400 ml"))
    await _dish("Tarte", {"name": "Safranfäden"}, {"name": "Kardamom"}, {"name": "Sternanis"},
                {"name": "Zitrone", "amount": "1"}, {"name": "Milch", "amount": "200 ml"})
    ai = FakeAI([answer(link("zitrone", "z1", [("1", 0.25)]))])

    result = await _run(None, ai, limit=1)

    assert [case["schluessel"] for case in _sent(ai)] == ["zitrone"]
    assert _state((await _rows())["Zitrone"][0]) == ("z1", 0.25, "auto")
    assert (result.done, result.more) == (1, True)          # Milch can still be worked on


async def test_pause_between_picnic_searches(monkeypatch):
    events: list[tuple] = []

    async def sleep(seconds):
        events.append(("sleep", seconds))

    class RecordingPicnic(FakePicnic):
        async def search(self, query):
            events.append(("search", query))
            return await super().search(query)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    await _dish("Bolognese", {"name": "Spaghetti"}, {"name": "Tomaten"})
    ai = FakeAI([answer(link("spaghetti", neue_suche="Nudeln"), link("tomaten")),
                 answer(link("spaghetti"))])

    async with TestingSessionLocal() as db:
        await ingredients.run(db, RecordingPicnic(), ai, run_id="r1", pause_s=2.5)

    assert events == [("search", "Spaghetti"), ("sleep", 2.5), ("search", "Tomaten"),
                      ("sleep", 2.5), ("search", "Nudeln")]


def test_the_schema_matches_what_the_app_parses():
    """INGREDIENT_SCHEMA is what Claude is held to; the answer models are what the app reads."""
    item = ingredients.INGREDIENT_SCHEMA["properties"]["zuordnungen"]["items"]
    assert set(item["required"]) == set(item["properties"]) == set(ingredient_prompt.Zuordnung.model_fields)
    packs = item["properties"]["packungen"]["items"]
    assert set(packs["required"]) == set(packs["properties"]) == set(ingredient_prompt.Packungen.model_fields)
    assert item["additionalProperties"] is False and packs["additionalProperties"] is False
