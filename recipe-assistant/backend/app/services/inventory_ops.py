"""Inventory bookings and other changes shared by the HTTP routes and the ass3 link.

The scanner and the apps must take the same path in both directions (an item
keeps its place, zombie rows for tracked products, restock check, log entry),
so the logic lives here instead of in the router.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime

from sqlalchemy import ColumnElement, DateTime, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.inventory import InventoryItem, StorageLocation
from app.models.log import InventoryLog
from app.services.custom_products import is_custom_barcode, make_custom_barcode
from app.services.picnic.ean_links import rule_for_barcode


class UnknownCustomProduct(LookupError):
    """An EIGEN- code without a row: own products are made by hand, not by a scan."""


class LocationNotFound(LookupError):
    """There is no storage location with this id."""


async def item_for_update(db: AsyncSession, barcode: str) -> InventoryItem | None:
    """The row of `barcode` with its place, as it is now and locked until the
    commit (on Postgres). Whoever reads a quantity to write another one takes
    it from here: scanner, page and apps book at the same time."""
    items = await items_for_update(db, InventoryItem.barcode == barcode)
    return items[0] if items else None


async def items_for_update(db: AsyncSession, which: ColumnElement[bool]) -> list[InventoryItem]:
    """Several rows as item_for_update reads one, by barcode. Whoever changes
    several takes them all at once from here: always in the same order, no two
    can wait for each other."""
    rows = await db.execute(
        select(InventoryItem)
        .options(selectinload(InventoryItem.storage_location))
        .where(which)
        .order_by(InventoryItem.barcode)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return list(rows.scalars())


async def place_to_use(db: AsyncSession, location_id: int) -> StorageLocation:
    """The place, for an item about to be put there: on Postgres nobody can
    remove it before the commit. LocationNotFound when it is gone already."""
    place = await db.get(
        StorageLocation, location_id,
        populate_existing=True, with_for_update={"read": True, "key_share": True},
    )
    if place is None:
        raise LocationNotFound(location_id)
    return place


async def lock_places(db: AsyncSession) -> None:
    """From here to the commit nobody else makes, renames or removes a place.
    "keller" next to "Keller" is no duplicate to the database, so whoever looks
    for one has to keep the others out. Reading places and booking items go on.
    Rows of items that are to be locked as well come first, as in a booking."""
    if db.bind.dialect.name == "postgresql":  # SQLite has one writer at a time
        await db.execute(text("LOCK TABLE storage_locations IN SHARE ROW EXCLUSIVE MODE"))


async def log_action(
    db: AsyncSession,
    barcode: str,
    action: str,
    details: str | None = None,
    *,
    name: str | None = None,
    before: int | None = None,
    after: int | None = None,
) -> None:
    """Log an inventory event. `before`/`after` are the item's quantity
    around it, when the event changes it (0 before = new, 0 after = gone)."""
    db.add(
        InventoryLog(
            barcode=barcode,
            action=action,
            details=details,
            name=name,
            quantity_before=before,
            quantity_after=after,
        )
    )


# How `details` says the quantity; lines from before migration 012, which gave
# the log its columns, say it nowhere else. (The first version's "quantity set
# to 0" was never read, and old statistics stay as they are.) Lines about
# something else (a name, a place, "expiration_date: — → 2026-12-27") must not
# match: always the whole text.
_QUANTITY_DETAILS = (
    (re.compile(r"quantity: (-?\d+) → (-?\d+)"), 1, 2),  # add, remove, scan-out, update, delete
    (re.compile(r"qty → (-?\d+)"), None, 1),  # scan-in
    (re.compile(r"qty→(-?\d+), (?:cart delta|list qty)=\d+"), None, 1),  # restock_auto: stock at the time
)
_FIXED_DETAILS = {"removed last item": (None, 0), "new item": (0, 1)}


def quantities_from_details(details: str | None) -> tuple[int | None, int | None]:
    """(before, after) from a log entry's details; None where it doesn't say."""
    if not details:
        return None, None
    if details in _FIXED_DETAILS:
        return _FIXED_DETAILS[details]
    for pattern, before, after in _QUANTITY_DETAILS:
        match = pattern.fullmatch(details)
        if match:
            return (int(match.group(before)) if before else None), int(match.group(after))
    return None, None


def logged_quantities(entry: InventoryLog) -> tuple[int | None, int | None]:
    """(before, after) of a log entry, None where it doesn't say. Whoever wants
    a quantity from the log asks here and never reads `details` for it."""
    if entry.quantity_before is None and entry.quantity_after is None:
        return quantities_from_details(entry.details)
    return entry.quantity_before, entry.quantity_after


def logged_at(db: AsyncSession) -> ColumnElement[datetime]:
    """The moment of an inventory_log entry, for a query: with its zone on
    Postgres, naive UTC on SQLite. `utc_text` writes both the same way.

    inventory_log.timestamp is a naive DateTime filled by the database's
    now(), so which zone it is in depends on the database:
    - Postgres (the add-on) stores now() into a timestamp-without-time-zone
      column as local time of the session TimeZone. asyncpg doesn't set one,
      so it is the server's `timezone` from postgresql.conf, which initdb
      (run.sh, first start) took from the container's TZ -- the Supervisor
      sets that to Home Assistant's zone, e.g. Europe/Berlin; without TZ it
      would be /etc/localtime (UTC in the image). Checked on Postgres 16:
      TZ=Europe/Berlin initdb, insert at 19:08 UTC stores 21:08. So the
      database converts back with its own setting rather than us guessing:
      timezone(current_setting('TimeZone'), timestamp).
    - SQLite (dev, tests) fills it with CURRENT_TIMESTAMP, which is UTC.
    """
    if db.bind.dialect.name == "postgresql":
        return func.timezone(
            func.current_setting("TimeZone"), InventoryLog.timestamp, type_=DateTime(timezone=True)
        )
    return InventoryLog.timestamp


def logged_since(db: AsyncSession, cutoff: datetime) -> tuple[ColumnElement[datetime], ColumnElement[bool]]:
    """(`logged_at`, whether that is after the aware `cutoff`), for a query."""
    at = logged_at(db)
    if db.bind.dialect.name != "postgresql":
        cutoff = cutoff.astimezone(UTC).replace(tzinfo=None)
    return at, at >= cutoff


def utc_text(at: datetime) -> str:
    """A moment from `logged_at` as ISO 8601 in UTC, with the offset."""
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return at.astimezone(UTC).isoformat(timespec="seconds")


async def apply_decrement(
    db: AsyncSession,
    item: InventoryItem,
    new_quantity: int,
    *,
    action: str,
    log_details: str,
    keep: bool = False,
) -> bool:
    """Apply a quantity decrement plus tracking-aware rules, to an `item` read
    with item_for_update.

    - Sets item.quantity = new_quantity.
    - If new_quantity == 0 and the product has a TrackedProduct rule (on
      this barcode or on another EAN of the same Picnic product), the row
      is kept (zombie); otherwise it is deleted. keep=True keeps it always:
      a person who sets an amount to 0 has not asked to delete the article.
    - Writes an InventoryLog entry with the given action and details.

    Returns True if the inventory row was deleted, False if it was kept.
    Caller must still commit the transaction, and only then have the rule
    checked (RestockQueue.note): the row is locked until the commit, and
    reading the cart can take longer than the scanner waits.
    """
    old_quantity = item.quantity

    if (
        new_quantity <= 0
        and not keep
        and not is_custom_barcode(item.barcode)
        and await rule_for_barcode(db, item.barcode) is None
    ):
        await log_action(
            db, item.barcode, action, log_details, name=item.name, before=old_quantity, after=0
        )
        await db.delete(item)
        return True

    item.quantity = new_quantity
    await log_action(
        db, item.barcode, action, log_details,
        name=item.name, before=old_quantity, after=new_quantity,
    )
    return False


@dataclass(frozen=True)
class ScanOutResult:
    barcode: str
    name: str
    remaining_quantity: int
    deleted: bool


async def scan_out_one(db: AsyncSession, barcode: str) -> ScanOutResult | None:
    """One scan-out: take one unit of `barcode` out of the inventory. A row
    kept at 0 stays there, and nothing is logged.

    Returns None if no inventory row has this barcode. The caller commits, and
    then has the rule checked, as after apply_decrement.
    """
    item = await item_for_update(db, barcode)
    if item is None:
        return None

    name = item.name
    if item.quantity <= 0:
        # It may be below: the scan page used to count an empty row down to -1.
        item.quantity = 0
        return ScanOutResult(barcode=barcode, name=name, remaining_quantity=0, deleted=False)

    old_qty = item.quantity
    new_qty = old_qty - 1
    deleted = await apply_decrement(
        db,
        item,
        new_qty,
        action="scan-out",
        log_details=(
            f"quantity: {old_qty} → {new_qty}"
            if new_qty > 0
            else "removed last item"
        ),
    )
    return ScanOutResult(
        barcode=barcode,
        name=name,
        remaining_quantity=max(new_qty, 0),
        deleted=deleted,
    )


@dataclass(frozen=True)
class ScanInResult:
    item: InventoryItem
    added: int
    created: bool


async def scan_in(
    db: AsyncSession,
    barcode: str,
    *,
    count: int = 1,
    location_id: int | None = None,
    lookup: Callable[[str], Awaitable[dict[str, str | None]]],
) -> ScanInResult:
    """Put `count` units of `barcode` into the inventory.

    A product that is there keeps its place. A new one is named by `lookup` and
    put at `location_id`; LocationNotFound or UnknownCustomProduct when that
    can't be. Flushes, never commits; when it created something, the caller
    wakes the groomer after the commit.
    """
    item = await item_for_update(db, barcode)
    if item is not None:
        before = max(item.quantity, 0)  # it may be below, see scan_out_one
        item.quantity = before + count
        await log_action(
            db, barcode, "scan-in", f"qty → {item.quantity}",
            name=item.name, before=before, after=item.quantity,
        )
        await db.flush()
        return ScanInResult(item=item, added=count, created=False)

    place = await db.get(StorageLocation, location_id) if location_id is not None else None
    if location_id is not None and place is None:
        raise LocationNotFound(location_id)
    if is_custom_barcode(barcode):
        raise UnknownCustomProduct(barcode)
    product = await lookup(barcode)
    item = InventoryItem(
        barcode=barcode,
        name=product["name"],
        quantity=count,
        category=product["category"],
        image_url=product.get("image_url"),
        storage_location=place,
    )
    db.add(item)
    await log_action(db, barcode, "scan-in", "new item", name=item.name, before=0, after=count)
    await db.flush()
    return ScanInResult(item=item, added=count, created=True)


async def create_custom(
    db: AsyncSession,
    *,
    name: str,
    quantity: int,
    category: str | None = None,
    location_id: int | None = None,
    expiration_date: date | None = None,
) -> InventoryItem:
    """A product of the household's own, under a barcode made up for it. Its
    name and category come straight from a person, nothing is looked up.

    LocationNotFound when the place is gone. Flushes, never commits; the
    caller wakes the groomer after the commit."""
    place = await place_to_use(db, location_id) if location_id is not None else None
    item = InventoryItem(
        barcode=make_custom_barcode(),
        name=name,
        quantity=quantity,
        category=category or "Eigene Produkte",
        storage_location=place,
        expiration_date=expiration_date,
    )
    db.add(item)
    await log_action(
        db, item.barcode, "create-custom", f"name: {name}", name=name, before=0, after=quantity
    )
    await db.flush()
    return item


async def delete_item(db: AsyncSession, item: InventoryItem) -> None:
    """Take a whole row out, read with item_for_update, whether there is a rule
    or not. The caller commits, and then has the rule checked, as after
    apply_decrement."""
    await log_action(
        db, item.barcode, "delete", name=item.name, before=max(item.quantity, 0), after=0
    )
    await db.delete(item)
