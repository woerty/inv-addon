"""The assistant's tools for the household, the plan's needs, consumption and the cats."""

import json
import logging
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import asyncpg
import pytest
import pytest_asyncio
import requests
from python_picnic_api2.exceptions import PicnicAPIError as LibraryError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncResult

from app.database import Base
from app.models import (
    CatFeeding,
    CatFood,
    Dish,
    DishIngredient,
    InventoryItem,
    InventoryLog,
    MealPlanEntry,
    Person,
    PicnicEanLink,
    PicnicProduct,
    StorageLocation,
    TrackedProduct,
)
from app.models.views import VIEWS
from app.services.assistant import query
from app.services.assistant.args import (
    CatFoodArgs,
    ConsumptionArgs,
    DescribeSchemaArgs,
    NeedsArgs,
    NoArgs,
)
from app.services.assistant.context import ToolContext, ToolError, TurnBudget
from app.services.assistant.limits import MAX_CONSUMPTION_CHARS
from app.services.assistant.household import (
    describe_schema,
    get_cat_food,
    get_consumption,
    get_household,
    get_needs,
)
from app.services.assistant.picnic_reads import (
    UNAVAILABLE_PRICE_CENTS,
    AssistantPicnic,
    PicnicResting,
)
from app.services.assistant.query import json_len, readonly_engine
from app.services.picnic.client import PicnicAPIError, PicnicReauthRequired
from app.services.picnic.pacing import PicnicPacer
from tests.conftest import TEST_DATABASE_URL, TestingSessionLocal
from tests.test_assistant_picnic_tools import Clock, _line
from tests.test_assistant_picnic_tools import Picnic as PicnicShop

#: 13:00 in Berlin, a Monday.
NOW = datetime(2026, 12, 21, 12, 0)
MONDAY = date(2026, 12, 21)
SUNDAY = date(2026, 12, 27)


class Picnic:
    """AssistantPicnic as far as these tools use it."""

    def __init__(self, cart=None, incoming=None, *, orders=(), error: Exception | None = None) -> None:
        self.found, self.orders, self.error = (cart or {}, incoming or {}), list(orders), error
        self.asked = []

    async def quantities(self, budget, db):
        self.asked.append((budget, db))
        if self.error is not None:
            raise self.error
        return self.found

    def cached_orders(self):
        return self.orders


@pytest_asyncio.fixture
async def ro():
    engine = readonly_engine(TEST_DATABASE_URL)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def db():
    async with TestingSessionLocal() as session:
        yield session


@pytest.fixture
def ctx(db, ro) -> ToolContext:
    return ToolContext(
        db=db, thread_id=1, turn_id=1, tool_use_id="toolu_01", picnic=None, readonly=ro,
        budget=TurnBudget(), now=NOW, emit=lambda kind, data: None,
    )


async def _add(db, *rows) -> None:
    db.add_all(rows)
    await db.commit()


async def _error(call) -> str:
    with pytest.raises(ToolError) as raised:
        await call
    return str(raised.value)


# ── The household ────────────────────────────────────────────────────


async def test_household_lists_persons_with_preferences_places_and_cat_foods(ctx, db):
    sam = Person(name="Sam", preferences="vegetarisch")
    await _add(db, sam, Person(name="Chris"), StorageLocation(name="Vorrat"),
               StorageLocation(name="Kühlschrank"),
               CatFood(name="Nassfutter", unit="Beutel", amounts="[0.5, 1]"),
               CatFood(name="Kaputt", unit="g", amounts="viel"))

    household = await get_household(ctx, NoArgs())

    assert household == {
        "persons": [
            {"id": sam.id + 1, "name": "Chris", "preferences": ""},
            {"id": sam.id, "name": "Sam", "preferences": "vegetarisch"},
        ],
        "storage_locations": ["Kühlschrank", "Vorrat"],
        "cat_foods": [
            {"name": "Nassfutter", "unit": "Beutel", "amounts": [0.5, 1]},
            {"name": "Kaputt", "unit": "g", "amounts": []},
        ],
        "picnic_configured": False,
        "today": "2026-12-21",
        "weekday": "Montag",
    }


async def test_household_today_is_the_day_in_berlin(ctx):
    ctx.now, ctx.picnic = datetime(2026, 12, 26, 23, 30), Picnic()
    household = await get_household(ctx, NoArgs())
    assert (household["today"], household["weekday"]) == ("2026-12-27", "Sonntag")
    assert household["picnic_configured"] is True


# ── The views ────────────────────────────────────────────────────────


async def test_describe_schema_reports_counts_dates_and_values(ctx, db):
    await _add(db, *(
        InventoryLog(barcode="1", action=action, timestamp=datetime(2026, 12, day, 9, 0))
        for action, day in [("scan-in", 1), ("scan-out", 5), ("scan-out", 20)]
    ))

    found = await describe_schema(ctx, DescribeSchemaArgs(views=["v_inventory_log", "v_persons"]))

    assert list(found) == ["v_inventory_log", "v_persons"]
    log = found["v_inventory_log"]
    assert log["rows"] == 3
    (first, last) = log["dates"]["logged_at_local"]
    assert (first[:10], last[:10]) == ("2026-12-01", "2026-12-20")
    assert log["values"] == {"action": ["scan-out", "scan-in"]}     # the most frequent first
    assert found["v_persons"] == {"rows": 0, "dates": {}, "values": {}}
    assert ctx.budget.selects == 0


