"""Meal planner: what the plan needs bought, and putting it into the cart."""

import asyncio
from datetime import datetime, timedelta

import pytest
from httpx import AsyncClient

from app.main import app
from app.models.inventory import InventoryItem
from app.models.picnic import PicnicEanLink, PicnicProduct
from app.models.tracked_product import TrackedProduct
from app.routers import planner
from app.services import meal_plan, plan_ops
from app.services.picnic.client import PicnicAPIError, get_picnic_client
from app.services.picnic.ean_links import stored_picnic_id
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
    plan_ops.forget_live_cart()
    try:
        yield fake
    finally:
        app.dependency_overrides.pop(get_picnic_client, None)
        get_settings.cache_clear()
        plan_ops.forget_live_cart()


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


async def test_stock_counted_through_an_equivalent_link_is_named(client: AsyncClient):
    """Spaghetti from other shops the groomer counts as Picnic's: the need says which."""
    dish = await _dish(client, "Bolognese", [{**SPAGHETTI, "packs": 6}])
    await _plan(client, dish)
    await _seed(
        PicnicEanLink(ean="8000270013122", picnic_id="s200"),
        InventoryItem(barcode="8000270013122", name="Barilla Spaghetti", quantity=1),
        PicnicEanLink(ean="4337256114567", picnic_id="s200", source="equivalent"),
        InventoryItem(barcode="4337256114567", name="ja! Spaghetti", quantity=2),
        PicnicEanLink(ean="EIGEN-NUDELN", picnic_id="s200", source="equivalent"),
        InventoryItem(barcode="EIGEN-NUDELN", name="Spaghetti vom Markt", quantity=1),
        PicnicEanLink(ean="4388844000000", picnic_id="s200", source="equivalent"),
        InventoryItem(barcode="4388844000000", name="REWE Spaghetti", quantity=0),
    )

    (item,) = (await _needs(client))["items"]
    assert (item["stock"], item["missing"]) == (4, 2)
    assert item["equivalent_stock"] == [
        {"name": "ja! Spaghetti", "quantity": 2}, {"name": "Spaghetti vom Markt", "quantity": 1}]


BUTTER = {"name": "Butter", "amount": "1 Pck", "picnic_id": "s7", "picnic_name": "Butter", "packs": 1}


@pytest.mark.parametrize("both_asked", [False, True])
async def test_a_pack_counts_for_the_product_it_is_linked_to_and_no_other(client: AsyncClient, both_asked):
    """The catalog may still have the EAN at the wrong product, and a rule on it too."""
    dish = await _dish(client, "Nudeln", [{**SPAGHETTI, "packs": 1}] + [BUTTER] * both_asked)
    await _plan(client, dish)
    await _seed(
        PicnicProduct(picnic_id="s200", ean="111", name="Barilla Spaghetti"),
        PicnicProduct(picnic_id="s7", name="Butter"),
        TrackedProduct(barcode="111", picnic_id="s200", name="Spaghetti", min_quantity=1, target_quantity=2),
        PicnicEanLink(ean="111", picnic_id="s7", source="paired"),
        InventoryItem(barcode="111", name="Butter", quantity=3),
    )
    stock = {item["picnic_id"]: item["stock"] for item in (await _needs(client))["items"]}
    assert stock == {"s200": 0} | ({"s7": 3} if both_asked else {})


@pytest.mark.parametrize("newest", ["s200", "s7"])
async def test_an_ean_of_several_products_counts_for_the_one_seen_last(newest):
    """As for a restock rule, and for one only, whichever is asked about."""
    seen = datetime(2026, 12, 1)
    await _seed(
        *(PicnicProduct(picnic_id=picnic_id, ean="111", name=picnic_id,
                        last_seen=seen + timedelta(days=picnic_id == newest)) for picnic_id in ("s200", "s7")),
        InventoryItem(barcode="111", name="Butter", quantity=3),
    )
    async with TestingSessionLocal() as db:
        assert await stored_picnic_id(db, "111") == (True, newest)
        assert await meal_plan.counted_picnic_id(db, "111") == newest
        for asked in (["s200"], ["s7"], ["s200", "s7"]):
            counts = newest in asked
            assert await meal_plan.stock_by_picnic_id(db, asked) == (
                {newest: 3} if counts else {}, {"111"} if counts else set())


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


async def test_unlinked_names_that_differ_in_brackets_are_rows_of_their_own(client: AsyncClient):
    """Linking a row links its name: one row for both would leave half of it open."""
    dish = await _dish(client, "Salat", [{"name": "Tomaten", "amount": "2"},
                                         {"name": "Tomaten (Dose)", "amount": "400 g"},
                                         {"name": "tomaten", "amount": "3"}])
    await _plan(client, dish)

    fresh, canned = (await _needs(client))["unlinked"]
    assert [(row["name"], row["amounts"], len(row["ingredient_ids"])) for row in (fresh, canned)] == [
        ("Tomaten", ["2", "3"], 2), ("Tomaten (Dose)", ["400 g"], 1)]

    r = await client.put(f"/api/planner/ingredients/{fresh['ingredient_ids'][0]}/link",
                         json={"picnic_id": "t1", "picnic_name": "Rispentomaten", "packs": 1})
    assert r.json() == {"changed": 2}
    needs = await _needs(client)
    assert [row["name"] for row in needs["unlinked"]] == ["Tomaten (Dose)"]
    assert [item["picnic_id"] for item in needs["items"]] == ["t1"]


