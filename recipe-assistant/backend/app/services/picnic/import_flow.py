from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.inventory import InventoryItem, StorageLocation
from app.models.log import InventoryLog
from app.models.picnic import (
    PicnicDeliveryImport,
    PicnicProduct,
)
from app.schemas.picnic import (
    ImportCandidate,
    ImportCommitResponse,
    ImportDecision,
    ImportDelivery,
    ImportFetchResponse,
    MatchSuggestion,
)
from app.services.inventory_ops import items_for_update, log_action, logged_quantities, logged_since
from app.services.picnic.catalog import PicnicProductData, lock_products, upsert_product
from app.services.picnic.client import PicnicClientProtocol
from app.services.picnic.ean_links import pair_by_hand, picnic_says_otherwise, product_of
from app.services.picnic.matching import (
    MatchCandidate,
    compute_match_suggestions,
)
from app.services.tracked_products import is_synthetic_barcode, make_synthetic_barcode

#: From this likeness of the names on, a line is taken for the item in the inventory.
MATCH_FROM = 92.0
#: What the history calls packs that somebody put away one by one.
SCANNED_IN = ("scan-in", "add")
#: Deliveries offered for booking in: groceries are put away soon, and a household that
#: scans them in never marks one as imported. Each costs a request to Picnic.
IMPORT_MAX_AGE = timedelta(days=14)
IMPORT_KEEP = 5


def _quantity(line: dict[str, Any], product: dict[str, Any]) -> int:
    """Ordered count. In real Picnic data the QUANTITY decorator sits on the
    ORDER_ARTICLE; check there first, then fall back to the ORDER_LINE."""
    for source in (product, line):
        for deco in source.get("decorators", []):
            if isinstance(deco, dict) and "quantity" in deco:
                return deco["quantity"]
    return 1


def _flatten_delivery_items(detail: dict[str, Any]) -> list[dict[str, Any]]:
    """python-picnic-api2 delivery detail is nested: orders[].items[].items[].

    The outer `orders[].items[]` entries are ORDER_LINEs; the inner `items[]` are
    ORDER_ARTICLEs. Flatten to {picnic_id, name, unit_quantity, image_id,
    price_cents (per-unit), promo_price_cents (per-unit), promo_text,
    line_total_cents (what the line costs, discount included), quantity}.

    Pricing: the per-unit price is NOT on the article — the ORDER_ARTICLE.price is
    a sentinel (observed as 432199 for every article). The real money is on the
    ORDER_LINE as a line total (`price`/`display_price`), so the unit price is
    that line total divided by the line quantity.
    """
    out: list[dict[str, Any]] = []
    for order in detail.get("orders", []):
        for line in order.get("items", []):
            inner = line.get("items", [])
            if not inner:
                continue
            product = inner[0]
            if not isinstance(product, dict) or "id" not in product:
                continue
            qty = _quantity(line, product)

            line_total = line.get("price")
            if line_total is None:
                line_total = line.get("display_price")
            unit_price = round(line_total / qty) if isinstance(line_total, int) and qty else None

            # Offers live in LINE-level decorators: PRICE carries the discounted
            # line total, PROMO carries the human label ("-40% auf 2. Artikel").
            promo_total = None
            promo_text = None
            for deco in line.get("decorators", []):
                if not isinstance(deco, dict):
                    continue
                if deco.get("type") == "PRICE" and isinstance(deco.get("display_price"), int):
                    promo_total = deco["display_price"]
                elif deco.get("type") == "PROMO" and deco.get("text"):
                    promo_text = deco["text"]
            promo_price = round(promo_total / qty) if isinstance(promo_total, int) and qty else None
            # Only a real discount if it actually undercuts the regular price.
            if promo_price is not None and unit_price is not None and promo_price >= unit_price:
                promo_price = None
            if not isinstance(line_total, int):
                line_total = None

            # Articles expose `image_ids` (list); fall back to the older `image_id`.
            image_id = None
            image_ids = product.get("image_ids")
            if isinstance(image_ids, list) and image_ids:
                image_id = image_ids[0]
            else:
                image_id = product.get("image_id")

            out.append(
                {
                    "picnic_id": product["id"],
                    "name": product.get("name", ""),
                    "unit_quantity": product.get("unit_quantity"),
                    "image_id": image_id,
                    "price_cents": unit_price,
                    "promo_price_cents": promo_price,
                    "promo_text": promo_text,
                    "line_total_cents": line_total if promo_price is None else promo_total,
                    "quantity": qty,
                }
            )
    return out


