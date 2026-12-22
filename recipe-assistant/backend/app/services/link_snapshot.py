"""The snapshot the ass3 link pushes: inventory, its places, restock rules,
recent history, the cats' food, the next days' meals, what the groomer asks,
Picnic cart and open orders. Only reads; when it is sent is the link's business
(app.services.ass3_link)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.cat import CatFeeding
from app.models.inventory import InventoryItem
from app.models.log import InventoryLog
from app.models.tracked_product import TrackedProduct
from app.services import ass3_essen
from app.services.ass3_essen import berlin_today
from app.services.ass3_pflege import foods_payload
from app.services.ass3_vorrat import places_payload
from app.services.groomer.acts import open_count
from app.services.inventory_ops import logged_quantities, logged_since
from app.services.picnic.catalog import image_urls_by_ean
from app.services.picnic.client import PicnicClientProtocol
from app.services.picnic.ean_links import rule_stock
from app.services.picnic.orders import parse_pending_orders

HISTORY_WINDOW = timedelta(hours=48)
HISTORY_LIMIT = 300


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


async def build_history(db: AsyncSession, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Inventory log of the last 48 h, newest first, at most 300 entries."""
    logged_at, recent = logged_since(db, (now or datetime.now(UTC)) - HISTORY_WINDOW)
    rows = (
        await db.execute(
            select(InventoryLog, logged_at, InventoryItem.name)
            .outerjoin(InventoryItem, InventoryItem.barcode == InventoryLog.barcode)
            .where(recent)
            .order_by(InventoryLog.timestamp.desc(), InventoryLog.id.desc())
            .limit(HISTORY_LIMIT)
        )
    ).all()
    history = []
    for entry, at, current_name in rows:
        before, after = logged_quantities(entry)
        if at.tzinfo is None:
            at = at.replace(tzinfo=UTC)
        history.append(
            {
                "id": entry.id,
                "at": at.astimezone(UTC).isoformat(timespec="seconds"),
                "barcode": entry.barcode,
                # Kept on the entry, so a scanned-out-and-deleted item keeps its name.
                "name": entry.name or current_name,
                "action": entry.action,
                "details": entry.details,
                "quantity_before": before,
                "quantity_after": after,
            }
        )
    return history


CAT_FEED_DAYS = 14


def cat_feed_since() -> datetime:
    """Start of the window ass3 mirrors (``fed_at`` is naive UTC)."""
    return datetime.now(UTC).replace(tzinfo=None) - timedelta(days=CAT_FEED_DAYS)


async def build_cat_feedings(db: AsyncSession) -> list[dict[str, Any]]:
    """Every feeding of the last 14 days, oldest first. ass3 takes the window
    as complete: what is missing here (undone at the terminal) goes there too."""
    rows = (
        await db.execute(
            select(CatFeeding).where(CatFeeding.fed_at >= cat_feed_since()).order_by(CatFeeding.fed_at, CatFeeding.id)
        )
    ).scalars().all()
    return [feeding_row(f) for f in rows]


def feeding_row(f: CatFeeding) -> dict[str, Any]:
    return {
        "id": f.id,
        "food": f.food,
        "amount": f.amount,
        "unit": f.unit,
        "fed_at": f.fed_at.replace(tzinfo=UTC).isoformat(timespec="seconds"),
    }


async def build_snapshot(
    db: AsyncSession, *, today: date | None = None, groomer_enabled: bool = False
) -> dict[str, Any]:
    """Inventory, places, restock rules, recent history, the cats' food and the meals
    from `today` (None: today in Berlin); cart and orders are added by the caller."""
    items = (
        await db.execute(
            select(InventoryItem)
            .options(selectinload(InventoryItem.storage_location))
            .order_by(InventoryItem.name)
        )
    ).scalars().all()
    images = await image_urls_by_ean(db, [i.barcode for i in items])
    rules = (await db.execute(select(TrackedProduct).order_by(TrackedProduct.name))).scalars().all()
    # Counted like the restock check: own barcode plus every EAN stored as
    # linked to the rule's Picnic product (no live lookup). Only a row below 0
    # counts as empty here, while the check takes it off the other packs.
    current = {r.barcode: await rule_stock(db, r) for r in rules}
    return {
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "inventory": [
            {
                "barcode": i.barcode,
                "name": i.name,
                "quantity": max(i.quantity, 0),
                "category": i.category,
                "location": i.storage_location.name if i.storage_location else None,
                "expiration_date": i.expiration_date.isoformat() if i.expiration_date else None,
                # Picnic image wins, like the inventory list in the add-on.
                "image_url": images.get(i.barcode) or i.image_url,
                "pinned": i.is_pinned,
            }
            for i in items
        ],
        "locations": await places_payload(db),
        "rules": [
            {
                "barcode": r.barcode,
                "name": r.name,
                "min_quantity": r.min_quantity,
                # The level a restock fills up to, not an order amount.
                "restock_quantity": r.target_quantity,
                "picnic_id": r.picnic_id,
                "current": current[r.barcode],
            }
            for r in rules
        ],
        "history": await build_history(db),
        "cat_feedings": await build_cat_feedings(db),
        "cat_foods": await foods_payload(db),
        "meals": await ass3_essen.build_meals(
            db, today or berlin_today(), groomer_enabled=groomer_enabled
        ),
        # What of the groomer's work waits for a person.
        "groomer_open": await open_count(db),
    }


async def orders_payload(client: PicnicClientProtocol) -> list[dict[str, Any]]:
    pending = await parse_pending_orders(client)
    return [
        {
            "id": o.delivery_id,
            "status": o.status,
            "slot_start": _iso(o.delivery_time),
            "slot_end": _iso(o.delivery_time_end),
            "items_count": o.total_items,
            "total_cents": o.total_price_cents,
        }
        for o in pending.orders
    ]