async def test_describe_schema_without_names_covers_every_view(ctx, db):
    await _add(db, *(InventoryItem(barcode=str(i), name="x", category=f"K{i:02}") for i in range(25)))
    found = await describe_schema(ctx, DescribeSchemaArgs())
    assert list(found) == [view.name for view in VIEWS]
    assert not [name for name, described in found.items() if "error" in described]
    assert found["v_inventory"]["values"] == {"category": [f"K{i:02}" for i in range(20)], "location": []}
    assert found["v_meal_plan"]["dates"] == {"day": [None, None]}


async def test_one_unreadable_view_does_not_hide_the_others(ctx, db):
    await db.execute(text("DROP VIEW v_persons"))
    await db.commit()

    found = await describe_schema(
        ctx, DescribeSchemaArgs(views=["v_persons", "v_vorrat", "v_cat_foods"])
    )

    assert found == {
        "v_persons": {"error": "Nicht lesbar: no such table: v_persons"},
        "v_vorrat": {"error": "Diese Sicht gibt es nicht."},
        "v_cat_foods": {"rows": 0, "dates": {}, "values": {}},
    }
    assert await _error(describe_schema(ctx, DescribeSchemaArgs(views=["v_vorrat", "v_persons"]))) == (
        "Keine der Sichten ist lesbar. v_vorrat: Diese Sicht gibt es nicht."
    )


async def test_describe_schema_turns_postgres_errors_into_a_sentence(ctx, monkeypatch):
    async def failing_fetch(self, size=None):
        raise asyncpg.UndefinedTableError('relation "v_persons" does not exist')

    monkeypatch.setattr(AsyncResult, "fetchmany", failing_fetch)
    assert await _error(describe_schema(ctx, DescribeSchemaArgs(views=["v_persons"]))) == (
        'Keine der Sichten ist lesbar. v_persons: Nicht lesbar: relation "v_persons" does not exist'
    )


async def test_describe_schema_asks_a_database_out_of_reach_only_once(ctx):
    tried = []

    async def connect():
        tried.append(1)
        raise TimeoutError

    ctx.readonly = SimpleNamespace(connect=connect)
    assert await _error(describe_schema(ctx, DescribeSchemaArgs())) == query.BUSY
    assert tried == [1]


async def test_describe_schema_keeps_what_it_read_before_the_connection_was_gone(ctx, ro):
    tried = []

    def connect():
        tried.append(1)
        if len(tried) > 1:
            raise TimeoutError
        return ro.connect()

    ctx.readonly = SimpleNamespace(connect=connect)
    found = await describe_schema(
        ctx, DescribeSchemaArgs(views=["v_persons", "v_cat_foods", "v_vorrat", "v_dishes"])
    )
    assert found == {
        "v_persons": {"rows": 0, "dates": {}, "values": {}},
        "v_cat_foods": {"error": query.BUSY},
        "v_vorrat": {"error": "Diese Sicht gibt es nicht."},
        "v_dishes": {"error": query.BUSY},
    }
    assert len(tried) == 2                      # not once more for each view left

    # An unknown name is nothing read.
    assert await _error(describe_schema(ctx, DescribeSchemaArgs(views=["v_vorrat", "v_dishes"]))) == query.BUSY


# ── What the plan needs ──────────────────────────────────────────────


async def _chili(db, *, day: date = MONDAY, packs: float = 3, **entry) -> None:
    """Chili for two on `day`, with three packs of s1, and rice nobody has linked."""
    dish = Dish(name="Chili", servings=2, ingredients=[
        DishIngredient(name="Bohnen", amount="3 Dosen", picnic_id="s1", picnic_name="Kidneybohnen",
                       packs=packs, link_state="unsure"),
        DishIngredient(name="Reis", amount="250 g"),
        DishIngredient(name="Salz", staple=True),
    ])
    await _add(db, dish, MealPlanEntry(day=day, slot="abend", dish=dish, title="Chili", servings=2, **entry))


async def test_needs_without_picnic_still_answers_and_says_so(ctx, db):
    await _chili(db)
    await _add(db, MealPlanEntry(day=SUNDAY, slot="mittag", title="Reste"),
               PicnicProduct(picnic_id="s1", ean="4001", name="Kidneybohnen", unit_quantity="400 g",
                             last_price_cents=89),
               InventoryItem(barcode="4001", name="Bohnen", quantity=1))

    needs = await get_needs(ctx, NeedsArgs(start=MONDAY, end=SUNDAY))

    assert needs == {
        "range": ["2026-12-21", "2026-12-27"],
        "items": [{
            "picnic_id": "s1", "name": "Kidneybohnen", "unit_quantity": "400 g", "packs": 3.0,
            "stock": 1, "in_cart": None, "incoming": None, "missing": 2, "price_cents": 89,
            "available": True, "for": ["Chili"], "unsure": True,
        }],
        "unlinked": [{"name": "Reis", "amount": "250 g", "for": ["Chili"]}],
        "entries_without_dish": 1,
        "note": "Picnic ist im Add-on nicht eingerichtet. Korb und offene Bestellungen sind nicht "
                "abgezogen.",
    }


