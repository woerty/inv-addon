"""Picnic for the phone apps over the ass3 link, the cart, the delivery windows and the
orders: the commands' arguments, what they answer, and what a command changes. When Picnic may be
asked, and for how long, is the link's business (app.services.ass3_link).

The payloads are written out here because two apps and a web page read them by
exactly these names. Nothing here orders.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, Self

from pydantic import Field, StringConstraints, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.inventory import InventoryItem
from app.models.log import InventoryLog
from app.models.picnic import PicnicDeliveryImport
from app.schemas.picnic import (
    CartItemResponse,
    DeliverySlotsResponse,
    PicnicSearchResult,
    RecentOrdersResponse,
)
from app.services import plan_ops
from app.services.assistant.picnic_reads import UNAVAILABLE_PRICE_CENTS, is_available
from app.services.ass3_vorrat import RowId, places_payload
from app.services.inventory_ops import (
    LocationNotFound,
    items_for_update,
    logged_quantities,
    logged_since,
    place_to_use,
)
from app.services.link_base import Args, CommandError, Ident
from app.services.picnic.cart import cart_from_raw, selected_slot_window
from app.services.picnic.catalog import picnic_image_url
from app.services.picnic.checkout import slots_from_raw
from app.services.picnic.client import PicnicClientProtocol
from app.services.picnic.ean_links import product_of
from app.services.picnic.import_flow import (
    AlreadyImported,
    book_line,
    load_match_candidates,
    mark_imported,
    merged_lines,
    pairing_of,
    _parse_delivery_time,
    remember_pairings,
    suggestions_for_item,
)
from app.services.picnic.orders import _parse_iso
from app.services.picnic.matching import compute_match_suggestions
from app.services.picnic.searches import SEARCH_KEEP, SEARCH_MAX_AGE_S  # noqa: F401 - shared with the page
from app.services.tracked_products import make_synthetic_barcode

#: From this price on Picnic can't deliver a line of the cart.
UNDELIVERABLE_CENTS = UNAVAILABLE_PRICE_CENTS
#: How long cart_get answers with the cart it has read.
CART_MAX_AGE_S = 60.0

#: The same for slots_get and orders_get.
SLOTS_MAX_AGE_S = 60.0
ORDERS_MAX_AGE_S = 60.0
#: How many deliveries that have come orders_get shows beside the running ones.
RECENT_DELIVERIES = 3
#: More windows than that are not sent.
MAX_SLOTS = 200

#: How long what is in a delivery that has come is kept, and of how many of them.
DETAIL_MAX_AGE_S = 600.0
DETAILS_KEEP = 5
#: From this likeness of the names on, a line is taken for the item in the inventory.
MATCH_FROM = 92.0
MAX_SUGGESTIONS = 3
#: As many packs of one product as import_commit books.
MAX_PACKS = 50
#: What the history calls packs that somebody put away one by one.
SCANNED_IN = ("scan-in", "add")

#: How many of a product were in the cart: more than may be set, if Picnic's own app put them there.
InCart = Annotated[int, Field(ge=0, le=999)]
#: One change of the cart, sent with the client it is given.
Change = Callable[[PicnicClientProtocol], Awaitable[Any]]


class CartSetArgs(Args):
    """So many of one product; 0 takes it out."""

    picnic_id: Ident
    count: Annotated[int, Field(ge=0, le=50)]
    seen: InCart

    def fits(self, there: dict[str, int]) -> bool:
        """Whether the app has seen the cart as it is, as far as this is about it."""
        return there.get(self.picnic_id, 0) == self.seen

    def change(self, there: dict[str, int]) -> Change | None:
        """What makes it so many; None when it is so already."""
        more = self.count - there.get(self.picnic_id, 0)
        if more == 0:
            return None
        if more > 0:
            return lambda picnic: picnic.add_product(self.picnic_id, count=more)
        return lambda picnic: picnic.remove_product(self.picnic_id, count=-more)


class SeenLine(Args):
    picnic_id: Ident
    count: InCart


class CartClearArgs(Args):
    """The same for an empty cart: what came in since must not go with it."""

    seen: Annotated[list[SeenLine], Field(min_length=1, max_length=100)]

    def fits(self, there: dict[str, int]) -> bool:
        return there == _counts((line.picnic_id, line.count) for line in self.seen)

    def change(self, there: dict[str, int]) -> Change | None:
        return (lambda picnic: picnic.clear_cart()) if there else None


SlotId = Annotated[str, Field(min_length=1, max_length=64)]


class SlotSetArgs(Args):
    slot_id: SlotId
    #: The chosen one the app has seen.
    seen: SlotId | None


#: Goes into a path at Picnic.
DeliveryId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]


class ImportGetArgs(Args):
    delivery_id: DeliveryId


class ImportLine(Args):
    """Where the packs of one product go: "match" to the item with `barcode`, "new" to one
    named like the product (at `location_id`), "skip" nowhere."""

    picnic_id: Ident
    action: Literal["match", "new", "skip"]
    barcode: Ident | None = None
    count: Annotated[int, Field(ge=1, le=MAX_PACKS)]
    location_id: RowId | None = None

    @model_validator(mode="after")
    def _a_barcode_for_a_match_only(self) -> Self:
        if self.action != "skip" and (self.action == "match") != (self.barcode is not None):
            raise ValueError("match needs a barcode, new has none")
        return self

    @property
    def goes_to(self) -> str:
        return self.barcode or make_synthetic_barcode(self.picnic_id)


class ImportCommitArgs(ImportGetArgs):
    lines: Annotated[list[ImportLine], Field(min_length=1, max_length=150)]


# ── Reading ──


@dataclass(frozen=True)
class CartRead:
    """The cart as Picnic had it."""

    cart: dict[str, Any]
    #: plan_ops.cart_generation() right before: with another one, somebody has changed it since.
    generation: int
    read_at: str


async def read_cart(picnic: PicnicClientProtocol) -> CartRead:
    """Ask Picnic for the cart; call it in the slot. An answer that isn't one is an error,
    or it would read as an empty cart, and somebody would fill it again."""
    generation = plan_ops.cart_generation()
    return _cart_read(await picnic.get_cart(), generation)


def _cart_read(raw: dict[str, Any], generation: int) -> CartRead:
    if not {"items", "delivery_slots"} & raw.keys():
        raise ValueError("Picnic answered without a cart")
    return CartRead(cart_payload(raw), generation, datetime.now(UTC).isoformat(timespec="seconds"))


def cart_payload(raw: dict[str, Any]) -> dict[str, Any]:
    """CART, from Picnic's raw cart. Its own total wins, as it knows the discounts; without
    one, what can't be delivered doesn't count."""
    lines = [_line(item, there) for item, there in zip(cart_from_raw(raw).items, raw.get("items", []), strict=True)]
    window = selected_slot_window(raw)
    return {
        "items": lines,
        "total_cents": _picnics_total(raw) or sum((line["price_cents"] or 0) * line["count"] for line in lines),
        "slot": {"id": raw["selected_slot"]["slot_id"], "start": window[0], "end": window[1]} if window else None,
    }


def _line(item: CartItemResponse, raw: dict[str, Any]) -> dict[str, Any]:
    """LINE. `raw` is the same line as Picnic has it, for the picture: like the articles of
    a delivery it names several, and cart_from_raw knows only the older `image_id`."""
    deliverable = is_available(item.price_cents)
    image_id = next(iter((raw.get("items") or [raw])[0].get("image_ids") or []), item.image_id)
    return {
        "picnic_id": item.picnic_id,
        "name": item.name,
        "unit_quantity": item.unit_quantity,
        "count": item.quantity,
        "price_cents": item.price_cents if deliverable else None,
        "image_url": picnic_image_url(image_id) if image_id else None,
        "deliverable": deliverable,
    }


def _picnics_total(raw: dict[str, Any]) -> int | None:
    for key in ("checkout_total_price", "total_price"):
        if type(total := raw.get(key)) is int and total > 0:
            return total
    return None


def cart_counts(cart: dict[str, Any]) -> dict[str, int]:
    """CART as packs by picnic_id; a product may have several lines."""
    return _counts((line["picnic_id"], line["count"]) for line in cart["items"])


def _counts(lines: Iterable[tuple[str, int]]) -> dict[str, int]:
    counts: Counter[str] = Counter()
    for picnic_id, count in lines:
        counts[picnic_id] += count
    return {picnic_id: count for picnic_id, count in counts.items() if count}


# ── The delivery windows ──


@dataclass(frozen=True)
class SlotsRead:
    """The windows as Picnic had them, and the cart that came with them."""

    #: What slots_get answers.
    payload: dict[str, Any]
    cart: CartRead

    @property
    def chosen(self) -> str | None:
        return self.payload["selected_id"]

    def is_free(self, slot_id: str) -> bool:
        return any(slot["id"] == slot_id and slot["available"] for slot in self.payload["slots"])


async def read_slots(picnic: PicnicClientProtocol) -> SlotsRead:
    """Two requests; call it in the slot of the pacer."""
    generation = plan_ops.cart_generation()
    raw = await picnic.get_delivery_slots()
    cart = await picnic.get_cart()
    return SlotsRead(slots_payload(slots_from_raw(raw, cart)), _cart_read(cart, generation))


def slots_payload(parsed: DeliverySlotsResponse) -> dict[str, Any]:
    """All windows in order, the ones that are full as well."""
    chosen = parsed.selected_slot_id
    return {
        "slots": [
            {
                "id": s.slot_id,
                "start": s.window_start.isoformat(),
                "end": s.window_end.isoformat(),
                "cut_off": _iso(s.cut_off_time),
                "available": s.is_available,
                "selected": s.slot_id == chosen,
                "minimum_order_cents": s.minimum_order_value_cents,
            }
            for s in parsed.slots[:MAX_SLOTS]
        ],
        "selected_id": chosen,
        "cart_total_cents": parsed.cart_total_price_cents,
    }


def _iso(at: datetime | None) -> str | None:
    return at.isoformat() if at is not None else None


# ── The orders ──


async def orders_payload_full(db: AsyncSession, parsed: RecentOrdersResponse) -> dict[str, Any]:
    """The running orders, then the last ones that have come, and whether they are booked in."""
    ids = [o.delivery_id for o in parsed.orders]
    imported = set(await db.scalars(
        select(PicnicDeliveryImport.delivery_id).where(PicnicDeliveryImport.delivery_id.in_(ids))
    ))
    return {
        "orders": [
            {
                "id": o.delivery_id,
                "status": "delivered" if o.status.upper() == "COMPLETED" else "running",
                "slot_start": _iso(o.slot_start),
                "slot_end": _iso(o.slot_end),
                "eta_start": _iso(o.eta_start),
                "eta_end": _iso(o.eta_end),
                "delivered_at": _iso(o.delivered_at),
                # Nobody knows: not none.
                "items_count": o.total_items if o.details_read else None,
                "total_cents": o.total_price_cents,
                "imported": o.delivery_id in imported,
                "items": [
                    {
                        "picnic_id": i.picnic_id,
                        "name": i.name,
                        "count": i.quantity,
                        "image_url": picnic_image_url(i.image_id) if i.image_id else None,
                        "price_cents": i.price_cents,
                    }
                    for i in o.items
                ],
            }
            for o in parsed.orders
        ]
    }


# ── A delivery that has come ──


def has_come(detail: dict[str, Any], listed: str | None = None) -> bool:
    """By the delivery's status, else by the one the list of orders had (`listed`). When
    neither says anything: once the driver has been there or the booked window is over."""
    for status in (detail.get("status"), listed):
        if status and status.upper() != "UNKNOWN":  # what orders.py puts where there is none
            return status.upper() == "COMPLETED"
    now = datetime.now(UTC)
    times = (
        _parse_iso((detail.get("delivery_time") or {}).get("start")),
        _parse_iso((detail.get("slot") or {}).get("window_end")),
    )
    return any(at is not None and (at if at.tzinfo else at.replace(tzinfo=UTC)) <= now for at in times)


async def import_payload(db: AsyncSession, delivery_id: str, detail: dict[str, Any]) -> dict[str, Any]:
    return {
        "delivery_id": delivery_id,
        "delivered_at": _iso(_parse_delivery_time(detail)),
        "lines": await import_lines(db, detail),
        "locations": await places_payload(db),
    }


async def import_lines(db: AsyncSession, detail: dict[str, Any]) -> list[dict[str, Any]]:
    """One line for each product with what import_commit may be sent for it: the packs that
    nobody has scanned in since the delivery came, to the item that is surely it. Which new
    item to make is for a person to say."""
    candidates = await load_match_candidates(db)
    quantities = dict((await db.execute(select(InventoryItem.barcode, InventoryItem.quantity))).all())
    scanned = await _scanned_since(db, _parse_delivery_time(detail))
    lines = []
    for line in merged_lines(detail):
        picnic_id = line["picnic_id"]
        found = await suggestions_for_item(
            db, picnic_id, line["name"], line["unit_quantity"], candidates
        )
        # The score ignores percentages and counts "Butter" as in "Kerrygold Butter":
        # an item whose barcode is known to be another product is never it.
        best = None
        for s in found:
            if s.score >= MATCH_FROM and await product_of(db, s.inventory_barcode) in (None, picnic_id):
                best = s
                break
        # Packs scanned under a barcode nobody has linked yet may stand on any item named alike.
        alike = {best.inventory_barcode} if best else set()
        alike |= {
            m.inventory_barcode
            for m in compute_match_suggestions(line["name"], line["unit_quantity"], candidates)
            if m.score >= MATCH_FROM
        }
        scanned_in = scanned.of_product(picnic_id) + sum(scanned.of_unknown(b) for b in alike)
        left = line["quantity"] - scanned_in
        match = best is not None and left > 0
        lines.append({
            "picnic_id": picnic_id,
            "name": line["name"],
            "unit_quantity": line["unit_quantity"],
            "count": line["quantity"],
            "image_url": picnic_image_url(line["image_id"]) if line["image_id"] else None,
            "scanned_in": scanned_in,
            "suggestions": [
                {
                    "barcode": s.inventory_barcode,
                    "name": s.inventory_name,
                    "quantity": max(quantities.get(s.inventory_barcode, 0), 0),
                    "score": s.score,
                }
                for s in found[:MAX_SUGGESTIONS]
            ],
            "proposal": {
                "action": "match" if match else "skip",
                "barcode": best.inventory_barcode if match else None,
                "count": min(max(left, 1), MAX_PACKS),
            },
        })
    return lines


class _Scanned:
    """Packs scanned in since the delivery came. Each counts for one line only."""

    def __init__(self) -> None:
        self._products: dict[str, int] = defaultdict(int)
        self._unknown: dict[str, int] = defaultdict(int)

    def add(self, barcode: str, picnic_id: str | None, packs: int) -> None:
        if picnic_id is not None:
            self._products[picnic_id] += packs
        else:
            self._unknown[barcode] += packs

    def of_product(self, picnic_id: str) -> int:
        return self._products.pop(picnic_id, 0)

    def of_unknown(self, barcode: str) -> int:
        """Of a barcode no product is known for yet: scanned for the first time."""
        return self._unknown.pop(barcode, 0)


async def _scanned_since(db: AsyncSession, came_at: datetime | None) -> _Scanned:
    scanned = _Scanned()
    if came_at is None:
        return scanned
    _, since = logged_since(db, came_at if came_at.tzinfo else came_at.replace(tzinfo=UTC))
    entries = await db.scalars(select(InventoryLog).where(since, InventoryLog.action.in_(SCANNED_IN)))
    packs: dict[str, int] = defaultdict(int)
    for entry in entries:
        before, after = logged_quantities(entry)
        if after is not None:
            # An entry that says only what there is now is one scan, see logged_quantities.
            packs[entry.barcode] += max(after - before, 0) if before is not None else 1
    for barcode, count in packs.items():
        scanned.add(barcode, await product_of(db, barcode), count)
    return scanned


async def book_delivery(
    db: AsyncSession, args: ImportCommitArgs, *, detail: dict[str, Any]
) -> dict[str, Any]:
    """All lines or none; the caller commits. A delivery is booked once, however often and
    from wherever it is sent, see mark_imported."""
    delivered = {line["picnic_id"]: line for line in merged_lines(detail)}
    if sorted(line.picnic_id for line in args.lines) != sorted(delivered):
        raise CommandError("delivery_changed")
    try:
        await mark_imported(db, args.delivery_id, len(args.lines))
    except AlreadyImported:
        raise CommandError("already_imported") from None

    booked = [line for line in args.lines if line.action != "skip"]
    barcodes = {line.goes_to for line in booked}
    rows = {i.barcode: i for i in await items_for_update(db, InventoryItem.barcode.in_(barcodes))}
    if any(line.action == "match" and line.barcode not in rows for line in booked):
        raise CommandError("changed_meanwhile")
    # A match stays where it is, so its place is nobody's business.
    try:
        for location_id in sorted({b.location_id for b in booked if b.action == "new" and b.location_id}):
            await place_to_use(db, location_id)
    except LocationNotFound:
        raise CommandError("location_not_found") from None

    created = 0
    for line in booked:
        created += await book_line(
            db, rows, line.goes_to, delivered[line.picnic_id], line.count, location_id=line.location_id
        )
    # The new ones as well, for their picture.
    await remember_pairings(db, [pairing_of(delivered[line.picnic_id], line.barcode) for line in booked])
    await db.flush()
    return {
        "delivery_id": args.delivery_id,
        "booked": sum(line.count for line in booked),
        "created": created,
        "skipped": len(args.lines) - len(booked),
    }


# ── The search ──


def search_payload(hits: list[PicnicSearchResult]) -> dict[str, Any]:
    return {
        "results": [
            {
                "picnic_id": h.picnic_id,
                "name": h.name,
                "unit_quantity": h.unit_quantity,
                "price_cents": h.price_cents,
                "image_url": picnic_image_url(h.image_id) if h.image_id else None,
            }
            for h in hits
        ]
    }
