"""What the assistant keeps of Picnic in the database: completed deliveries for
good, and the products it has seen in the catalog cache. Also where the
household keeps a product. Nothing here asks Picnic.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.inventory import InventoryItem, StorageLocation
from app.models.picnic import PicnicDelivery, PicnicDeliveryLine
from app.services.meal_plan import picnic_id_by_barcode
from app.services.picnic.catalog import PicnicProductData, get_product, upsert_product
from app.services.picnic.import_flow import (
    _delivery_total_cents,
    _flatten_delivery_items,
    _parse_delivery_time,
)
from app.services.picnic.orders import delivery_times

# --- Reading a delivery as Picnic sends it ---


@dataclass
class DeliveryLine:
    """One product of a delivery, with the fields of PicnicDeliveryLine."""

    picnic_id: str
    name: str
    unit_quantity: str | None
    image_id: str | None
    quantity: int
    #: The regular price of one piece.
    price_cents: int | None
    #: What the pieces cost together, discount included.
    line_total_cents: int | None


def delivery_lines(detail: dict) -> list[DeliveryLine]:
    """The products of a delivery. Picnic sends some as one line per piece: those are added up."""
    lines: dict[str, DeliveryLine] = {}
    for item in _flatten_delivery_items(detail):
        line = lines.get(item["picnic_id"])
        if line is None:
            lines[item["picnic_id"]] = DeliveryLine(
                picnic_id=item["picnic_id"], name=item["name"], unit_quantity=item["unit_quantity"],
                image_id=item["image_id"], quantity=item["quantity"], price_cents=item["price_cents"],
                line_total_cents=item["line_total_cents"],
            )
            continue
        line.quantity += item["quantity"]
        if line.line_total_cents is not None and item["line_total_cents"] is not None:
            line.line_total_cents += item["line_total_cents"]
        else:
            line.line_total_cents = None
    return list(lines.values())


def delivery_total_cents(detail: dict, lines: list[DeliveryLine]) -> int | None:
    """Picnic's own total, else what the lines cost as far as known."""
    total = _delivery_total_cents(detail)
    costs = [line.line_total_cents for line in lines if line.line_total_cents is not None]
    return sum(costs) if total is None and costs else total


def delivery_id_of(delivery: dict) -> str | None:
    return delivery.get("delivery_id") or delivery.get("id")


def is_completed(delivery: dict) -> bool:
    return (delivery.get("status") or "").upper() == "COMPLETED"


def aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _naive_utc(value: datetime | None) -> datetime | None:
    return aware(value).astimezone(UTC).replace(tzinfo=None) if value else None


# --- Writing ---


async def save[T](db: AsyncSession, work: Callable[[], Awaitable[T]]) -> T:
    """Do `work`, which adds rows that are missing, and commit.

    Once more if another answer or the groomer added one of them between the
    look and the insert: then `work` finds it.
    """
    try:
        async with db.begin_nested():
            done = await work()
    except IntegrityError:
        async with db.begin_nested():
            done = await work()
    await db.commit()
    return done


async def add_to_catalog(db: AsyncSession, products: Iterable[Any], *,
                         prices_are_current: bool = False) -> None:
    """Add products the catalog cache does not know yet: propose_cart takes only what is in there.

    Of the known ones only the price changes, and only if `prices_are_current`
    (the cart; an order or an old delivery knows no better). Written one by one
    in the order of their ids, so that two answers at once cannot block each
    other.
    """
    by_id = {product.picnic_id: product for product in products if product.picnic_id}
    for picnic_id, product in sorted(by_id.items()):
        known = await get_product(db, picnic_id)
        if known is None:
            await upsert_product(db, PicnicProductData(
                picnic_id=picnic_id, ean=None, name=product.name, unit_quantity=product.unit_quantity,
                image_id=product.image_id, last_price_cents=product.price_cents,
            ))
        elif prices_are_current and product.price_cents is not None:
            known.last_price_cents = product.price_cents
            await db.flush()


async def archive_delivery(db: AsyncSession, detail: dict) -> PicnicDelivery:
    """Keep a delivery, and its products in the catalog cache; an archived one
    stays as it is. For a detail that says COMPLETED only: what is kept here is
    never asked for again. The caller commits."""
    delivery_id = delivery_id_of(detail)
    if (kept := await db.get(PicnicDelivery, delivery_id)) is not None:
        return kept
    lines = delivery_lines(detail)
    await add_to_catalog(db, lines)
    kept = PicnicDelivery(
        delivery_id=delivery_id,
        status=detail["status"],
        delivered_at=_naive_utc(_parse_delivery_time(detail)),
        window_end=_naive_utc(delivery_times(detail, {})["slot_end"]),
        total_price_cents=delivery_total_cents(detail, lines),
        lines=[
            PicnicDeliveryLine(
                position=position, picnic_id=line.picnic_id, name=line.name,
                unit_quantity=line.unit_quantity, quantity=line.quantity,
                price_cents=line.price_cents, line_total_cents=line.line_total_cents,
            )
            for position, line in enumerate(lines)
        ],
    )
    db.add(kept)
    await db.flush()
    return kept


# --- Places ---


async def places_by_picnic_id(db: AsyncSession, picnic_ids: Iterable[str]) -> dict[str, str]:
    """Where the household keeps each product: the storage location most of its
    inventory rows have (also used up ones), a tie by name. Products that never
    had a place are missing.
    """
    owner = await picnic_id_by_barcode(db, picnic_ids)
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    rows = await db.execute(
        select(InventoryItem.barcode, StorageLocation.name)
        .join(StorageLocation, InventoryItem.storage_location_id == StorageLocation.id)
        .where(InventoryItem.barcode.in_(owner))
    )
    for barcode, place in rows:
        counts[owner[barcode]][place] += 1
    return {
        picnic_id: min(places, key=lambda place: (-places[place], place))
        for picnic_id, places in counts.items()
    }
