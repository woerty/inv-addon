"""Meal planner: dishes, plan entries, proposals."""

from httpx import AsyncClient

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