async def test_needs_subtracts_cart_and_incoming(ctx, db):
    await _chili(db)
    ctx.picnic = Picnic({"s1": 1}, {"s1": 1})

    needs = await get_needs(ctx, NeedsArgs(start=MONDAY, end=SUNDAY))

    (item,) = needs["items"]
    assert (item["in_cart"], item["incoming"], item["missing"]) == (1, 1, 1)
    assert needs["note"] == ""
    assert ctx.picnic.asked == [(ctx.budget, ctx.db)]


@pytest.mark.parametrize(("error", "says"), [
    (ToolError("Budget für Picnic-Abfragen in dieser Antwort aufgebraucht."),
     "Budget für Picnic-Abfragen in dieser Antwort aufgebraucht."),
    (PicnicResting(120), "Picnic macht gerade Pause (noch 2 min), weil eben etwas schiefging."),
    (PicnicReauthRequired("2FA"), "Picnic verlangt eine neue Anmeldung. Bitte auf der Picnic-Seite anmelden."),
    (PicnicAPIError("HTTP_429", "Too many requests"), "Picnic hat abgelehnt: Too many requests."),
    (TimeoutError(), "Picnic hat nicht geantwortet."),
    (requests.ConnectionError("no route"), "Picnic hat nicht geantwortet."),
    (LibraryError("non-JSON response (HTTP 403)"), "Picnic hat nicht geantwortet."),
])
async def test_needs_answer_without_the_cart_when_picnic_fails(ctx, db, caplog, error, says):
    await _chili(db)
    ctx.picnic = Picnic(error=error)
    needs = await get_needs(ctx, NeedsArgs(start=MONDAY, end=SUNDAY))
    (item,) = needs["items"]
    assert (item["in_cart"], item["incoming"], item["missing"]) == (None, None, 3)
    assert needs["note"] == f"{says} Korb und offene Bestellungen sind nicht abgezogen."
    assert not caplog.records                   # an outage is not a mistake of ours


async def test_needs_log_an_error_that_is_not_picnics_and_still_answer(ctx, db, caplog):
    await _chili(db)
    ctx.picnic = Picnic(error=KeyError("items"))
    needs = await get_needs(ctx, NeedsArgs(start=MONDAY, end=SUNDAY))
    assert needs["items"][0]["missing"] == 3
    assert needs["note"] == ("Beim Lesen von Korb und Bestellungen ist ein Fehler im Add-on aufgetreten. "
                             "Korb und offene Bestellungen sind nicht abgezogen.")
    (record,) = [r for r in caplog.records if r.name == "assistant.household"]
    assert record.levelno == logging.ERROR and record.exc_info[0] is KeyError


async def test_needs_count_from_today(ctx, db):
    """What was eaten on days gone by is not needed any more, as on the planner page."""
    await _chili(db, day=MONDAY - timedelta(days=1))
    await _chili(db, packs=1)
    ctx.picnic = Picnic()

    needs = await get_needs(ctx, NeedsArgs(start=MONDAY - timedelta(days=7), end=SUNDAY))
    assert needs["range"] == ["2026-12-21", "2026-12-27"]
    assert needs["items"][0]["packs"] == 1
    assert needs["note"] == "Gerechnet ab heute (21.12.2026): Für vergangene Tage ist nichts mehr zu kaufen."

    ctx.picnic.asked.clear()
    assert await _error(get_needs(ctx, NeedsArgs(start=date(2026, 12, 14), end=date(2026, 12, 20)))) == (
        "Dieser Zeitraum ist vorbei, dafür ist nichts mehr zu kaufen; heute ist der 21.12.2026."
    )
    assert ctx.picnic.asked == []

    ctx.now = datetime(2026, 12, 20, 23, 30)    # 00:30 on the 21st in Berlin
    assert (await get_needs(ctx, NeedsArgs(start=MONDAY, end=SUNDAY)))["note"] == ""
    ctx.now = datetime(2026, 12, 21, 23, 30)
    ctx.picnic = None
    needs = await get_needs(ctx, NeedsArgs(start=MONDAY, end=SUNDAY))
    assert needs["range"][0] == "2026-12-22"
    assert needs["note"] == (
        "Gerechnet ab heute (22.12.2026): Für vergangene Tage ist nichts mehr zu kaufen. "
        "Picnic ist im Add-on nicht eingerichtet. Korb und offene Bestellungen sind nicht abgezogen."
    )


async def test_needs_never_give_the_mark_for_unavailable_as_a_price(ctx, db):
    await _chili(db)
    await _add(db, PicnicProduct(picnic_id="s1", name="Kidneybohnen",
                                 last_price_cents=UNAVAILABLE_PRICE_CENTS))
    (item,) = (await get_needs(ctx, NeedsArgs(start=MONDAY, end=MONDAY)))["items"]
    assert (item["price_cents"], item["available"]) == (None, False)


