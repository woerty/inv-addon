"""Meal planner: dishes, plan entries, proposals."""

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.models.meal_plan import DishIngredient
from app.services.groomer import ingredients
from tests.conftest import TestingSessionLocal

MONDAY = "2026-12-21"
TUESDAY = "2026-12-22"
SUNDAY = "2026-12-27"


async def _person(client: AsyncClient, name: str) -> dict:
    r = await client.post("/api/persons/", json={"name": name})
    assert r.status_code == 201
    return r.json()


async def _dish(client: AsyncClient, name="Spaghetti Bolognese", **extra) -> dict:
    body = {
        "name": name,
        "servings": 2,
        "ingredients": [
            {"name": "Spaghetti", "amount": "250 g", "picnic_id": "s200",
             "picnic_name": "Barilla Spaghetti", "packs": 0.5},
            {"name": "Salz", "staple": True},
        ],
        **extra,
    }
    r = await client.post("/api/planner/dishes", json=body)
    assert r.status_code == 201, r.text
    return r.json()


async def _entry(client: AsyncClient, **body) -> dict:
    r = await client.post("/api/planner/plan/entries", json={"day": MONDAY, "slot": "abend", **body})
    assert r.status_code == 201, r.text
    return r.json()


async def _plan(client: AsyncClient, start=MONDAY, end=SUNDAY) -> list[dict]:
    r = await client.get("/api/planner/plan", params={"start": start, "end": end})
    assert r.status_code == 200
    return r.json()


async def test_dish_crud(client: AsyncClient):
    dish = await _dish(client, name="  Spaghetti Bolognese ")
    assert dish["name"] == "Spaghetti Bolognese"
    assert dish["draft"] is False
    assert [i["name"] for i in dish["ingredients"]] == ["Spaghetti", "Salz"]
    assert dish["ingredients"][0]["packs"] == 0.5

    r = await client.put(
        f"/api/planner/dishes/{dish['id']}",
        json={"name": "Bolo", "servings": 4, "ingredients": [{"name": "Hackfleisch"}]},
    )
    assert r.status_code == 200
    assert r.json()["servings"] == 4
    assert [i["name"] for i in r.json()["ingredients"]] == ["Hackfleisch"]

    assert [d["name"] for d in (await client.get("/api/planner/dishes")).json()] == ["Bolo"]
    assert (await client.delete(f"/api/planner/dishes/{dish['id']}")).status_code == 200
    assert (await client.get(f"/api/planner/dishes/{dish['id']}")).status_code == 404


async def test_dish_rejects_bad_input(client: AsyncClient):
    for body in (
        {"name": "  "},
        {"name": "Suppe", "servings": 0},
        {"name": "Suppe", "ingredients": [{"name": ""}]},
        {"name": "Suppe", "ingredients": [{"name": "Lauch", "packs": 0}]},
    ):
        assert (await client.post("/api/planner/dishes", json=body)).status_code == 422, body


async def test_new_dish_takes_the_picnic_link_another_dish_uses(client: AsyncClient):
    await _dish(client)
    r = await client.post(
        "/api/planner/dishes",
        json={"name": "Aglio e Olio", "ingredients": [
            {"name": "spaghetti", "amount": "250 g"},
            {"name": "Spaghetti", "amount": "1 kg"},
            {"name": "Knoblauch"},
        ]},
    )
    same_amount, other_amount, unknown = r.json()["ingredients"]
    assert (same_amount["picnic_id"], same_amount["packs"]) == ("s200", 0.5)
    assert (other_amount["picnic_id"], other_amount["packs"]) == ("s200", 1.0)
    assert unknown["picnic_id"] is None


async def test_linking_an_ingredient_links_the_same_name_elsewhere(client: AsyncClient):
    first = (await client.post(
        "/api/planner/dishes", json={"name": "A", "ingredients": [{"name": "Lauch"}]}
    )).json()
    second = (await client.post(
        "/api/planner/dishes", json={"name": "B", "ingredients": [{"name": "Lauch"}, {"name": "Reis"}]}
    )).json()

    r = await client.put(
        f"/api/planner/ingredients/{first['ingredients'][0]['id']}/link",
        json={"picnic_id": "s7", "picnic_name": "Bio Lauch", "packs": 1},
    )
    assert r.json() == {"changed": 2}
    other = (await client.get(f"/api/planner/dishes/{second['id']}")).json()["ingredients"]
    assert [i["picnic_id"] for i in other] == ["s7", None]

    # Clearing touches only the one ingredient.
    r = await client.put(
        f"/api/planner/ingredients/{first['ingredients'][0]['id']}/link", json={"picnic_id": None}
    )
    assert r.json() == {"changed": 1}
    assert (await client.get(f"/api/planner/dishes/{second['id']}")).json()["ingredients"][0][
        "picnic_id"
    ] == "s7"