async def test_unlinked_rows_say_whether_the_groomer_still_tries(client: AsyncClient):
    """`new` means the groomer will still look for a product; `none` means it gave up
    (nothing found) or a person removed the product. One `new` ingredient is enough."""
    soup = await _dish(client, "Suppe", [
        {"name": "Lauch", "amount": "1 Stange"},
        {"name": "Liebstöckel", "amount": "1 Bund", "link_state": "none"},
        {"name": "Ingwer", "amount": "1 Stück", "link_state": "none"},
    ])
    curry = await _dish(client, "Curry", [{"name": "Ingwer", "amount": "2 Stück"}])
    await _plan(client, soup)
    await _plan(client, curry, day=WEDNESDAY)
    assert [i["link_state"] for i in soup["ingredients"]] == ["new", "none", "none"]
    assert curry["ingredients"][0]["link_state"] == "new"

    rows = {row["name"]: row for row in (await _needs(client))["unlinked"]}
    assert rows["Lauch"]["auto_pending"] is True
    assert rows["Liebstöckel"]["auto_pending"] is False
    # Same name, one given up and one still open: the groomer still tries.
    assert len(rows["Ingwer"]["ingredient_ids"]) == 2
    assert rows["Ingwer"]["auto_pending"] is True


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


async def test_fresh_need_asks_picnic_again(client: AsyncClient, picnic):
    """Before the page puts the need into the cart it must know the cart as it is
    now: a restock after a scan or the Picnic app may have changed it."""
    dish = await _dish(client, "Bolognese", [SPAGHETTI])
    await _plan(client, dish)
    assert (await _needs(client))["items"][0]["missing"] == 1

    generation = plan_ops.cart_generation()
    picnic.cart_items = {"s200": 1}
    (item,) = (await _needs(client, fresh=True))["items"]
    assert (item["in_cart"], item["missing"]) == (1, 0)
    assert (await _needs(client))["items"][0]["in_cart"] == 1  # and that is what is remembered
    assert plan_ops.cart_generation() == generation  # looking changes nothing for anybody else


CART_CHANGES = [
    ("add_product", "/api/picnic/cart/add", {"picnic_id": "s200", "count": 1}),
    ("remove_product", "/api/picnic/cart/remove", {"picnic_id": "s200", "count": 1}),
    ("clear_cart", "/api/picnic/cart/clear", None),
    ("checkout_start", "/api/picnic/cart/checkout", None),
]


@pytest.mark.parametrize("method, path, body", CART_CHANGES)
@pytest.mark.parametrize("fails", [False, True])
async def test_need_counts_the_cart_as_it_is_after_a_change(
    client: AsyncClient, picnic, method, path, body, fails
):
    dish = await _dish(client, "Bolognese", [SPAGHETTI])
    await _plan(client, dish)
    picnic.cart_items = {"s200": 1}
    assert (await _needs(client))["items"][0]["in_cart"] == 1
    during: list[asyncio.Task] = []

    async def change(*args, **kwargs):
        # Somebody opens the need while Picnic is still at it, then the cart changes.
        during.append(asyncio.create_task(_needs(client)))
        await asyncio.sleep(0.05)
        picnic.cart_items = {"s200": 4}
        if fails:
            raise PicnicAPIError("TIMEOUT", "keine Antwort")
        return {"order_id": "ord-1"}

    setattr(picnic, method, change)
    picnic.cart_items = {"s200": 2}  # another phone, a moment ago
    r = await client.post(path, json=body)
    assert (r.status_code == 200) is not fails, r.text
    # It is not told the cart from before, but waits for its turn at Picnic.
    assert [(await needs)["items"][0]["in_cart"] for needs in during] == [4]
    assert (await _needs(client))["items"][0]["in_cart"] == 4


async def test_need_read_across_a_change_is_not_kept(client: AsyncClient, picnic):
    """The cart was read before the change, the answer came after it."""
    dish = await _dish(client, "Bolognese", [SPAGHETTI])
    await _plan(client, dish)
    picnic.cart_items = {"s200": 1}
    read, adds = picnic.get_cart, []

    async def get_cart():
        cart = await read()
        picnic.get_cart = read
        # Its turn comes between the cart and the open orders.
        adds.append(asyncio.create_task(
            client.post("/api/picnic/cart/add", json={"picnic_id": "s200", "count": 1})))
        await asyncio.sleep(0.05)
        return cart

    picnic.get_cart = get_cart
    assert (await _needs(client))["items"][0]["in_cart"] == 1
    assert [(await add).status_code for add in adds] == [200]
    assert (await _needs(client))["items"][0]["in_cart"] == 2


async def test_to_cart_adds_and_reports_what_picnic_refused(client: AsyncClient, picnic):
    async def add_product(picnic_id: str, count: int = 1):
        if picnic_id == "gone":
            raise PicnicAPIError("UNAVAILABLE", "nicht lieferbar")
        picnic.added_products.append((picnic_id, count))
        return {"ok": True}

    picnic.add_product = add_product
    await _needs(client)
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
    await _needs(client)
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
