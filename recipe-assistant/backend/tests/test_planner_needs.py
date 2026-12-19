"""Meal planner: what the plan needs bought, and putting it into the cart."""

import pytest
from httpx import AsyncClient

from app.main import app
from app.models.inventory import InventoryItem
from app.models.picnic import PicnicEanLink, PicnicProduct
from app.routers import planner
from app.services.picnic.client import PicnicAPIError, get_picnic_client
from tests.conftest import TestingSessionLocal
from tests.fixtures.picnic.fake_client import FakePicnicClient

MONDAY = "2026-12-21"
WEDNESDAY = "2026-12-23"
SUNDAY = "2026-12-27"


@pytest.fixture(autouse=True)
def picnic(monkeypatch):
    """Picnic on, with a fake client and no pauses or cached cart between tests."""
    fake = FakePicnicClient()
    fake.deliveries_summary = []
    app.dependency_overrides[get_picnic_client] = lambda: fake
    monkeypatch.setenv("PICNIC_MAIL", "test@example.com")
    monkeypatch.setenv("PICNIC_PASSWORD", "secret")
    monkeypatch.setattr(planner, "CART_ADD_PAUSE", 0)
    from app.config import get_settings

    get_settings.cache_clear()
    planner.forget_live_cart()
    try:
        yield fake
    finally:
        app.dependency_overrides.pop(get_picnic_client, None)
        get_settings.cache_clear()
        planner.forget_live_cart()


async def _person(client: AsyncClient, name: str) -> dict:
    return (await client.post("/api/persons/", json={"name": name})).json()


async def _dish(client: AsyncClient, name: str, ingredients: list[dict], servings=2) -> dict:
    r = await client.post(
        "/api/planner/dishes", json={"name": name, "servings": servings, "ingredients": ingredients}
    )
    assert r.status_code == 201, r.text
    return r.json()


async def _plan(client: AsyncClient, dish: dict, day=MONDAY, **extra) -> dict:
    r = await client.post(
        "/api/planner/plan/entries", json={"day": day, "slot": "abend", "dish_id": dish["id"], **extra}
    )
    assert r.status_code == 201, r.text
    return r.json()


async def _needs(client: AsyncClient, start=MONDAY, end=SUNDAY, **params) -> dict:
    r = await client.get("/api/planner/needs", params={"start": start, "end": end, **params})
    assert r.status_code == 200, r.text
    return r.json()


async def _seed(*rows) -> None:
    async with TestingSessionLocal() as db:
        db.add_all(rows)
        await db.commit()


SPAGHETTI = {"name": "Spaghetti", "amount": "250 g", "picnic_id": "s200",
             "picnic_name": "Barilla Spaghetti", "packs": 0.5}


async def test_packs_add_up_over_the_plan_and_round_up(client: AsyncClient):
    await _person(client, "Anna")
    await _person(client, "Ben")
    bolo = await _dish(client, "Bolognese", [SPAGHETTI, {"name": "Salz", "staple": True}])
    aglio = await _dish(client, "Aglio e Olio", [SPAGHETTI])
    await _plan(client, bolo)                    # 2 eat, dish is for 2: 0.5 packs
    await _plan(client, aglio, day=WEDNESDAY)    # another 0.5

    needs = await _needs(client)
    assert needs["entries"] == 2
    (item,) = needs["items"]                     # the staple is not on the list
    assert (item["picnic_id"], item["packs"], item["needed"], item["missing"]) == ("s200", 1.0, 1, 1)
    assert [u["title"] for u in item["uses"]] == ["Bolognese", "Aglio e Olio"]

    await _plan(client, aglio, day=SUNDAY)       # 1.5 packs -> 2 whole ones
    assert (await _needs(client))["items"][0]["needed"] == 2
    # Outside the range it does not count.
    assert (await _needs(client, end=WEDNESDAY))["items"][0]["needed"] == 1


