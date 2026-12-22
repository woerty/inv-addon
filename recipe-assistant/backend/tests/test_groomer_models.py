"""Groomer data model: the new columns and the log table (migration 015)."""

from datetime import date

from sqlalchemy import select

from app.models.groom import GroomLog
from app.models.inventory import InventoryItem
from app.models.meal_plan import Dish, DishIngredient, MealPlanEntry
from app.models.picnic import PicnicEanLink
from tests.conftest import TestingSessionLocal


async def test_new_columns_have_their_defaults():
    async with TestingSessionLocal() as db:
        dish = Dish(name="Nudeln", ingredients=[DishIngredient(name="Spaghetti")])
        db.add_all([dish, PicnicEanLink(ean="4000000000001", picnic_id=None),
                    InventoryItem(barcode="4000000000001", name="Spaghetti"),
                    GroomLog(kind="equivalent", target="ean:4000000000001", summary="s",
                             before={}, after={"picnic_id": "s1"}, status="applied")])
        await db.commit()
        assert dish.ingredients[0].link_state == "new"
        link = await db.get(PicnicEanLink, "4000000000001")
        assert (link.source, link.equivalent_checked_at) == ("gtin", None)
        log = (await db.execute(select(GroomLog))).scalar_one()
        assert (log.unsure, log.reason, log.after) == (False, "", {"picnic_id": "s1"})


async def test_groomed_at_starts_empty():
    async with TestingSessionLocal() as db:
        db.add_all([InventoryItem(barcode="4000000000002", name="Reis"),
                    MealPlanEntry(day=date(2026, 12, 21), slot="abend", title="Reste")])
        await db.commit()
        item = (await db.execute(select(InventoryItem))).scalar_one()
        entry = (await db.execute(select(MealPlanEntry))).scalar_one()
        assert (item.groomed_at, entry.groomed_at) == (None, None)
