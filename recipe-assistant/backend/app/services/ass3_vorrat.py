"""The household's stock over the ass3 link: scanning in and out, looking at an
item and changing it, the places and the restock rules.

The writers are the scanner's and the page's, in app.services.inventory_ops and
app.services.tracked_products; here are the arguments, the payloads the apps
read by exactly these names, and what makes a command harmless that is repeated
(`op`) or comes after somebody else's change (`seen`). Nothing here commits but
book_once.

Spec: docs/superpowers/specs/2026-12-22-haushalt-apps-stufen-2-4-design.md, 3.1 and 5.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Self

from pydantic import AfterValidator, Field, StringConstraints, model_validator
from sqlalchemy import delete, select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import is_deadlock
from app.models.inventory import InventoryItem, StorageLocation
from app.models.link import LinkOperation
from app.models.picnic import PicnicProduct
from app.models.tracked_product import TrackedProduct
from app.services import inventory_ops
from app.services.barcode import FALLBACK
from app.services.custom_products import is_custom_barcode
from app.services.groomer.inventory_prompt import CATEGORIES
from app.services.link_base import Args, CommandError, Count, Day, Ident, Op, RowId, SeenDay
from app.services.picnic.catalog import image_urls_by_ean
from app.services.picnic.ean_links import rule_for_barcode, rule_stock
from app.services.tracked_products import RuleExists, add_rule, change_rule, rule_for_update, rule_name

# Below the link's logger, so it shows in the add-on log as well.
log = logging.getLogger("ass3_link.vorrat")

#: The barcode databases are asked one after the other, 5 s each; ass3 waits
#: 15 s for the whole command. The groomer names what they were too slow for.
LOOKUP_LIMIT_S = 6.0
#: How long an act sent again is recognised.
OPERATION_KEEP = timedelta(days=7)

Lookup = Callable[[str], Awaitable[dict[str, str | None]]]


class ScanInArgs(Args):
    barcode: Ident
    count: Count
    # For a product that is new; one that is there keeps its place.
    location_id: RowId | None = None
    op: Op


class ScanOutArgs(Args):
    barcode: Ident
    count: Count
    # Older apps and the chat send none: then nothing stops a second booking.
    op: Op | None = None


def _known_category(value: str) -> str:
    if value not in CATEGORIES:
        raise ValueError("not one of the household's categories")
    return value


ItemName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
PlaceName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
Category = Annotated[str, AfterValidator(_known_category)]


class ItemArgs(Args):
    barcode: Ident


# In the next two a field left out is one that nobody touched; its default is
# never read. Only an item's place and date can be null.


class ItemChanges(Args):
    name: ItemName = ""
    category: Category = ""
    location_id: RowId | None = None
    expiration_date: Day | None = None
    pinned: bool = False


class ItemSeen(Args):
    """What the person had on the screen. Only compared, so it may be anything
    that is stored: names and categories come from barcode databases."""

    name: Annotated[str, StringConstraints(max_length=1000)] = ""
    category: str = ""
    location_id: RowId | None = None
    expiration_date: SeenDay | None = None
    pinned: bool = False


class ItemUpdateArgs(ItemArgs):
    changes: ItemChanges
    seen: ItemSeen

    @model_validator(mode="after")
    def _each_change_with_what_was_seen(self) -> Self:
        if not self.changes.model_fields_set or self.changes.model_fields_set != self.seen.model_fields_set:
            raise ValueError("no changes, or not the same fields in changes and seen")
        return self


class ItemDeleteArgs(ItemArgs):
    seen: int  # the quantity


class ItemCreateArgs(Args):
    name: ItemName
    count: Count
    category: Category | None = None
    location_id: RowId | None = None
    expiration_date: Day | None = None
    op: Op


class LocationPutArgs(Args):
    # None = a new place.
    id: RowId | None = None
    name: PlaceName
    # The name before, for a place that is there.
    seen: str | None = None


class LocationDeleteArgs(Args):
    id: RowId
    seen: str  # its name


class RuleLevels(Args):
    """What a rule said on the screen. Only compared: the page sets no upper bound."""

    min_quantity: int
    target_quantity: int


class RulePutArgs(Args):
    barcode: Ident
    # A target below the minimum is refused with a code of its own, see rule_put in the link.
    min_quantity: Annotated[int, Field(ge=0, le=99)]
    target_quantity: Annotated[int, Field(ge=1, le=99)]
    # None = there was no rule.
    seen: RuleLevels | None = None


class RuleDeleteArgs(Args):
    barcode: Ident
    seen: RuleLevels


def set_or_conflict(current: Any, wanted: Any, seen: Any) -> bool:
    """Whether `wanted` is still to be set: not when it is so already, whatever
    was seen. changed_meanwhile when it is neither that nor what was seen."""
    if current == wanted:
        return False
    if current != seen:
        raise CommandError("changed_meanwhile")
    return True


# ── Payloads ──────────────────────────────────────────────────────────────


async def item_payload(db: AsyncSession, item: InventoryItem) -> dict[str, Any]:
    place = (
        await db.get(StorageLocation, item.storage_location_id)
        if item.storage_location_id is not None
        else None
    )
    images = await image_urls_by_ean(db, [item.barcode])
    return {
        "barcode": item.barcode,
        "name": item.name,
        # It may be below 0 in old rows, see inventory_ops.scan_out_one.
        "quantity": max(item.quantity, 0),
        "category": item.category,
        "location_id": place.id if place else None,
        "location": place.name if place else None,
        "expiration_date": item.expiration_date.isoformat() if item.expiration_date else None,
        # Picnic's image wins, as in the snapshot.
        "image_url": images.get(item.barcode) or item.image_url,
        "pinned": item.is_pinned,
        "own": is_custom_barcode(item.barcode),
    }


def _place_payload(place: StorageLocation) -> dict[str, Any]:
    return {"id": place.id, "name": place.name}


async def places_payload(db: AsyncSession) -> list[dict[str, Any]]:
    places = await db.execute(select(StorageLocation).order_by(StorageLocation.name))
    return [_place_payload(place) for place in places.scalars()]


async def rule_payload(db: AsyncSession, rule: TrackedProduct) -> dict[str, Any]:
    return {
        "barcode": rule.barcode,
        "name": rule.name,
        "min_quantity": rule.min_quantity,
        "target_quantity": rule.target_quantity,
        "current": await rule_stock(db, rule),
        "picnic_id": rule.picnic_id,
    }


async def rules_payload(db: AsyncSession) -> list[dict[str, Any]]:
    rules = await db.execute(select(TrackedProduct).order_by(TrackedProduct.name, TrackedProduct.barcode))
    return [await rule_payload(db, rule) for rule in rules.scalars().all()]


# ── Once per op ───────────────────────────────────────────────────────────


async def known_operation(
    db: AsyncSession, op: str | None, action: str, barcode: str | None = None, name: str | None = None
) -> dict[str, Any] | None:
    """The answer stored under `op`, marked as a replay; None when there is none.

    bad_args when it is the answer to another act: to another command, or about
    another product than `barcode` or, for one just made, `name`. Another count
    is no other act: the answer says what was booked."""
    stored = await db.get(LinkOperation, op) if op is not None else None
    if stored is None:
        return None
    if stored.action != action:
        raise CommandError("bad_args")
    result = stored.result
    if barcode is not None and barcode != (result.get("barcode") or result["item"]["barcode"]):
        raise CommandError("bad_args")
    if name is not None and name != result["item"]["name"]:
        raise CommandError("bad_args")
    return result | {"replayed": True}


async def keep_operation(
    db: AsyncSession, op: str | None, action: str, result: dict[str, Any]
) -> None:
    """Store the answer under `op`, for the commit of what it says. Raises
    IntegrityError when another delivery of the same act has been faster."""
    if op is None:
        return
    now = datetime.now(UTC).replace(tzinfo=None)
    await db.execute(delete(LinkOperation).where(LinkOperation.created_at < now - OPERATION_KEEP))
    db.add(LinkOperation(op=op, action=action, result=result, created_at=now))
    await db.flush()


async def book_once(
    session_factory: Callable[[], AsyncSession],
    op: str | None,
    action: str,
    book: Callable[[AsyncSession], Awaitable[dict[str, Any]]],
    barcode: str | None = None,
    name: str | None = None,
) -> dict[str, Any]:
    """What `book` answers, committed together with its `op`; or, when this act
    has been booked before, the answer it had then. A refusal stores nothing.
    Pass the `barcode` that the command names, or the `name` of what it makes:
    see known_operation.

    The same command can come twice at the same time. Both then find no answer
    stored, and the key of link_operations lets one of them commit. The other
    has booked nothing, looks again and gives the winner's answer.
    """
    for last_try in (False, True):
        async with session_factory() as db:
            known = await known_operation(db, op, action, barcode, name)
            if known is not None:
                return known
            try:
                result = await book(db)
                await keep_operation(db, op, action, result)
                await db.commit()
                return result
            except DBAPIError as exc:
                # The op, a new product the scanner added meanwhile, or a
                # deadlock: nothing is booked, so from the start.
                if last_try or not (isinstance(exc, IntegrityError) or is_deadlock(exc)):
                    raise
            except CommandError:
                # Refused because the other delivery was through just before,
                # and took the last one out?
                await db.rollback()
                known = await known_operation(db, op, action, barcode, name)
                if known is None:
                    raise
                return known
    raise AssertionError("unreachable")


# ── Scanning ──────────────────────────────────────────────────────────────


async def quick_lookup(barcode: str, lookup: Lookup) -> dict[str, str | None]:
    """What `lookup` finds within LOOKUP_LIMIT_S, else the name for an unknown
    product. A scan is booked whatever the barcode databases do."""
    try:
        async with asyncio.timeout(LOOKUP_LIMIT_S):
            return await lookup(barcode)
    except TimeoutError:
        log.info("lookup of %s took too long", barcode)
    except Exception:
        log.warning("lookup of %s failed", barcode, exc_info=True)
    return dict(FALLBACK)


async def scan_in(db: AsyncSession, args: ScanInArgs, lookup: Lookup) -> dict[str, Any]:
    try:
        booked = await inventory_ops.scan_in(
            db, args.barcode, count=args.count, location_id=args.location_id,
            lookup=lambda barcode: quick_lookup(barcode, lookup),
        )
    except inventory_ops.LocationNotFound:
        raise CommandError("location_not_found") from None
    except inventory_ops.UnknownCustomProduct:
        raise CommandError("unknown_custom_product") from None
    return {
        "item": await item_payload(db, booked.item),
        "added": booked.added,
        "created": booked.created,
        "replayed": False,
    }


async def scan_out(db: AsyncSession, args: ScanOutArgs) -> dict[str, Any]:
    """`count` scan-outs as the scanner does them, stopping at 0."""
    item = await _item_to_change(db, args.barcode)
    name, quantity = item.name, max(item.quantity, 0)
    item.quantity = quantity  # it may be below, see inventory_ops.scan_out_one
    removed, deleted = min(args.count, quantity), False
    for _ in range(removed):
        step = await inventory_ops.scan_out_one(db, args.barcode)
        assert step is not None  # the row is locked, nobody else takes it away
        quantity, deleted = step.remaining_quantity, step.deleted
    return {
        "barcode": args.barcode,
        "name": name,
        "quantity": quantity,
        "removed": removed,
        "deleted": deleted,
        "replayed": False,
    }


# ── One item ──────────────────────────────────────────────────────────────

#: The column behind each field of ItemChanges.
_COLUMNS = {
    "name": "name",
    "category": "category",
    "location_id": "storage_location_id",
    "expiration_date": "expiration_date",
    "pinned": "is_pinned",
}


async def item_get(db: AsyncSession, barcode: str) -> dict[str, Any]:
    """An item with all it takes to change it: its rule, which may be on
    another barcode of the same product, and what there is to choose from."""
    item = await db.scalar(select(InventoryItem).where(InventoryItem.barcode == barcode))
    if item is None:
        raise CommandError("not_found")
    rule = await rule_for_barcode(db, barcode)
    return {
        "item": await item_payload(db, item),
        "rule": await rule_payload(db, rule) if rule is not None else None,
        "locations": await places_payload(db),
        "categories": list(CATEGORIES),
    }


async def _item_to_change(db: AsyncSession, barcode: str) -> InventoryItem:
    item = await inventory_ops.item_for_update(db, barcode)
    if item is None:
        raise CommandError("not_found")
    return item


async def _place_to_use(db: AsyncSession, location_id: int) -> StorageLocation:
    try:
        return await inventory_ops.place_to_use(db, location_id)
    except inventory_ops.LocationNotFound:
        raise CommandError("location_not_found") from None


def _in_the_log(value: Any) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


async def item_update(db: AsyncSession, args: ItemUpdateArgs) -> dict[str, Any]:
    """Set the fields sent, all of them or, when one of them can't be, none.
    The rule of the product keeps its own name."""
    item = await _item_to_change(db, args.barcode)
    seen = args.seen.model_dump(exclude_unset=True)
    to_set = {
        field: wanted
        for field, wanted in args.changes.model_dump(exclude_unset=True).items()
        if set_or_conflict(getattr(item, _COLUMNS[field]), wanted, seen[field])
    }
    place = None
    if to_set.get("location_id") is not None:
        place = await _place_to_use(db, to_set["location_id"])

    # Everything is checked: from here on nothing refuses any more.
    details = []
    for field, wanted in to_set.items():
        before = getattr(item, _COLUMNS[field])
        if field == "location_id":
            field = "location"
            before, wanted = (p.name if p is not None else None for p in (item.storage_location, place))
            item.storage_location = place
        else:
            setattr(item, _COLUMNS[field], wanted)
        details.append(f"{field}: {_in_the_log(before)} → {_in_the_log(wanted)}")
    if to_set.keys() & {"name", "category"}:
        # The groomer leaves alone what a person has set.
        item.groomed_at = datetime.now(UTC).replace(tzinfo=None)
    if details:
        quantity = max(item.quantity, 0)
        await inventory_ops.log_action(
            db, item.barcode, "update", "; ".join(details),
            name=item.name, before=quantity, after=quantity,
        )
        await db.flush()
    return {"item": await item_payload(db, item), "changed": bool(details)}


async def item_delete(db: AsyncSession, args: ItemDeleteArgs) -> dict[str, Any]:
    """Not when somebody has booked it in or out since: what is there now is
    not what the person wanted gone."""
    item = await _item_to_change(db, args.barcode)
    if max(item.quantity, 0) != max(args.seen, 0):
        raise CommandError("changed_meanwhile")
    await inventory_ops.delete_item(db, item)
    return {"barcode": args.barcode}


async def item_create(db: AsyncSession, args: ItemCreateArgs) -> dict[str, Any]:
    try:
        item = await inventory_ops.create_custom(
            db, name=args.name, quantity=args.count, category=args.category,
            location_id=args.location_id, expiration_date=args.expiration_date,
        )
    except inventory_ops.LocationNotFound:
        raise CommandError("location_not_found") from None
    return {"item": await item_payload(db, item), "replayed": False}


# ── Places ────────────────────────────────────────────────────────────────


async def location_put(db: AsyncSession, args: LocationPutArgs) -> dict[str, Any]:
    """Make a place or rename one. Two that differ only in case are the same."""
    await inventory_ops.lock_places(db)
    places = (
        await db.execute(select(StorageLocation).execution_options(populate_existing=True))
    ).scalars().all()
    place = next((p for p in places if p.id == args.id), None)
    if place is None and args.id is not None:
        raise CommandError("location_not_found")
    if place is None or set_or_conflict(place.name, args.name, args.seen):
        wanted = args.name.casefold()
        if any(p is not place and p.name.strip().casefold() == wanted for p in places):
            raise CommandError("location_exists")
        if place is None:
            place = StorageLocation()
            db.add(place)
        place.name = args.name
        await db.flush()
    return {"location": _place_payload(place), "locations": await places_payload(db)}


async def location_delete(db: AsyncSession, args: LocationDeleteArgs) -> dict[str, Any]:
    """Remove a place; what lies there stays in the inventory, without one."""
    items = await inventory_ops.items_for_update(db, InventoryItem.storage_location_id == args.id)
    await inventory_ops.lock_places(db)
    place = await db.get(StorageLocation, args.id, populate_existing=True)
    if place is None:
        raise CommandError("location_not_found")
    if place.name != args.seen:
        raise CommandError("changed_meanwhile")
    for item in items:  # Postgres would do it by itself, SQLite does not
        item.storage_location = None
    await db.flush()
    await db.execute(delete(StorageLocation).where(StorageLocation.id == args.id))
    return {"items": len(items), "locations": await places_payload(db)}


# ── Restock rules ─────────────────────────────────────────────────────────


def _levels(of: TrackedProduct | RulePutArgs | RuleLevels) -> tuple[int, int]:
    return of.min_quantity, of.target_quantity


async def _rule_answer(db: AsyncSession, rule: TrackedProduct) -> dict[str, Any]:
    return {"rule": await rule_payload(db, rule), "rules": await rules_payload(db)}


async def wants_new_rule(db: AsyncSession, args: RulePutArgs) -> bool:
    """Whether rule_add is to follow, for which Picnic has to know the product,
    or rule_change."""
    if await db.get(TrackedProduct, args.barcode) is not None:
        return False
    if args.seen is not None:
        raise CommandError("not_found")
    return True


async def rule_add(db: AsyncSession, args: RulePutArgs, product: PicnicProduct) -> dict[str, Any]:
    """A rule for a barcode without one, which Picnic sells as `product`."""
    item_name = await db.scalar(select(InventoryItem.name).where(InventoryItem.barcode == args.barcode))
    rule = TrackedProduct(
        barcode=args.barcode, picnic_id=product.picnic_id, name=rule_name(item_name, product),
        min_quantity=args.min_quantity, target_quantity=args.target_quantity,
    )
    try:
        await add_rule(db, rule)
    except RuleExists as exc:
        rule = exc.rule
        # Made in the meantime. On the same barcode it may be just what was wanted.
        if rule.barcode != args.barcode or _levels(rule) != _levels(args):
            raise CommandError("changed_meanwhile") from None
    return await _rule_answer(db, rule)


async def rule_change(db: AsyncSession, args: RulePutArgs) -> dict[str, Any]:
    rule = await rule_for_update(db, args.barcode)
    if rule is None:  # it was there a moment ago
        raise CommandError("not_found" if args.seen is not None else "changed_meanwhile")
    if set_or_conflict(_levels(rule), _levels(args), _levels(args.seen) if args.seen is not None else None):
        await change_rule(db, rule, min_quantity=args.min_quantity, target_quantity=args.target_quantity)
    return await _rule_answer(db, rule)


async def rule_delete(db: AsyncSession, args: RuleDeleteArgs) -> dict[str, Any]:
    """An empty row that was kept for the rule stays, as on the page."""
    rule = await rule_for_update(db, args.barcode)
    if rule is None:
        raise CommandError("not_found")
    if _levels(rule) != _levels(args.seen):
        raise CommandError("changed_meanwhile")
    await db.delete(rule)
    await db.flush()
    return {"rules": await rules_payload(db)}