def merged_lines(detail: dict[str, Any]) -> list[dict[str, Any]]:
    """_flatten_delivery_items with one line for each product, in the order they come
    first: Picnic writes a product on several lines, for an offer for example. The
    quantities are added up, the rest is the first line's."""
    lines: dict[str, dict[str, Any]] = {}
    for item in _flatten_delivery_items(detail):
        if item["picnic_id"] in lines:
            lines[item["picnic_id"]]["quantity"] += item["quantity"]
        else:
            lines[item["picnic_id"]] = dict(item)
    return list(lines.values())


def _delivery_total_cents(detail: dict[str, Any]) -> int | None:
    """Authoritative delivery total: sum of each Picnic order's `total_price`.

    A delivery can bundle several orders, and the order total already reflects
    promos/discounts, so it is preferred over summing line prices (which miss
    order-level discounts). Returns None if no order carries a total.
    """
    totals = [
        o.get("total_price")
        for o in detail.get("orders", [])
        if isinstance(o.get("total_price"), int)
    ]
    return sum(totals) if totals else None


def _parse_delivery_time(detail: dict[str, Any]) -> datetime | None:
    # A delivered order carries `delivery_time`; a CURRENT (not-yet-delivered)
    # order only has the reserved `slot` window, so fall back to that.
    dt = detail.get("delivery_time") or {}
    start = dt.get("start")
    if not start:
        slot = detail.get("slot") or {}
        start = slot.get("window_start")
    if not start:
        return None
    try:
        return datetime.fromisoformat(start)
    except ValueError:
        return None


def _long_ago(delivery: dict[str, Any]) -> bool:
    came_at = _parse_delivery_time(delivery)
    if came_at is None:
        return False
    return datetime.now(UTC) - (came_at if came_at.tzinfo else came_at.replace(tzinfo=UTC)) > IMPORT_MAX_AGE


async def already_imported(session: AsyncSession, delivery_id: str) -> bool:
    result = await session.execute(
        select(PicnicDeliveryImport).where(PicnicDeliveryImport.delivery_id == delivery_id)
    )
    return result.scalar_one_or_none() is not None


async def load_match_candidates(session: AsyncSession) -> list[MatchCandidate]:
    result = await session.execute(select(InventoryItem))
    return [MatchCandidate(barcode=it.barcode, name=it.name) for it in result.scalars().all()]


async def suggestions_for_item(
    session: AsyncSession,
    picnic_id: str,
    picnic_name: str,
    picnic_unit_quantity: str | None,
    candidates: list[MatchCandidate],
) -> list[MatchSuggestion]:
    # Step 1: deterministic hit via cached ean on picnic_products
    cached = (await session.execute(
        select(PicnicProduct).where(PicnicProduct.picnic_id == picnic_id)
    )).scalar_one_or_none()
    if cached and cached.ean:
        inv = (await session.execute(
            select(InventoryItem).where(InventoryItem.barcode == cached.ean)
        )).scalar_one_or_none()
        if inv:
            return [
                MatchSuggestion(
                    inventory_barcode=inv.barcode,
                    inventory_name=inv.name,
                    score=100.0,
                    reason="known mapping",
                )
            ]

    # Step 2: fuzzy name match fallback
    fuzz_results = compute_match_suggestions(picnic_name, picnic_unit_quantity, candidates)
    return [
        MatchSuggestion(
            inventory_barcode=r.inventory_barcode,
            inventory_name=r.inventory_name,
            score=r.score,
            reason=r.reason,
        )
        for r in fuzz_results
    ]


