"""Link scanned EANs to Picnic products, and tracked rules to inventory rows.

A tracked rule names one barcode, but the same Picnic product is often sold
under several EANs (private labels change EANs between producers), and rules
subscribed from the Picnic store carry only a ``picnic:<id>`` placeholder.
Matching through picnic_id lets every pack of the product count.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime, timedelta

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.inventory import InventoryItem
from app.models.picnic import PicnicEanLink, PicnicProduct
from app.models.tracked_product import TrackedProduct
from app.services.custom_products import is_custom_barcode
from app.services.picnic.catalog import (
    PicnicProductData,
    get_product,
    get_product_by_ean,
    lock_products,
    upsert_product,
)
from app.services.picnic.client import PicnicClientProtocol
from app.services.tracked_products import is_synthetic_barcode, make_synthetic_barcode, picnic_id_of


# "Not on Picnic" can change when Picnic lists the product later.
MISS_RECHECK_AFTER = timedelta(days=30)

#: Who said which product an EAN is, see PicnicEanLink.source.
SOURCES = ("gtin", "paired", "equivalent")


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def has_gtin(ean: str) -> bool:
    """Whether Picnic can know the barcode: not one that is made up here."""
    return not (is_custom_barcode(ean) or is_synthetic_barcode(ean))


def _has_product(link: PicnicEanLink | None) -> bool:
    return link is not None and link.picnic_id is not None


def _is_settled(link: PicnicEanLink | None) -> bool:
    """Whether Picnic need not be asked (again) about its EAN."""
    return link is not None and (link.picnic_id is not None or link.checked_at > _now() - MISS_RECHECK_AFTER)


def _is_equivalent(link: PicnicEanLink | None) -> bool:
    """A product the groomer chose for an EAN Picnic does not know."""
    return _has_product(link) and link.source == "equivalent"


async def link_for_update(db: AsyncSession, ean: str) -> PicnicEanLink:
    """The link of `ean` as it is now, a miss if there was none, locked until
    the commit (on Postgres). Reconcile, delivery import, groomer and rules all
    write links: two that come with the first one at once must not fail."""
    dialect = postgresql if db.bind.dialect.name == "postgresql" else sqlite
    await db.execute(
        dialect.insert(PicnicEanLink)
        .values(ean=ean, picnic_id=None, source="gtin", checked_at=_now())
        .on_conflict_do_nothing()
    )
    return await db.get(PicnicEanLink, ean, populate_existing=True, with_for_update=True)


async def _write(
    db: AsyncSession, ean: str, picnic_id: str | None, source: str, over: Collection[str]
) -> PicnicEanLink:
    """The link of `ean`, now to `picnic_id`. A link to another product gives
    way only if its source is one of `over`, and never to a miss: "Picnic does
    not know this EAN" is why the groomer or a person has chosen one, maybe
    while Picnic was asked."""
    link = await link_for_update(db, ean)
    if _has_product(link) and (picnic_id in (None, link.picnic_id) or link.source not in over):
        return link
    link.picnic_id, link.source, link.checked_at = picnic_id, source, _now()
    await db.flush()
    return link


async def _take_from_others(db: AsyncSession, ean: str, picnic_id: str) -> None:
    """No product but this one keeps `ean` in the catalog, where the next
    delivery import would suggest the wrong one again."""
    others = update(PicnicProduct).where(PicnicProduct.ean == ean, PicnicProduct.picnic_id != picnic_id)
    await db.execute(others.values(ean=None))


async def store_answer(db: AsyncSession, ean: str, picnic_id: str | None) -> None:
    """Picnic has just said which product `ean` is, or None: that it knows none.

    A product is Picnic's word from now on, also where a person or the groomer
    has chosen the same one, and no other product keeps the EAN. For that,
    lock_products before it, as for pair_by_hand. Flushes, never commits.
    """
    link = await _write(db, ean, picnic_id, "gtin", SOURCES)
    if picnic_id is not None:
        link.source, link.checked_at = "gtin", _now()
        await db.flush()
        await _take_from_others(db, ean, picnic_id)


async def keep_answer(db: AsyncSession, product: PicnicProductData) -> PicnicProduct:
    """Picnic has just said that `product.ean` is this product: into the catalog
    and the link with it. IntegrityError when somebody else is caching the same
    new product. Locks and flushes like pair_ean."""
    await lock_products(db, [product.picnic_id], [product.ean])
    row = await upsert_product(db, product)
    await db.flush()
    await store_answer(db, product.ean, product.picnic_id)
    return row


async def pair_ean(
    db: AsyncSession, ean: str, picnic_id: str, *, over: Collection[str] = ()
) -> PicnicEanLink:
    """The catalog pairs `ean` with `picnic_id`, as a person once said: from now
    on its stock counts for that product's rule. The link as it is then.

    Only a stored miss gives way, unless the source of the link is in `over`:
    its packs would be missing for the other product and bought again.

    Everybody locks in this order: items (by barcode), places, rules (the table,
    then the row), catalog (by picnic_id), links (by EAN). Before all of them
    comes the row that says what is to be done or undone: a card of the
    assistant, an entry of the groomer's log. And nobody holds any of these,
    or has changed anything and not committed it, while waiting for
    restock.restock_lock or after that for a slot of picnic.pacing: that may
    take minutes. Flushes, never commits.
    """
    return await _write(db, ean, picnic_id, "paired", over)


async def pair_by_hand(
    db: AsyncSession, ean: str, picnic_id: str, *, over: Collection[str] = ("paired",)
) -> None:
    """A person says right now that `ean` is a pack of `picnic_id`. Whoever puts
    that into the catalog calls this as well, after it: linked_quantity reads
    only links. And lock_products before it.

    What a person said before gives way, or a wrong pairing could never be put
    right; then no other product keeps `ean` in the catalog either. Where Picnic's
    own answer stands against it, this product does not keep it.
    """
    link = await pair_ean(db, ean, picnic_id, over=over)
    if link.picnic_id == picnic_id or link.source == "gtin":
        await _take_from_others(db, ean, link.picnic_id)


async def picnic_says_otherwise(db: AsyncSession, ean: str, picnic_id: str) -> bool:
    """Picnic itself has answered that `ean` is another product than `picnic_id`.
    A plain read."""
    link = await db.get(PicnicEanLink, ean, populate_existing=True)
    return _has_product(link) and link.source == "gtin" and link.picnic_id != picnic_id


async def known_product(db: AsyncSession, ean: str) -> PicnicProduct | None:
    """What Picnic sells under `ean`, if that is known without asking: by
    Picnic's own answer or a person's, else by the catalog. The groomer's
    choice only counts as the product, so it is no answer here."""
    link = await db.get(PicnicEanLink, ean)
    if _has_product(link) and not _is_equivalent(link):
        return await get_product(db, link.picnic_id)
    return await get_product_by_ean(db, ean)


async def stored_picnic_id(db: AsyncSession, ean: str) -> tuple[bool, str | None]:
    """(known, picnic_id) from a link to a product, else the catalog's EAN
    pairing, else a settled miss. A miss says only that Picnic does not know
    the EAN: a person may have paired it since.

    Read-only and never asks Picnic: request paths (decrements, imports) use
    this, so a bulk import or a slow Picnic can't turn into a burst of live
    lookups. Live linking happens only in the throttled reconcile.
    """
    link = await db.get(PicnicEanLink, ean)
    if _has_product(link):  # also for custom barcodes, which Picnic never knows
        return True, link.picnic_id
    cached = await get_product_by_ean(db, ean)
    if cached is not None:
        return True, cached.picnic_id
    return _is_settled(link) or not has_gtin(ean), None


async def product_of(db: AsyncSession, barcode: str) -> str | None:
    """The product a barcode counts for: the stored one, else that of a placeholder."""
    _known, picnic_id = await stored_picnic_id(db, barcode)
    return picnic_id or (picnic_id_of(barcode) if is_synthetic_barcode(barcode) else None)


async def link_ean(db: AsyncSession, client: PicnicClientProtocol, ean: str) -> str | None:
    """Store the link for `ean`, asking Picnic only if nothing is known.

    Lookup errors propagate and nothing is stored, so a throttled or failing
    Picnic never records "not on Picnic".
    """
    known, picnic_id = await stored_picnic_id(db, ean)
    if not known:
        picnic_id = await client.gtin_picnic_id(ean)
        if picnic_id is not None:
            await lock_products(db, [picnic_id], [ean])
        await store_answer(db, ean, picnic_id)
    elif picnic_id is not None:
        # A person may just be correcting what the catalog said: their word stands.
        picnic_id = (await pair_ean(db, ean, picnic_id)).picnic_id
    return picnic_id


async def unresolved_inventory(db: AsyncSession) -> list[tuple[str, str]]:
    """(barcode, name) of inventory rows without a settled link, and of those
    the catalog knows although their link is a miss."""
    paired = select(PicnicProduct.picnic_id).where(PicnicProduct.ean == InventoryItem.barcode).exists()
    rows = (
        await db.execute(
            select(InventoryItem.barcode, InventoryItem.name, PicnicEanLink, paired)
            .outerjoin(PicnicEanLink, PicnicEanLink.ean == InventoryItem.barcode)
            .order_by(InventoryItem.id)
        )
    ).all()
    return [
        (barcode, name)
        for barcode, name, link, is_paired in rows
        if not _has_product(link) and (is_paired or (has_gtin(barcode) and not _is_settled(link)))
    ]


async def rule_for_barcode(db: AsyncSession, barcode: str) -> TrackedProduct | None:
    """The rule tracking `barcode`: by its own barcode, else by its Picnic product."""
    rule = await db.get(TrackedProduct, barcode)
    if rule is not None:
        return rule
    picnic_id = await product_of(db, barcode)
    if picnic_id is None:
        return None
    rules = (
        await db.execute(
            select(TrackedProduct)
            .where(TrackedProduct.picnic_id == picnic_id)
            .order_by(TrackedProduct.created_at)
        )
    ).scalars().all()
    # Prefer a rule on a real barcode over a picnic: placeholder.
    return next((r for r in rules if not is_synthetic_barcode(r.barcode)), rules[0] if rules else None)


def _linked_rows_filter(rule: TrackedProduct):
    """Its own row, the linked ones, and what a delivery brought without an EAN: packs
    left out here are bought again."""
    linked_eans = select(PicnicEanLink.ean).where(PicnicEanLink.picnic_id == rule.picnic_id)
    return or_(
        InventoryItem.barcode.in_([rule.barcode, make_synthetic_barcode(rule.picnic_id)]),
        InventoryItem.barcode.in_(linked_eans),
    )


async def linked_barcodes(db: AsyncSession, rule: TrackedProduct) -> list[str]:
    """Inventory barcodes counted towards `rule`."""
    return list(
        (
            await db.execute(
                select(InventoryItem.barcode)
                .where(_linked_rows_filter(rule))
                .order_by(InventoryItem.barcode)
            )
        ).scalars()
    )


async def linked_quantity(
    db: AsyncSession, rule: TrackedProduct, *, exclude_barcode: str | None = None
) -> int:
    """Stock of `rule`'s product across every linked inventory row."""
    query = select(func.coalesce(func.sum(InventoryItem.quantity), 0)).where(
        _linked_rows_filter(rule)
    )
    if exclude_barcode is not None:
        query = query.where(InventoryItem.barcode != exclude_barcode)
    return int(await db.scalar(query))


async def rule_stock(db: AsyncSession, rule: TrackedProduct) -> int:
    """linked_quantity as the apps see it: a row below 0 is an empty one."""
    there = case((InventoryItem.quantity > 0, InventoryItem.quantity), else_=0)
    return int(await db.scalar(select(func.coalesce(func.sum(there), 0)).where(_linked_rows_filter(rule))))