async def test_needs_count_whole_packs_name_each_dish_once_and_leave_out_proposals(ctx, db):
    await _chili(db, packs=0.6)
    await _chili(db, day=SUNDAY, packs=0.6)
    await _chili(db, day=SUNDAY, packs=5, proposed=True)

    needs = await get_needs(ctx, NeedsArgs(start=MONDAY, end=SUNDAY))
    (item,), (rice,) = needs["items"], needs["unlinked"]
    assert (item["packs"], item["missing"], item["for"]) == (1.2, 2, ["Chili"])
    assert (rice["amount"], rice["for"]) == ("250 g", ["Chili"])

    with_proposal = await get_needs(ctx, NeedsArgs(start=MONDAY, end=SUNDAY, include_proposed=True))
    assert with_proposal["items"][0]["packs"] == 6.2


async def test_needs_refuses_more_than_14_days(ctx):
    ctx.picnic = Picnic()
    assert (await get_needs(ctx, NeedsArgs(start=MONDAY, end=MONDAY + timedelta(days=13))))["items"] == []
    ctx.picnic.asked.clear()
    assert await _error(get_needs(ctx, NeedsArgs(start=MONDAY, end=MONDAY + timedelta(days=14)))) == (
        "Höchstens 14 Tage auf einmal."
    )
    assert await _error(get_needs(ctx, NeedsArgs(start=SUNDAY, end=MONDAY))) == (
        "Der Zeitraum endet, bevor er anfängt."
    )
    assert ctx.picnic.asked == []


# ── Consumption ──────────────────────────────────────────────────────


def _log(action: str, day: date | int, before: int | None = None, after: int | None = None, *,
         barcode: str = "4001", name: str | None = "Hafermilch") -> InventoryLog:
    """An entry of that day in December 2026, at noon."""
    day = date(2026, 12, day) if isinstance(day, int) else day
    return InventoryLog(barcode=barcode, action=action, name=name, quantity_before=before,
                        quantity_after=after, timestamp=datetime(day.year, day.month, day.day, 12))


async def test_consumption_counts_removals_and_purchases(ctx, db):
    fridge = StorageLocation(name="Kühlschrank")
    await _add(
        db,
        InventoryItem(barcode="4001", name="Oatly Hafermilch", quantity=4, storage_location=fridge),
        PicnicEanLink(ean="4001", picnic_id="s1"), PicnicProduct(picnic_id="s1", name="x", last_price_cents=149),
        TrackedProduct(barcode="picnic:s1", picnic_id="s1", name="Hafermilch", min_quantity=2,
                       target_quantity=6),
        _log("scan-in", 3, 0, 1), _log("scan-in", 13, 3, 4),
        _log("scan-out", 5, 4, 3), _log("scan-out", 6, 3, 2), _log("scan-out", 18, 2, 1),
        _log("restock_auto", 18, None, 1), _log("update", 19, 1, 4),
    )

    found = await get_consumption(ctx, ConsumptionArgs())

    assert found == {"days": 42, "note": "", "products": [{
        "barcodes": ["4001"], "name": "Oatly Hafermilch", "picnic_id": "s1",
        "price_cents": 149, "available": True,
        "consumed": 3, "bought": 2, "purchase_dates": ["2026-12-03", "2026-12-13"],
        "avg_days_between_purchases": 10.0,
        "last_consumed": "2026-12-18", "last_bought": "2026-12-13",
        "stock": 4, "location": "Kühlschrank", "rule": {"min": 2, "target": 6},
        "days_left_estimate": 24.0,             # three in the 18 days since the first entry
    }]}


async def test_consumption_is_per_product_not_per_ean(ctx, db):
    """Picnic's own brands change their EAN; the new one may not have been taken from yet."""
    fridge, larder = StorageLocation(name="Kühlschrank"), StorageLocation(name="Vorrat")
    await _add(
        db,
        InventoryItem(barcode="4001", name="Hafermilch alt", quantity=1, storage_location=fridge),
        InventoryItem(barcode="4002", name="Hafermilch neu", quantity=9, storage_location=larder),
        InventoryItem(barcode="4003", name="Reis", quantity=5),
        PicnicEanLink(ean="4001", picnic_id="s1"),
        PicnicProduct(picnic_id="s1", ean="4002", name="Hafermilch"),
        TrackedProduct(barcode="4001", picnic_id="s1", name="Hafermilch", min_quantity=2, target_quantity=6),
        _log("scan-in", date(2026, 10, 1), barcode="4000"), _log("scan-out", 5), _log("scan-out", 12),
        _log("scan-in", 10, barcode="4000", name="Hafermilch ganz alt"),
        PicnicEanLink(ean="4000", picnic_id="s1"),
    )

    (product,) = (await get_consumption(ctx, ConsumptionArgs()))["products"]

    assert product["barcodes"] == ["4002", "4001", "4000"]          # the one with the most stock first
    assert (product["name"], product["location"]) == ("Hafermilch neu", "Vorrat")
    assert (product["picnic_id"], product["rule"]) == ("s1", {"min": 2, "target": 6})
    assert (product["consumed"], product["bought"], product["stock"]) == (2, 1, 10)
    assert product["days_left_estimate"] == 210

    await _chili(db)
    (need,) = (await get_needs(ctx, NeedsArgs(start=MONDAY, end=SUNDAY)))["items"]
    assert need["stock"] == product["stock"]