@pytest.mark.parametrize("name, other", [
    ("Tomaten", "Tomaten (Dose, gehackt)"), ("Tomaten (Dose)", "Tomaten"),
    ("Milch", "Milch 3,5 %"), ("Joghurt 150 g", "Joghurt"), ("Öl/Butter", "Öl Butter"),
])
async def test_a_product_is_shared_only_under_the_whole_name(client: AsyncClient, name: str, other: str):
    """Fresh tomatoes are not the canned ones: each name gets its own product."""
    dish = (await client.post("/api/planner/dishes", json={"name": "A", "ingredients": [
        {"name": name, "amount": "1"}, {"name": other, "amount": "1"}]})).json()
    r = await client.put(f"/api/planner/ingredients/{dish['ingredients'][0]['id']}/link",
                         json={"picnic_id": "c1", "picnic_name": "Produkt c1", "packs": 1})
    assert r.json() == {"changed": 1}

    # Capitals and spaces make no other name; everything else does.
    r = await client.post("/api/planner/dishes", json={"name": "B", "ingredients": [
        {"name": name.upper().replace(" ", "  "), "amount": "1"}, {"name": other, "amount": "1"}]})
    assert [(i["picnic_id"], i["link_state"]) for i in r.json()["ingredients"]] == [("c1", "auto"), (None, "new")]

    for asked, known in ((name, ["c1"]), (other, [])):
        r = await client.get("/api/planner/link-suggestions", params={"name": asked})
        assert [s["picnic_id"] for s in r.json() if s["used_before"]] == known


async def test_entry_defaults_to_the_whole_household(client: AsyncClient):
    anna, ben = await _person(client, "Anna"), await _person(client, "Ben")
    dish = await _dish(client)

    entry = await _entry(client, dish_id=dish["id"])
    assert entry["title"] == "Spaghetti Bolognese"
    assert entry["person_ids"] == [anna["id"], ben["id"]]
    assert entry["proposed"] is False

    solo = await _entry(client, title="Reste", person_ids=[ben["id"]], slot="mittag")
    assert (solo["dish_id"], solo["person_ids"]) == (None, [ben["id"]])

    assert (await client.post(
        "/api/planner/plan/entries", json={"day": MONDAY, "slot": "abend"}
    )).status_code == 422                                      # neither dish nor title
    assert (await client.post(
        "/api/planner/plan/entries", json={"day": MONDAY, "slot": "abend", "title": "x", "person_ids": [999]}
    )).status_code == 422
    assert (await client.post(
        "/api/planner/plan/entries", json={"day": MONDAY, "slot": "nachts", "title": "x"}
    )).status_code == 422


async def test_plan_is_ordered_by_day_meal_and_position(client: AsyncClient):
    await _entry(client, title="Abend 1")
    await _entry(client, title="Abend 2")
    await _entry(client, title="Frühstück", slot="frueh")
    await _entry(client, title="Dienstag", day=TUESDAY, slot="frueh")
    await _entry(client, title="Nächste Woche", day="2026-12-28")

    assert [e["title"] for e in await _plan(client)] == [
        "Frühstück", "Abend 1", "Abend 2", "Dienstag",
    ]
    assert (await client.get(
        "/api/planner/plan", params={"start": SUNDAY, "end": MONDAY}
    )).status_code == 422


async def test_moving_an_entry(client: AsyncClient):
    first = await _entry(client, title="A")
    await _entry(client, title="B")
    target = await _entry(client, title="C", day=TUESDAY, slot="mittag")

    # To another cell: lands at the end.
    r = await client.put(f"/api/planner/plan/entries/{first['id']}", json={"day": TUESDAY, "slot": "mittag"})
    assert (r.json()["day"], r.json()["slot"], r.json()["position"]) == (TUESDAY, "mittag", 1)
    # To the front of its cell.
    r = await client.put(f"/api/planner/plan/entries/{first['id']}", json={"index": 0})
    assert r.json()["position"] == 0
    assert [e["title"] for e in await _plan(client)] == ["B", "A", "C"]
    assert (await client.get("/api/planner/plan", params={"start": TUESDAY, "end": TUESDAY})).json()[
        1
    ]["id"] == target["id"]


async def test_updating_persons_note_and_servings(client: AsyncClient):
    anna, ben = await _person(client, "Anna"), await _person(client, "Ben")
    entry = await _entry(client, title="Suppe")

    r = await client.put(
        f"/api/planner/plan/entries/{entry['id']}",
        json={"person_ids": [anna["id"]], "note": " doppelt kochen ", "servings": 4},
    )
    assert (r.json()["person_ids"], r.json()["note"], r.json()["servings"]) == (
        [anna["id"]], "doppelt kochen", 4,
    )
    # Only what is sent changes; an explicit null clears.
    r = await client.put(f"/api/planner/plan/entries/{entry['id']}", json={"servings": None})
    assert (r.json()["servings"], r.json()["note"], r.json()["person_ids"]) == (
        None, "doppelt kochen", [anna["id"]],
    )
    assert (await client.put(
        f"/api/planner/plan/entries/{entry['id']}", json={"title": " "}
    )).status_code == 422
    assert (await client.put("/api/planner/plan/entries/999", json={"note": "x"})).status_code == 404
    assert ben["id"] not in r.json()["person_ids"]


