from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.picnic import PicnicProduct
from app.schemas.picnic import PicnicSearchResult
from app.services.picnic.client import PicnicClientProtocol

_IMAGE_BASE = "https://storefront-prod.de.picnicinternational.com/static/images"


def picnic_image_url(image_id: str) -> str:
    return f"{_IMAGE_BASE}/{image_id}/small.png"


@dataclass(frozen=True)
class PicnicProductData:
    """Data we may know about a Picnic product.

    ean is None when we've only seen the product via a delivery line item (no
    reverse lookup available). It's set when:
      - a get_article_by_gtin(ean) call returned this product
      - a user manually confirmed an EAN match during import review
      - a user scanned a barcode during import review
    """
    picnic_id: str
    ean: str | None
    name: str
    unit_quantity: str | None
    image_id: str | None
    last_price_cents: int | None


async def get_product(session: AsyncSession, picnic_id: str) -> PicnicProduct | None:
    result = await session.execute(
        select(PicnicProduct).where(PicnicProduct.picnic_id == picnic_id)
    )
    return result.scalar_one_or_none()


async def get_product_by_ean(session: AsyncSession, ean: str) -> PicnicProduct | None:
    """Find the most-recently-seen Picnic product with this EAN.

    Multiple rows may share the same EAN (different pack sizes of the same product);
    we return the one with the newest last_seen timestamp.
    """
    result = await session.execute(
        select(PicnicProduct)
        .where(PicnicProduct.ean == ean)
        .order_by(PicnicProduct.last_seen.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def lock_products(session: AsyncSession, picnic_ids: Collection[str], eans: Collection[str]) -> None:
    """Lock these products, and those that have one of the EANs so far, until
    the commit (on Postgres). Always in the same order: of two who pair EANs at
    once, neither has what the other wants. See ean_links.pair_ean."""
    await session.execute(
        select(PicnicProduct)
        .where(or_(PicnicProduct.picnic_id.in_(picnic_ids), PicnicProduct.ean.in_(eans)))
        .order_by(PicnicProduct.picnic_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def upsert_product(session: AsyncSession, data: PicnicProductData) -> PicnicProduct:
    """Insert a new PicnicProduct or update an existing row.

    None means that the caller's source does not say: a GTIN lookup knows no
    price, a delivery no EAN. What the row has already then stays (don't clobber
    learned data); anything else wins (overwrites).

    Whoever passes an ean also writes its link: ean_links.pair_by_hand for what
    a person says; for what Picnic does, ean_links.keep_answer does both.
    """
    existing = await get_product(session, data.picnic_id)
    if existing:
        existing.name = data.name
        for column in ("ean", "unit_quantity", "image_id", "last_price_cents"):
            if (value := getattr(data, column)) is not None:
                setattr(existing, column, value)
        return existing

    row = PicnicProduct(
        picnic_id=data.picnic_id,
        ean=data.ean,
        name=data.name,
        unit_quantity=data.unit_quantity,
        image_id=data.image_id,
        last_price_cents=data.last_price_cents,
    )
    session.add(row)
    await session.flush()
    return row


async def image_urls_by_ean(session: AsyncSession, eans: list[str]) -> dict[str, str]:
    """Picnic CDN image per EAN, for the EANs the catalog has an image for."""
    if not eans:
        return {}
    rows = (
        await session.execute(
            select(PicnicProduct.ean, PicnicProduct.image_id)
            .where(PicnicProduct.ean.in_(eans))
            .where(PicnicProduct.image_id.isnot(None))
        )
    ).all()
    return {row.ean: picnic_image_url(row.image_id) for row in rows}


async def search_products(
    session: AsyncSession,
    client: PicnicClientProtocol,
    query: str,
    *,
    limit: int,
) -> list[PicnicSearchResult]:
    """Free-text Picnic search, up to `limit` hits in Picnic's order; every hit is
    cached in picnic_products. One Picnic request. The caller commits."""
    items = [item for group in await client.search(query) for item in group.get("items", [])]
    results = [
        PicnicSearchResult(
            picnic_id=item["id"],
            name=item.get("name", ""),
            unit_quantity=item.get("unit_quantity"),
            image_id=item.get("image_id"),
            price_cents=item.get("display_price"),
        )
        for item in items
        if item.get("id")
    ][:limit]
    # Written in the order of their ids: two searches at once that find the same
    # products must not lock the rows crosswise.
    for hit in sorted(results, key=lambda hit: hit.picnic_id):
        await upsert_product(
            session,
            PicnicProductData(
                picnic_id=hit.picnic_id,
                ean=None,
                name=hit.name,
                unit_quantity=hit.unit_quantity,
                image_id=hit.image_id,
                last_price_cents=hit.price_cents,
            ),
        )
    return results