class Scanned:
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


async def scanned_since(db: AsyncSession, came_at: datetime | None) -> Scanned:
    scanned = Scanned()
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


async def sure_item(
    db: AsyncSession, line: dict[str, Any], found: list[MatchSuggestion],
    candidates: list[MatchCandidate], scanned: Scanned,
) -> tuple[MatchSuggestion | None, int]:
    """The item a line surely is, and how many of its packs are scanned in already.

    The score ignores percentages and counts "Butter" as in "Kerrygold Butter": an item
    whose barcode is known to be another product is never it."""
    best = None
    for s in found:
        if s.score >= MATCH_FROM and await product_of(db, s.inventory_barcode) in (None, line["picnic_id"]):
            best = s
            break
    # Packs scanned under a barcode nobody has linked yet may stand on any item named alike.
    alike = {best.inventory_barcode} if best else set()
    alike |= {
        m.inventory_barcode
        for m in compute_match_suggestions(line["name"], line.get("unit_quantity"), candidates)
        if m.score >= MATCH_FROM
    }
    return best, scanned.of_product(line["picnic_id"]) + sum(scanned.of_unknown(b) for b in alike)


async def fetch_import_candidates(
    session: AsyncSession,
    client: PicnicClientProtocol,
) -> ImportFetchResponse:
    """Fetch delivered-but-not-yet-imported Picnic orders with match suggestions."""
    summary = await client.get_deliveries()

    # All requests before the first write: each waits for its turn at Picnic, and
    # nobody else may have to wait that long for a row of the catalog.
    deliveries: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = []
    for delivery_stub in summary:
        delivery_id = delivery_stub.get("delivery_id")
        if not delivery_id:
            continue
        if (delivery_stub.get("status") or "COMPLETED").upper() != "COMPLETED":
            continue  # still on its way, or cancelled: nothing to put away
        if _long_ago(delivery_stub) or await already_imported(session, delivery_id):
            continue
        if len(deliveries) == IMPORT_KEEP:  # Picnic lists the newest first
            break

        detail = await client.get_delivery(delivery_id)
        items_flat = merged_lines(detail)
        if items_flat:
            deliveries.append((delivery_id, detail, items_flat))

    # Cache the picnic products (opportunistic; ean=None preserves any existing
    # ean learned from prior cart-sync or scan), in the order of their ids as
    # catalog.search_products does.
    for item in sorted((i for *_, items in deliveries for i in items), key=lambda i: i["picnic_id"]):
        await upsert_product(
            session,
            PicnicProductData(
                picnic_id=item["picnic_id"],
                ean=None,
                name=item["name"],
                unit_quantity=item.get("unit_quantity"),
                image_id=item.get("image_id"),
                last_price_cents=item.get("price_cents"),
            ),
        )

    deliveries_out: list[ImportDelivery] = []
    candidates = await load_match_candidates(session)
    for delivery_id, detail, items_flat in deliveries:
        import_items: list[ImportCandidate] = []
        scanned = await scanned_since(session, _parse_delivery_time(detail))
        for item in items_flat:
            suggestions = await suggestions_for_item(
                session,
                item["picnic_id"],
                item["name"],
                item.get("unit_quantity"),
                candidates,
            )
            best, scanned_in = await sure_item(session, item, suggestions, candidates, scanned)
            left = item["quantity"] - scanned_in
            if best is not None:  # the page takes the first one
                suggestions = [best, *(s for s in suggestions if s is not best)]
            import_items.append(
                ImportCandidate(
                    picnic_id=item["picnic_id"],
                    picnic_name=item["name"],
                    picnic_image_id=item.get("image_id"),
                    picnic_unit_quantity=item.get("unit_quantity"),
                    ordered_quantity=left if left > 0 else item["quantity"],
                    match_suggestions=suggestions,
                    # Below MATCH_FROM the page proposes to skip the line.
                    best_confidence=best.score if best is not None and left > 0 else 0.0,
                )
            )

        deliveries_out.append(
            ImportDelivery(
                delivery_id=delivery_id,
                delivered_at=_parse_delivery_time(detail),
                items=import_items,
            )
        )

    await session.flush()  # persist catalog upserts
    return ImportFetchResponse(deliveries=deliveries_out)