async def test_consumption_counts_packs_and_old_entries_without_quantities(ctx, db):
    await _add(db, _log("remove", 5, 6, 4), _log("remove", 6), _log("add", 7), _log("add", 7, 4, 7))
    (product,) = (await get_consumption(ctx, ConsumptionArgs()))["products"]
    assert (product["consumed"], product["bought"]) == (3, 4)
    assert product["purchase_dates"] == ["2026-12-07"]
    assert product["avg_days_between_purchases"] is None


async def test_entries_from_before_the_log_had_quantities_say_them_in_words(ctx, db):
    """As the dashboard and the apps read them: inventory_ops.logged_quantities."""
    def old(action: str, day: int, details: str) -> InventoryLog:
        entry = _log(action, day)
        entry.details = details
        return entry
    await _add(db, old("remove", 5, "quantity: 6 → 3"), old("scan-out", 6, "removed last item"),
               old("add", 7, "quantity: 0 → 4"), old("scan-in", 8, "qty → 5"),
               old("delete", 9, "quantity: 5 → 0"))
    (product,) = (await get_consumption(ctx, ConsumptionArgs()))["products"]
    assert (product["consumed"], product["bought"]) == (3 + 1, 4 + 1)


async def test_a_barcode_is_the_product_its_link_says(ctx, db):
    """The catalog may still have it at another one (ean_links.stored_picnic_id)."""
    await _add(
        db,
        InventoryItem(barcode="4001", name="Butter", quantity=2, category="Tierbedarf"),
        PicnicProduct(picnic_id="s1", ean="4001", name="Milch", last_price_cents=109),
        PicnicProduct(picnic_id="s2", name="Butter", last_price_cents=219, unit_quantity="250 g"),
        PicnicEanLink(ean="4001", picnic_id="s2", source="paired"),
        TrackedProduct(barcode="4009", picnic_id="s2", name="Butter", min_quantity=1, target_quantity=3),
        TrackedProduct(barcode="4008", picnic_id="s1", name="Milch", min_quantity=7, target_quantity=8),
        _log("scan-out", 5, 3, 2),
    )
    (product,) = (await get_consumption(ctx, ConsumptionArgs()))["products"]
    assert (product["picnic_id"], product["price_cents"]) == ("s2", 219)
    assert product["rule"] == {"min": 1, "target": 3}

    (food,) = (await get_cat_food(ctx, CatFoodArgs()))["stock_candidates"]
    assert (food["picnic_id"], food["unit_quantity"], food["price_cents"]) == ("s2", "250 g", 219)

    await _chili(db)            # three packs of s1
    (need,) = (await get_needs(ctx, NeedsArgs(start=MONDAY, end=SUNDAY)))["items"]
    assert (need["picnic_id"], need["stock"]) == ("s1", 0)


async def test_the_last_piece_counts_as_consumed_a_clean_up_does_not(ctx, db):
    """The minus button logs the last piece as "delete"."""
    await _add(db, _log("remove", 5, 2, 1), _log("delete", 8, 1, 0),
               _log("delete", 9, 5, 0), _log("delete", 10),
               _log("delete", 9, 3, 0, barcode="4002", name="Nudeln"))
    (product,) = (await get_consumption(ctx, ConsumptionArgs()))["products"]
    assert (product["name"], product["consumed"], product["last_consumed"]) == (
        "Hafermilch", 2, "2026-12-08",
    )
    assert (product["barcodes"], product["stock"], product["location"], product["picnic_id"],
            product["rule"]) == (["4001"], 0, None, None, None)
    assert product["days_left_estimate"] == 0


async def test_consumption_estimates_days_left(ctx, db):
    await _add(
        db,
        InventoryItem(barcode="4001", name="Hafermilch", quantity=5),
        InventoryItem(barcode="4002", name="Reis", quantity=5),
        *(_log("scan-out", day) for day in range(15, 19)), _log("scan-out", 1),
        _log("scan-in", 15, barcode="4002", name="Reis"),
    )
    found = await get_consumption(ctx, ConsumptionArgs(days=14))
    assert [(p["name"], p["consumed"], p["days_left_estimate"]) for p in found["products"]] == [
        ("Hafermilch", 4, 17.5), ("Reis", 0, None),                # what is before the 14 days is not counted
    ]
    assert found["note"] == ""


TOO_SHORT = "days_left_estimate fehlt, wo weniger als 7 Tage zu sehen sind: zu kurz für eine Schätzung."


@pytest.mark.parametrize(("first", "days", "left"), [
    (17, 42, None), (15, 42, None), (14, 42, 7.0), (1, 42, 20.0), (1, 14, 14.0), (1, 6, None),
])
async def test_days_left_of_a_new_product_count_from_its_first_entry(ctx, db, first, days, left):
    """Four packs in four days are not four packs in six weeks."""
    await _add(db, InventoryItem(barcode="4001", name="Hafermilch", quantity=4),
               _log("create-custom", first, 0, 8), *(_log("scan-out", day) for day in range(17, 21)))
    found = await get_consumption(ctx, ConsumptionArgs(days=days))
    assert found["products"][0]["days_left_estimate"] == left
    assert found["note"] == (TOO_SHORT if left is None else "")


