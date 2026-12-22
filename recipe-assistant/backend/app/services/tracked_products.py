"""Restock rules (tracked products): what the page and the ass3 link share when
they look one up at Picnic, make it or change it.

Products subscribed from the Picnic Store Browser have no real EAN yet.
They use the format ``picnic:<picnic_id>`` as a placeholder primary key
until the user promotes them to a real barcode.
"""

from __future__ import annotations

from sqlalchemy import or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.picnic import PicnicProduct
from app.models.tracked_product import TrackedProduct
from app.services.barcode import FALLBACK
from app.services.custom_products import SYNTHETIC_BARCODE_PREFIX
from app.services.meal_plan import counted_picnic_id
from app.services.picnic.catalog import PicnicProductData, get_product
from app.services.picnic.client import PicnicClientProtocol


def is_synthetic_barcode(barcode: str) -> bool:
    """Return True if *barcode* follows the synthetic ``picnic:<id>`` convention."""
    return barcode.startswith(SYNTHETIC_BARCODE_PREFIX)


def picnic_id_of(synthetic_barcode: str) -> str:
    """The product a synthetic barcode stands for."""
    return synthetic_barcode.removeprefix(SYNTHETIC_BARCODE_PREFIX)


def make_synthetic_barcode(picnic_id: str) -> str:
    """Build a synthetic barcode for a Picnic product ID."""
    return f"{SYNTHETIC_BARCODE_PREFIX}{picnic_id}"


async def resolve_known(db: AsyncSession, barcode: str) -> PicnicProduct | None:
    """What Picnic sells under `barcode` if that is known without asking.
    From now on the barcode counts for a rule of that product, and whoever
    looks for its rule finds that one: commit it, also when no rule is made."""
    from app.services.picnic.ean_links import known_product, pair_ean  # it imports this module

    product = await known_product(db, barcode)
    if product is not None:
        await pair_ean(db, barcode, product.picnic_id, over=("equivalent",))
        product = await known_product(db, barcode)  # a delivery may just have paired it with another one
    return product


async def _ask_picnic(client: PicnicClientProtocol, barcode: str) -> PicnicProductData | None:
    result = await client.get_article_by_gtin(barcode)
    if result is None:
        return None
    return PicnicProductData(
        picnic_id=result["id"],
        ean=barcode,
        name=result["name"],
        unit_quantity=result.get("unit_quantity"),
        image_id=result.get("image_id"),
        last_price_cents=result.get("display_price"),
    )


async def _keep_answer(db: AsyncSession, product: PicnicProductData) -> PicnicProduct:
    from app.services.picnic.ean_links import keep_answer  # it imports this module

    try:
        return await keep_answer(db, product)
    except IntegrityError:
        # Somebody else has just cached the same product.
        await db.rollback()
        return await keep_answer(db, product)


async def resolve_picnic(
    db: AsyncSession,
    client: PicnicClientProtocol,
    barcode: str,
) -> tuple[PicnicProduct | None, str]:
    """Cache-first Picnic lookup by EAN. Returns (row, reason).

    reason ∈ {"cache_hit", "live_lookup", "not_in_picnic_catalog"}.
    On live hit, caches into picnic_products before returning. The barcode is
    linked to what was found, see resolve_known.

    Call it before changing anything, and commit what it has stored before
    touching the rules: nothing may be locked while Picnic is asked, and it may
    start the transaction over.
    """
    cached = await resolve_known(db, barcode)
    if cached is not None:
        return cached, "cache_hit"
    product = await _ask_picnic(client, barcode)
    if product is None:
        return None, "not_in_picnic_catalog"
    return await _keep_answer(db, product), "live_lookup"


async def preview_picnic(
    db: AsyncSession, client: PicnicClientProtocol, barcode: str
) -> tuple[PicnicProduct | PicnicProductData | None, str]:
    """What resolve_picnic would find, for somebody who only looks: what the
    barcode counts for stays as it is. Picnic's answer about one that counts
    for nothing so far is kept, commit it."""
    from app.services.picnic.ean_links import known_product  # it imports this module

    cached = await known_product(db, barcode)
    if cached is not None:
        return cached, "cache_hit"
    product = await _ask_picnic(client, barcode)
    if product is None:
        return None, "not_in_picnic_catalog"
    if await counted_picnic_id(db, barcode) is None:
        return await _keep_answer(db, product), "live_lookup"
    return await get_product(db, product.picnic_id) or product, "live_lookup"


def rule_name(item_name: str | None, product: PicnicProduct) -> str:
    """The item's name, which a person may have given, else Picnic's: without
    an item, and while no barcode database knows the item either."""
    return product.name if item_name in (None, "", FALLBACK["name"]) else item_name


async def _lock_table(db: AsyncSession, mode: str) -> None:
    if db.bind.dialect.name == "postgresql":  # SQLite has one writer at a time
        await db.execute(text(f"LOCK TABLE tracked_products IN {mode} MODE"))


async def rule_for_update(db: AsyncSession, barcode: str) -> TrackedProduct | None:
    """The rule on exactly this barcode as it is now, locked until the commit
    (on Postgres). Whoever changes or deletes one takes it from here.

    The table is asked first, as the change would do later: whoever has it for
    lock_rules may want this row, and must not find it taken by one who waits.
    """
    await _lock_table(db, "ROW EXCLUSIVE")
    return await db.get(TrackedProduct, barcode, populate_existing=True, with_for_update=True)


async def lock_rules(db: AsyncSession) -> None:
    """From here to the commit nobody else makes, changes or deletes a rule;
    reading them goes on. Call it with nothing locked: it waits for whoever is
    changing a rule, and they may want just that before they commit."""
    await _lock_table(db, "SHARE ROW EXCLUSIVE")


class RuleExists(Exception):
    """There is a rule already, `rule`: on the same barcode, or on another one
    of the same Picnic product."""

    def __init__(self, rule: TrackedProduct) -> None:
        super().__init__(rule.barcode)
        self.rule = rule


async def add_rule(db: AsyncSession, rule: TrackedProduct, *, placeholder_beside: bool = False) -> None:
    """Store a new rule, or RuleExists. Flushes, never commits.

    A rule buys, so a product gets one, whatever the number of its packs. With
    `placeholder_beside`, for the page, a placeholder from the store and a real
    barcode may stand next to each other, until the placeholder is promoted.

    No key of the table stops two rules for one product, hence lock_rules: of
    two at the same moment, page or app, the second sees the first.
    """
    await lock_rules(db)
    there = (
        await db.execute(
            select(TrackedProduct)
            .where(or_(TrackedProduct.barcode == rule.barcode, TrackedProduct.picnic_id == rule.picnic_id))
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    synthetic = is_synthetic_barcode(rule.barcode)
    in_the_way = [r for r in there if r.barcode == rule.barcode] or [
        r for r in there if not placeholder_beside or is_synthetic_barcode(r.barcode) == synthetic
    ]
    if in_the_way:
        raise RuleExists(in_the_way[0])
    db.add(rule)
    await db.flush()


async def change_rule(db: AsyncSession, rule: TrackedProduct, *, min_quantity: int, target_quantity: int) -> None:
    """Change the quantities of a rule read with rule_for_update, or after
    lock_rules. Flushes, never commits; the caller has the stock checked against
    it after the commit."""
    rule.min_quantity, rule.target_quantity = min_quantity, target_quantity
    await db.flush()
    # updated_at is set server-side and expired by the flush; load it now,
    # the page's answer reads it synchronously.
    await db.refresh(rule)