class AlreadyImported(ValueError):
    """The delivery is booked in already."""


async def mark_imported(session: AsyncSession, delivery_id: str, count: int) -> None:
    """Before anything of the delivery is booked, in the same transaction: of two who
    book it in at once, page or app, the second waits here for the first and is refused."""
    session.add(PicnicDeliveryImport(delivery_id=delivery_id, item_count=count))
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        raise AlreadyImported(f"delivery {delivery_id} already imported") from None


async def book_line(
    session: AsyncSession,
    rows: dict[str, InventoryItem],
    barcode: str,
    line: dict[str, Any],
    count: int,
    *,
    location_id: int | None = None,
    expiration_date: date | None = None,
) -> bool:
    """`count` packs of a line into the row of `barcode`, or into a new one with that place
    and date; `rows` are those read with items_for_update. Whether it is a new one."""
    item = rows.get(barcode)
    new = item is None
    if new:
        item = rows[barcode] = InventoryItem(
            barcode=barcode,
            name=line["name"],
            quantity=0,
            category="Unbekannt",
            storage_location_id=location_id,
            expiration_date=expiration_date,
        )
        session.add(item)
    before = max(item.quantity, 0)  # it may be below, see inventory_ops.scan_out_one
    item.quantity = before + count
    await log_action(
        session, barcode, "import", "Picnic-Lieferung", name=item.name, before=before, after=item.quantity
    )
    return new


def _booked_barcode(decision: ImportDecision) -> str:
    """The inventory row that a decision other than "skip" goes to."""
    if decision.action == "match_existing":
        return decision.target_barcode or ""  # the schema wants one
    return decision.scanned_ean or make_synthetic_barcode(decision.picnic_id)