async def test_consumption_never_reports_less_than_nothing(ctx, db):
    """Scanning out at 0 with a rule leaves -1 in the inventory."""
    await _add(db, InventoryItem(barcode="4001", name="Hafermilch", quantity=-1, category="Tierbedarf"),
               InventoryItem(barcode="4002", name="Hafermilch neu", quantity=2),
               PicnicEanLink(ean="4001", picnic_id="s1"), PicnicEanLink(ean="4002", picnic_id="s1"),
               InventoryItem(barcode="4003", name="Reis", quantity=-1),
               _log("scan-out", 5, 0, -1), _log("scan-out", 6, 0, -1, barcode="4003", name="Reis"))
    found = await get_consumption(ctx, ConsumptionArgs())
    assert [(p["stock"], p["days_left_estimate"]) for p in found["products"]] == [(2, 32.0), (0, 0.0)]
    (candidate,) = (await get_cat_food(ctx, CatFoodArgs()))["stock_candidates"]
    assert candidate["quantity"] == 0


async def test_consumption_says_what_a_product_last_cost_and_whether_there_is_any(ctx, db):
    await _add(
        db, *(_log("scan-out", 18, 2, 1, barcode=barcode, name=barcode) for barcode in "abcde"),
        *(PicnicEanLink(ean=barcode, picnic_id=f"s-{barcode}") for barcode in "abcd"),
        *(PicnicProduct(picnic_id=f"s-{barcode}", name=barcode, last_price_cents=price)
          for barcode, price in (("a", 109), ("b", UNAVAILABLE_PRICE_CENTS), ("c", None))),
    )
    found = await get_consumption(ctx, ConsumptionArgs())
    assert [(p["name"], p["price_cents"], p["available"]) for p in found["products"]] == [
        ("a", 109, True), ("b", None, False), ("c", None, True),
        ("d", None, None), ("e", None, None),               # not in the catalog: nobody knows
    ]


async def test_consumption_filters_by_product(ctx, db):
    await _add(db, InventoryItem(barcode="4002", name="Oatly Barista", quantity=1),
               _log("scan-out", 5), _log("scan-out", 6, barcode="4002", name="Hafermilch Barista"),
               _log("scan-out", 7, barcode="4003", name="Reis"), _log("scan-out", 8, barcode="4004", name=None))

    async def names(product):
        found = await get_consumption(ctx, ConsumptionArgs(product=product))
        return sorted(p["name"] for p in found["products"])

    assert await names("hafERmilch") == ["Hafermilch", "Oatly Barista"]     # also under its name then
    assert await names("barista") == ["Oatly Barista"]
    assert await names(None) == ["4004", "Hafermilch", "Oatly Barista", "Reis"]


async def test_consumption_tells_a_product_that_did_not_move_from_an_unknown_one(ctx, db):
    await _add(db, InventoryItem(barcode="4001", name="Linsen", quantity=3, storage_location=StorageLocation(name="Vorrat")),
               _log("scan-in", date(2026, 9, 1), name="Linsen"),
               _log("delete", 10, 3, 0, barcode="4002", name="Quark"))         # tidied away

    assert (await get_consumption(ctx, ConsumptionArgs()))["products"] == []
    found = await get_consumption(ctx, ConsumptionArgs(product="linsen"))
    assert found == {"days": 42, "note": "", "products": [{
        "barcodes": ["4001"], "name": "Linsen", "picnic_id": None, "price_cents": None, "available": None,
        "consumed": 0, "bought": 0,
        "purchase_dates": [], "avg_days_between_purchases": None, "last_consumed": None,
        "last_bought": None, "stock": 3, "location": "Vorrat", "rule": None, "days_left_estimate": None,
    }]}
    assert await get_consumption(ctx, ConsumptionArgs(product="Quark")) == {
        "days": 42, "products": [],
        "note": "Kein Artikel mit „Quark“ im Namen: weder im Bestand noch im Zeitraum gekauft oder verbraucht.",
    }


async def test_consumption_gives_the_80_most_active_and_says_so(ctx, db):
    await _add(db, _log("scan-out", 5, 9, 4, barcode="z", name="Zwieback"),
               *(_log("scan-out", 5, barcode=f"{i:03}", name=f"A{i:03}") for i in range(81)))
    found = await get_consumption(ctx, ConsumptionArgs())
    names = [product["name"] for product in found["products"]]
    assert names[0] == "Zwieback"
    assert names[1:] == [f"A{i:03}" for i in range(len(names) - 1)]
    assert len(names) <= 80
    assert found["note"] == (
        f"Nur die {len(names)} Artikel mit den meisten Bewegungen, {82 - len(names)} weitere fehlen hier; "
        "mit product nach einem bestimmten fragen."
    )


async def test_consumption_fits_into_one_result(ctx, db):
    await _add(db, *(
        _log("add", day, barcode=str(i), name=f"Artikel {i:02} " + "ü" * 100)
        for i in range(60) for day in range(1, 21)
    ))
    found = await get_consumption(ctx, ConsumptionArgs())

    assert json_len(found) <= MAX_CONSUMPTION_CHARS == 20_000
    listed = len(found["products"])
    assert 30 < listed < 60 and f"{60 - listed} weitere fehlen hier" in found["note"]
    assert json_len(found) + json_len(found["products"][-1]) > MAX_CONSUMPTION_CHARS
    # Only the last eight days, but the average over all of them.
    product = found["products"][0]
    assert product["purchase_dates"] == [f"2026-12-{day}" for day in range(13, 21)]
    assert (product["bought"], product["avg_days_between_purchases"]) == (20, 1.0)