async def test_portions_scale_the_need(client: AsyncClient):
    anna = await _person(client, "Anna")
    await _person(client, "Ben")
    dish = await _dish(client, "Bolognese", [{**SPAGHETTI, "packs": 1}], servings=2)

    entry = await _plan(client, dish, person_ids=[anna["id"]])          # one eats: half
    assert (await _needs(client))["items"][0]["packs"] == 0.5
    await client.put(f"/api/planner/plan/entries/{entry['id']}", json={"servings": 6})
    assert (await _needs(client))["items"][0]["needed"] == 3            # cooked for six


async def test_stock_cart_and_open_orders_are_taken_off(client: AsyncClient, picnic):
    dish = await _dish(client, "Bolognese", [{**SPAGHETTI, "packs": 4}])
    await _plan(client, dish)
    await _seed(
        PicnicProduct(picnic_id="s200", name="Barilla Spaghetti Nr. 5", unit_quantity="500 g",
                      image_id="img-200", last_price_cents=149),
        PicnicEanLink(ean="8000270013122", picnic_id="s200"),
        InventoryItem(barcode="8000270013122", name="Barilla Spaghetti", quantity=1),
        InventoryItem(barcode="111", name="Ja! Spaghetti 500 g", quantity=2),
        InventoryItem(barcode="222", name="Tomaten", quantity=5),
    )
    picnic.cart_items = {"s200": 1}
    picnic.deliveries_summary = [{"delivery_id": "del-1", "status": "CURRENT"}]  # 1x s200 on its way

    needs = await _needs(client)
    assert needs["picnic_live"] is True
    (item,) = needs["items"]
    assert (item["needed"], item["stock"], item["in_cart"], item["incoming"], item["missing"]) == (
        4, 1, 1, 1, 1,
    )
    assert (item["name"], item["unit_quantity"], item["price_cents"]) == (
        "Barilla Spaghetti Nr. 5", "500 g", 149,
    )
    # Another product that sounds like the ingredient is only a hint.
    assert item["similar_stock"] == [{"name": "Ja! Spaghetti 500 g", "quantity": 2}]


async def test_ingredients_without_a_product_are_reported(client: AsyncClient):
    dish = await _dish(client, "Suppe", [{"name": "Lauch", "amount": "1 Stange"}])
    other = await _dish(client, "Quiche", [{"name": "Lauch", "amount": "2 Stangen"}])
    await _plan(client, dish)
    await _plan(client, other, day=WEDNESDAY)
    await client.post("/api/planner/plan/entries", json={"day": MONDAY, "slot": "mittag", "title": "Reste"})

    needs = await _needs(client)
    assert needs["items"] == []
    assert needs["entries_without_dish"] == 1
    (row,) = needs["unlinked"]
    assert (row["name"], row["amounts"]) == ("Lauch", ["1 Stange", "2 Stangen"])
    assert sorted(row["ingredient_ids"]) == sorted(
        [dish["ingredients"][0]["id"], other["ingredients"][0]["id"]]
    )


async def test_proposals_count_only_on_request(client: AsyncClient):
    dish = await _dish(client, "Bolognese", [SPAGHETTI])
    entry = await _plan(client, dish)
    async with TestingSessionLocal() as db:
        from app.models.meal_plan import MealPlanEntry

        (await db.get(MealPlanEntry, entry["id"])).proposed = True
        await db.commit()

    assert (await _needs(client))["items"] == []
    assert len((await _needs(client, include_proposed=True))["items"]) == 1


async def test_need_without_picnic_still_counts_stock(client: AsyncClient, monkeypatch):
    monkeypatch.setenv("PICNIC_MAIL", "")
    from app.config import get_settings

    get_settings.cache_clear()
    dish = await _dish(client, "Bolognese", [SPAGHETTI])
    await _plan(client, dish)

    needs = await _needs(client)
    assert needs["picnic_live"] is False and needs["picnic_error"]
    assert needs["items"][0]["missing"] == 1
    r = await client.post("/api/planner/needs/to-cart", json={"items": [{"picnic_id": "s200", "count": 1}]})
    assert r.status_code == 503