async def test_copy_and_delete(client: AsyncClient):
    anna = await _person(client, "Anna")
    dish = await _dish(client)
    entry = await _entry(client, dish_id=dish["id"], note="scharf")

    r = await client.post(
        f"/api/planner/plan/entries/{entry['id']}/copy", json={"day": TUESDAY, "slot": "mittag"}
    )
    copy = r.json()
    assert r.status_code == 201
    assert (copy["dish_id"], copy["note"], copy["person_ids"], copy["day"]) == (
        dish["id"], "scharf", [anna["id"]], TUESDAY,
    )
    assert (await client.delete(f"/api/planner/plan/entries/{entry['id']}")).status_code == 200
    assert [e["id"] for e in await _plan(client)] == [copy["id"]]


async def test_plan_survives_deleting_a_dish_or_a_person(client: AsyncClient):
    anna, ben = await _person(client, "Anna"), await _person(client, "Ben")
    dish = await _dish(client)
    entry = await _entry(client, dish_id=dish["id"])

    await client.put(f"/api/planner/dishes/{dish['id']}", json={"name": "Bolo"})
    assert (await _plan(client))[0]["title"] == "Bolo"          # renames follow

    await client.delete(f"/api/planner/dishes/{dish['id']}")
    await client.delete(f"/api/persons/{ben['id']}")
    kept = (await _plan(client))[0]
    assert (kept["id"], kept["title"], kept["dish_id"], kept["person_ids"]) == (
        entry["id"], "Bolo", None, [anna["id"]],
    )


# --- link_state: who linked an ingredient (the groomer works on "new") ---


async def _ingredients(client: AsyncClient, *items: dict, name: str = "Gericht") -> list[dict]:
    r = await client.post("/api/planner/dishes", json={"name": name, "ingredients": list(items)})
    assert r.status_code == 201, r.text
    return r.json()["ingredients"]


def _link(item: dict) -> tuple:
    return (item["picnic_id"], item["packs"], item["link_state"])


async def test_staples_are_settled(client: AsyncClient):
    [salt] = await _ingredients(client, {"name": "Salz", "staple": True})
    assert salt["link_state"] == "none"


async def test_a_product_brings_its_state_or_counts_as_set_by_hand(client: AsyncClient):
    items = await _ingredients(
        client,
        *({"name": f"Zutat {i}", "picnic_id": f"p{i}", **({"link_state": state} if state else {})}
          for i, state in enumerate(["auto", "unsure", "manual", "new", None, "none", "kaputt"])),
    )
    # "new" with a product = packs still open for the groomer; it stays so.
    assert [i["link_state"] for i in items] == [
        "auto", "unsure", "manual", "new", "manual", "manual", "manual"]


async def test_same_name_and_amount_takes_product_packs_and_state(client: AsyncClient):
    await _ingredients(
        client,
        {"name": "Spaghetti", "amount": "250 g", "picnic_id": "s200", "packs": 0.5},
        {"name": "Tomaten", "amount": "400 g", "picnic_id": "t1", "packs": 0.8, "link_state": "unsure"},
    )
    spaghetti, tomaten = await _ingredients(
        client, {"name": "spaghetti", "amount": "250 g"}, {"name": "Tomaten", "amount": "400 g"}
    )
    # A person's link becomes the groomer's when it is copied: undo may take it back.
    assert _link(spaghetti) == ("s200", 0.5, "auto")
    assert _link(tomaten) == ("t1", 0.8, "unsure")


async def test_same_name_other_amount_takes_the_product_and_leaves_the_packs_open(client: AsyncClient):
    await _ingredients(client, {"name": "Spaghetti", "amount": "250 g", "picnic_id": "s200", "packs": 0.5})
    [other] = await _ingredients(client, {"name": "Spaghetti", "amount": "1 kg", "packs": 3})
    assert _link(other) == ("s200", 1.0, "new")


async def test_without_a_product_the_ingredient_waits_unless_none_is_said(client: AsyncClient):
    items = await _ingredients(
        client,
        {"name": "Safranfäden", "link_state": "none"},
        {"name": "Knoblauch"},
        {"name": "Ingwer", "link_state": "auto"},
    )
    assert [_link(i) for i in items] == [(None, 1.0, "none"), (None, 1.0, "new"), (None, 1.0, "new")]

    # The dish form sends the states back; a saved "none" stays.
    dish_id = (await client.get("/api/planner/dishes")).json()[0]["id"]
    r = await client.put(f"/api/planner/dishes/{dish_id}",
                         json={"name": "Gericht", "ingredients": items})
    assert [i["link_state"] for i in r.json()["ingredients"]] == ["none", "new", "new"]