async def commit_import_decisions(
    session: AsyncSession,
    client: PicnicClientProtocol,
    delivery_id: str,
    decisions: list[ImportDecision],
) -> ImportCommitResponse:
    """Apply user decisions transactionally.

    - match_existing: increment inventory quantity + remember the pairing
    - create_new:     create InventoryItem with synthetic or scanned barcode,
                      remember the pairing if scanned
    - skip:           no-op

    A product is booked once with all its packs, also when there are several decisions
    for it: a page from before merged_lines had one for each line.
    """
    if await already_imported(session, delivery_id):
        raise AlreadyImported(f"delivery {delivery_id} already imported")

    # Fetch delivery detail fresh to get quantities (we don't trust the client)
    detail = await client.get_delivery(delivery_id)
    flat = {it["picnic_id"]: it for it in merged_lines(detail)}
    # Without the packs that were scanned in since it came, up to now.
    candidates = await load_match_candidates(session)
    scanned = await scanned_since(session, _parse_delivery_time(detail))
    for line in flat.values():
        found = await suggestions_for_item(
            session, line["picnic_id"], line["name"], line.get("unit_quantity"), candidates
        )
        _, scanned_in = await sure_item(session, line, found, candidates, scanned)
        line["quantity"] = max(line["quantity"] - scanned_in, 0)
    await mark_imported(session, delivery_id, len(decisions))

    # Locked until the commit, so nothing from here on may ask Picnic.
    barcodes = {_booked_barcode(d) for d in decisions if d.action != "skip"}
    rows = {i.barcode: i for i in await items_for_update(session, InventoryItem.barcode.in_(barcodes))}

    imported = 0
    created = 0
    skipped = 0
    promoted = 0
    pairings: list[PicnicProductData] = []

    for decision in decisions:
        line = flat.pop(decision.picnic_id, None) if decision.action != "skip" else None
        if line is None:
            skipped += 1
            continue

        qty = line["quantity"]
        if qty == 0:  # all of them are there already
            if decision.action == "match_existing" and decision.target_barcode in rows:
                pairings.append(pairing_of(line, decision.target_barcode))
            skipped += 1
            continue

        if decision.action == "match_existing":
            # Schema validator already guarantees target_barcode is set for this action.
            if decision.target_barcode not in rows:
                raise ValueError(
                    f"match_existing target barcode {decision.target_barcode!r} "
                    f"not found in inventory"
                )
            await book_line(session, rows, decision.target_barcode, line, qty)
            pairings.append(pairing_of(line, decision.target_barcode))
            imported += 1
            continue

        if decision.action == "create_new":
            # A scanned EAN may be there already; a new row gets the place, and one that is
            # there keeps its own unless it comes with a scanned EAN.
            barcode = _booked_barcode(decision)
            existing = rows.get(barcode)
            location_id = None
            if existing is None or decision.scanned_ean:
                location_id = await _resolve_location(session, decision.storage_location)
            await book_line(
                session, rows, barcode, line, qty,
                location_id=location_id, expiration_date=decision.expiration_date,
            )
            if existing is None:
                created += 1
            elif decision.scanned_ean:
                if location_id is not None:
                    existing.storage_location_id = location_id
                if decision.expiration_date:
                    existing.expiration_date = decision.expiration_date
                promoted += 1
            if decision.scanned_ean:
                pairings.append(pairing_of(line, decision.scanned_ean))
            continue

        # Unreachable via HTTP (Pydantic Literal blocks it), but defensive for internal callers.
        raise ValueError(f"unknown ImportDecision.action: {decision.action!r}")

    await remember_pairings(session, pairings)
    await session.flush()

    return ImportCommitResponse(
        imported=imported,
        created=created,
        skipped=skipped,
        promoted=promoted,
    )


async def _resolve_location(session: AsyncSession, name: str | None) -> int | None:
    """Resolve storage location name -> id, creating the location if missing."""
    if not name:
        return None
    result = await session.execute(select(StorageLocation).where(StorageLocation.name == name))
    loc = result.scalar_one_or_none()
    if loc:
        return loc.id
    new_loc = StorageLocation(name=name)
    session.add(new_loc)
    await session.flush()
    return new_loc.id


def pairing_of(line: dict[str, Any], ean: str | None) -> PicnicProductData:
    """What a person has just said: the product of this line has the barcode `ean`.
    A placeholder is none, it names its product itself."""
    return PicnicProductData(
        picnic_id=line["picnic_id"],
        ean=None if ean is None or is_synthetic_barcode(ean) else ean,
        name=line["name"],
        unit_quantity=line.get("unit_quantity"),
        image_id=line.get("image_id"),
        last_price_cents=line.get("price_cents"),
    )


async def remember_pairings(session: AsyncSession, pairings: list[PicnicProductData]) -> None:
    """In the catalog, so that future imports know them (the latest wins over an
    older EAN), and as links, so that the restock counts them. An EAN is one
    product: of two lines for it the last one counts. Where Picnic itself has said
    that it is another one, neither changes: the product keeps the EAN it had."""
    products = {pairing.ean: pairing.picnic_id for pairing in pairings if pairing.ean is not None}
    await lock_products(session, [pairing.picnic_id for pairing in pairings], list(products))
    for pairing in sorted(pairings, key=lambda p: p.picnic_id):
        if pairing.ean is not None and await picnic_says_otherwise(session, pairing.ean, pairing.picnic_id):
            pairing = replace(pairing, ean=None)
        await upsert_product(session, pairing)
    await session.flush()
    for ean in sorted(products):
        await pair_by_hand(session, ean, products[ean])