# ── The cats ─────────────────────────────────────────────────────────


def _fed(fed_at: str, amount: float = 1, food: str = "Felix", unit: str = "Beutel") -> CatFeeding:
    return CatFeeding(food=food, amount=amount, unit=unit, fed_at=datetime.fromisoformat(fed_at))


async def test_cat_food_counts_berlin_days(ctx, db):
    await _add(db, _fed("2026-12-20 23:30"))                        # 00:30 on the 21st
    assert (await get_cat_food(ctx, CatFoodArgs()))["foods"] == [{
        "name": "Felix", "unit": "Beutel", "per_day": 1.0, "today": 1.0,
        "last_fed_local": "2026-12-21T00:30+01:00",
    }]

    await _add(db, _fed("2026-12-20 22:30", 2.5))                   # 23:30 on the 20th
    (felix,) = (await get_cat_food(ctx, CatFoodArgs()))["foods"]
    assert (felix["per_day"], felix["today"]) == (1.75, 1.0)


async def test_cat_food_averages_over_the_window_or_since_the_first_feeding(ctx, db):
    await _add(
        db,
        *(_fed(f"2026-12-{day:02} {time}") for day in range(1, 22) for time in ("06:00", "11:00", "18:00")
          if (day, time) != (21, "18:00")),
        *(_fed(f"2026-12-{day} 07:00", 40, "Trockenfutter", "g") for day in (18, 20)),
        _fed("2026-11-01 07:00", 1, "Leckerli", "Stück"),
    )
    found = await get_cat_food(ctx, CatFoodArgs(days=14))
    assert found["estimate"] is True
    assert [(f["name"], f["unit"], f["per_day"], f["today"]) for f in found["foods"]] == [
        ("Felix", "Beutel", 3.0, 2.0), ("Trockenfutter", "g", 20.0, 0),
    ]


async def test_cat_food_finds_stock_by_category_or_similar_name(ctx, db):
    await _add(
        db, _fed("2026-12-21 06:00"), CatFood(name="Nassfutter", unit="Beutel"),
        InventoryItem(barcode="1", name="FELIX So gut wie es aussieht", quantity=2, category="Unbekannt"),
        InventoryItem(barcode="2", name="Katzenstreu", quantity=0, category="Tierbedarf"),
        InventoryItem(barcode="3", name="Vollmilch", quantity=3),
        # Much like "Nassfutter", but somebody knows what they are.
        InventoryItem(barcode="4", name="Butter", quantity=1, category="Milchprodukte & Eier"),
        InventoryItem(barcode="5", name="Erdnussbutter crunchy", quantity=1, category="Frühstück & Aufstriche"),
        PicnicEanLink(ean="1", picnic_id="s1"),
        PicnicProduct(picnic_id="s1", name="Felix Gelee", unit_quantity="12 x 85 g", last_price_cents=749),
    )
    async def in_stock() -> list[dict]:
        return (await get_cat_food(ctx, CatFoodArgs()))["stock_candidates"]
    litter = {"barcode": "2", "picnic_id": None, "name": "Katzenstreu", "quantity": 0, "unit_quantity": None,
              "price_cents": None, "available": None, "category": "Tierbedarf"}
    felix = {"barcode": "1", "picnic_id": "s1", "name": "FELIX So gut wie es aussieht", "quantity": 2,
             "unit_quantity": "12 x 85 g", "price_cents": 749, "available": True, "category": "Unbekannt"}
    assert await in_stock() == [litter, felix]

    (await db.get_one(PicnicProduct, "s1")).last_price_cents = UNAVAILABLE_PRICE_CENTS
    await db.commit()
    assert await in_stock() == [litter, felix | {"price_cents": None, "available": False}]


async def test_cat_food_finds_what_is_on_its_way_in_the_kept_orders(ctx, db):
    def line(picnic_id, name, quantity):
        return {"picnic_id": picnic_id, "name": name, "quantity": quantity}

    await _add(db, _fed("2026-12-21 06:00"),
               InventoryItem(barcode="1", name="Animonda Carny", quantity=1, category="Tierbedarf"),
               PicnicEanLink(ean="1", picnic_id="s1"))
    ctx.picnic = Picnic(orders=[{
        "slot_start": "2026-12-23T18:00+01:00", "slot_end": "2026-12-23T20:00+01:00",
        "items": [line("s1", "Rind pur", 1), line("s2", "Felix Gelee 12 x 85 g", 2), line("s3", "Reis", 1)],
    }])

    found = await get_cat_food(ctx, CatFoodArgs())
    window = ["2026-12-23T18:00+01:00", "2026-12-23T20:00+01:00"]
    assert found["incoming_candidates"] == [
        {"name": "Rind pur", "quantity": 1, "delivery_window": window},
        {"name": "Felix Gelee 12 x 85 g", "quantity": 2, "delivery_window": window},
    ]
    assert found["note"] == ""
    assert ctx.picnic.asked == []

    # Nothing kept is not the same as nothing on its way.
    ctx.picnic = Picnic()
    found = await get_cat_food(ctx, CatFoodArgs())
    assert found["incoming_candidates"] == []
    assert found["note"] == (
        "Ob etwas unterwegs ist, ist hier gerade nicht bekannt; get_orders fragt Picnic."
    )