async def test_a_product_removed_in_the_dish_form_stays_removed(client: AsyncClient):
    """× on the product sends "none": the person decided "no product". A new dish
    does not take the product another dish uses for the same name, and a saved
    one keeps "none"."""
    await _ingredients(client, {"name": "Lauch", "amount": "1 Stange", "picnic_id": "s7",
                                "picnic_name": "Bio Lauch", "packs": 0.5}, name="A")
    # New dish: "none" comes before the same-name copy.
    [fresh] = await _ingredients(
        client, {"name": "Lauch", "amount": "1 Stange", "link_state": "none"}, name="B")
    assert _link(fresh) == (None, 1.0, "none")

    # A dish that took the product, saved again with the product removed.
    [copied] = await _ingredients(client, {"name": "Lauch", "amount": "1 Stange"}, name="C")
    assert _link(copied) == ("s7", 0.5, "auto")
    dish_c = next(d for d in (await client.get("/api/planner/dishes")).json() if d["name"] == "C")
    removed = {key: value for key, value in copied.items() if key != "id"}
    removed.update(picnic_id=None, picnic_name=None, packs=1, link_state="none")
    r = await client.put(f"/api/planner/dishes/{dish_c['id']}",
                         json={"name": "C", "ingredients": [removed]})
    assert r.status_code == 200, r.text
    [after] = r.json()["ingredients"]
    assert _link(after) == (None, 1.0, "none")


async def test_an_ingredient_saved_as_none_is_not_open_for_the_groomer(client: AsyncClient):
    """The groomer's open set (`new`) leaves out a row a person saved as "none",
    also when another dish links the same name."""
    await _ingredients(client, {"name": "Lauch", "amount": "1 Stange", "picnic_id": "s7",
                                "picnic_name": "Bio Lauch", "packs": 0.5}, name="A")
    await _ingredients(
        client,
        {"name": "Lauch", "amount": "2 Stangen", "link_state": "none"},
        {"name": "Liebstöckel", "amount": "1 Bund", "link_state": "none"},
        {"name": "Knoblauch", "amount": "1 Zehe"},
        name="B",
    )
    async with TestingSessionLocal() as db:
        open_names = (await db.execute(
            select(DishIngredient.name).where(*ingredients._OPEN))).scalars().all()
        assert sorted(open_names) == ["Knoblauch"]
        assert await ingredients.pending_count(db) == 1


async def test_linking_by_hand_is_manual_and_unlinking_is_none(client: AsyncClient):
    [first] = await _ingredients(client, {"name": "Lauch", "amount": "1 Stange"}, name="A")
    await _ingredients(client, {"name": "lauch", "amount": "1 Stange"}, name="B")
    [other] = await _ingredients(client, {"name": "Lauch", "amount": "3 Stangen", "packs": 2}, name="C")

    r = await client.put(f"/api/planner/ingredients/{first['id']}/link",
                         json={"picnic_id": "s7", "picnic_name": "Bio Lauch", "packs": 0.5})
    assert r.json() == {"changed": 3}
    dishes = (await client.get("/api/planner/dishes")).json()
    # Another amount gets the product but keeps its packs: the groomer estimates them.
    assert [_link(i) for d in dishes for i in d["ingredients"]] == [
        ("s7", 0.5, "manual"), ("s7", 0.5, "manual"), ("s7", 2.0, "new")]

    await client.put(f"/api/planner/ingredients/{other['id']}/link", json={"picnic_id": None})
    dishes = (await client.get("/api/planner/dishes")).json()
    assert [_link(i) for d in dishes for i in d["ingredients"]] == [
        ("s7", 0.5, "manual"), ("s7", 0.5, "manual"), (None, 1.0, "none")]


async def test_needs_flag_products_the_groomer_was_unsure_about(client: AsyncClient):
    r = await client.post("/api/planner/dishes", json={"name": "Bolo", "ingredients": [
        {"name": "Spaghetti", "picnic_id": "s200", "picnic_name": "Barilla", "packs": 0.5,
         "link_state": "unsure"},
        {"name": "Tomaten", "picnic_id": "t1", "picnic_name": "Rispe", "link_state": "auto"},
    ]})
    await _entry(client, dish_id=r.json()["id"])

    needs = (await client.get("/api/planner/needs", params={"start": MONDAY, "end": SUNDAY})).json()
    assert {item["picnic_id"]: item["unsure"] for item in needs["items"]} == {"s200": True, "t1": False}