async def test_cart_is_read_once_a_minute(client: AsyncClient, picnic):
    dish = await _dish(client, "Bolognese", [SPAGHETTI])
    await _plan(client, dish)
    picnic.cart_items = {"s200": 1}
    assert (await _needs(client))["items"][0]["in_cart"] == 1

    picnic.cart_items = {"s200": 5}               # changed behind our back: still cached
    assert (await _needs(client))["items"][0]["in_cart"] == 1
    # Adding through the planner drops the cache.
    await client.post("/api/planner/needs/to-cart", json={"items": [{"picnic_id": "s200", "count": 1}]})
    assert (await _needs(client))["items"][0]["in_cart"] == 6


async def test_to_cart_adds_and_reports_what_picnic_refused(client: AsyncClient, picnic):
    async def add_product(picnic_id: str, count: int = 1):
        if picnic_id == "gone":
            raise PicnicAPIError("UNAVAILABLE", "nicht lieferbar")
        picnic.added_products.append((picnic_id, count))
        return {"ok": True}

    picnic.add_product = add_product
    r = await client.post(
        "/api/planner/needs/to-cart",
        json={"items": [{"picnic_id": "s200", "count": 2}, {"picnic_id": "gone", "count": 1},
                        {"picnic_id": "s100", "count": 1}]},
    )
    assert r.status_code == 200
    assert picnic.added_products == [("s200", 2), ("s100", 1)]
    assert r.json()["failed"] == [{"picnic_id": "gone", "error": "nicht lieferbar"}]

    assert (await client.post(
        "/api/planner/needs/to-cart", json={"items": [{"picnic_id": "s200", "count": 0}]}
    )).status_code == 422


async def test_to_cart_stops_at_the_first_unexpected_failure(client: AsyncClient, picnic):
    picnic.raise_on_add = {"s2": "Verbindung weg"}
    r = await client.post(
        "/api/planner/needs/to-cart",
        json={"items": [{"picnic_id": p, "count": 1} for p in ("s1", "s2", "s3")]},
    )
    assert picnic.added_products == [("s1", 1)]                 # s3 was never tried
    assert [f["picnic_id"] for f in r.json()["failed"]] == ["s2", "s3"]


async def test_link_suggestions_come_from_what_is_already_known(client: AsyncClient):
    await _seed(
        PicnicProduct(picnic_id="s200", name="Barilla Spaghetti Nr. 5 500 g", unit_quantity="500 g"),
        PicnicProduct(picnic_id="s201", name="Ja! Spaghetti", last_price_cents=79),
        PicnicProduct(picnic_id="s100", name="Ja! Vollmilch 1 L"),
        PicnicProduct(picnic_id="s300", name="Kokosmilch"),
    )
    await _dish(client, "Aglio", [{"name": "Spaghetti", "picnic_id": "s201", "picnic_name": "Ja! Spaghetti"}])

    r = await client.get("/api/planner/link-suggestions", params={"name": "Spaghetti"})
    assert [(s["picnic_id"], s["used_before"]) for s in r.json()] == [("s201", True), ("s200", False)]
    milk = await client.get("/api/planner/link-suggestions", params={"name": "Milch"})
    assert {s["picnic_id"] for s in milk.json()} == {"s100", "s300"}   # compounds end in the word
    assert (await client.get("/api/planner/link-suggestions", params={"name": "Zimt"})).json() == []


async def test_link_suggestions_see_through_plural_forms(client: AsyncClient):
    """Recipes say "1 Zitrone", the shop sells "Zitronen"."""
    await _seed(
        PicnicProduct(picnic_id="z1", name="Bio Zitronen"),
        PicnicProduct(picnic_id="k1", name="Kartoffeln festkochend"),
        PicnicProduct(picnic_id="e1", name="Bio Eier"),
        PicnicProduct(picnic_id="c1", name="Braune Champignons"),
    )

    async def found(name: str) -> list[str]:
        r = await client.get("/api/planner/link-suggestions", params={"name": name})
        return [s["picnic_id"] for s in r.json()]

    assert await found("Zitrone") == ["z1"]
    assert await found("Kartoffel") == ["k1"]
    assert await found("Ei") == ["e1"]
    assert await found("Champignon") == ["c1"]
    assert await found("Tomate") == []