@pytest.mark.parametrize(("name", "passes"), [
    ("Felix Katzenfutter nass", True),
    ("Whiskas Trockenfutter Huhn", True),
    ("Animonda Katzennassfutter", True),
    ("Perfect Fit Cat Adult 1+", True),
    ("Sheba Fresh & Fine", True),
    ("Butter", False),
    ("Erdnussbutter crunchy", False),
    ("Trockenhefe", False),
    ("Trockenfrüchte Mix", False),
    ("Ananassaft", False),
    ("Delicate Catering Teller", False),
    ("Reis", False),
])
async def test_order_lines_are_cat_food_by_a_whole_word(ctx, db, name, passes):
    await _add(db, _fed("2026-12-21 06:00", food="Nassfutter"), CatFood(name="Trockenfutter", unit="g"),
               CatFood(name="Sheba", unit="Beutel"), CatFood(name="Nass", unit="Beutel"),
               CatFood(name="85 g", unit=""))
    ctx.picnic = Picnic(orders=[{"slot_start": None, "slot_end": None, "items": [
        {"picnic_id": "s1", "name": name, "quantity": 1},
    ]}])
    found = (await get_cat_food(ctx, CatFoodArgs()))["incoming_candidates"]
    assert [line["name"] for line in found] == ([name] if passes else [])


async def test_the_category_of_the_article_decides_about_its_order_line(ctx, db):
    await _add(db, _fed("2026-12-21 06:00"),
               *(InventoryItem(barcode=str(i), name="x", quantity=0, category=category)
                 for i, category in enumerate(["Tierbedarf", "Süßes & Snacks", "Unbekannt"])),
               *(PicnicEanLink(ean=str(i), picnic_id=f"s{i}") for i in range(3)))
    ctx.picnic = Picnic(orders=[{"slot_start": None, "slot_end": None, "items": [
        {"picnic_id": "s0", "name": "Rind pur", "quantity": 1},
        {"picnic_id": "s1", "name": "Katzenzungen", "quantity": 1},     # chocolate
        {"picnic_id": "s2", "name": "Felix Gelee", "quantity": 1},
        {"picnic_id": "s2", "name": "Rind pur", "quantity": 1},
    ]}])
    found = (await get_cat_food(ctx, CatFoodArgs()))["incoming_candidates"]
    assert [line["name"] for line in found] == ["Rind pur", "Felix Gelee"]


# ── All of them ──────────────────────────────────────────────────────


async def test_needs_and_cat_food_fit_the_real_way_to_picnic(ctx, db):
    shop, clock = PicnicShop(), Clock()
    shop.cart_items = {"s1": 1}
    shop.deliver("open", "CURRENT", "2026-12-23T18:00:00+01:00",
                 lines=[_line("s1", "Kidneybohnen", 1, 89), _line("s2", "Felix Gelee", 2, 998)])
    ctx.picnic = AssistantPicnic(shop, pacer=PicnicPacer(clock=clock, sleep=clock.sleep), clock=clock)
    await _chili(db)
    await _add(db, _fed("2026-12-21 06:00"))

    (item,) = (await get_needs(ctx, NeedsArgs(start=MONDAY, end=SUNDAY)))["items"]
    assert (item["in_cart"], item["incoming"], item["missing"]) == (1, 1, 1)
    asked = list(shop.calls)
    assert (await get_cat_food(ctx, CatFoodArgs()))["incoming_candidates"] == [{
        "name": "Felix Gelee", "quantity": 2,
        "delivery_window": ["2026-12-23T18:00+01:00", "2026-12-23T20:00+01:00"],
    }]
    assert shop.calls == asked == ["cart", "deliveries", "delivery open"]


async def test_read_tools_change_no_household_table(ctx, db):
    async def everything() -> dict[str, list]:
        async with TestingSessionLocal() as other:
            return {
                table.name: sorted(map(repr, (await other.execute(select(table))).all()))
                for table in Base.metadata.sorted_tables
            }

    await _chili(db)
    await _add(db, _fed("2026-12-21 06:00"), CatFood(name="Felix", unit="Beutel"), Person(name="Sam"),
               InventoryItem(barcode="4001", name="Hafermilch", quantity=0), _log("scan-out", 20, 1, 0),
               PicnicEanLink(ean="4001", picnic_id="s1"),
               PicnicProduct(picnic_id="s1", name="Hafermilch", last_price_cents=199),
               TrackedProduct(barcode="4001", picnic_id="s1", name="Hafermilch", min_quantity=1,
                              target_quantity=2))
    ctx.picnic = Picnic({"s1": 1}, {})
    before = await everything()
    assert len([name for name, rows in before.items() if rows]) >= 10

    for call in (
        get_household(ctx, NoArgs()),
        describe_schema(ctx, DescribeSchemaArgs()),
        get_needs(ctx, NeedsArgs(start=MONDAY, end=SUNDAY)),
        get_consumption(ctx, ConsumptionArgs()),
        get_cat_food(ctx, CatFoodArgs()),
    ):
        json.dumps(await call)                  # every result can go to Claude as it is
    await db.commit()                           # nor is anything left to be written

    assert await everything() == before
