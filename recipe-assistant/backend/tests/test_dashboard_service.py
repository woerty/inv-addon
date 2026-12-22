import pytest
from datetime import UTC, datetime, timedelta
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.inventory import InventoryItem, StorageLocation
from app.models.log import InventoryLog
from app.models.tracked_product import TrackedProduct
from app.models.picnic import PicnicProduct
from app.services.dashboard import (
    get_pinned_products,
    get_low_stock,
    get_recent_activity,
    get_consumption_trend,
    get_top_consumers,
    get_category_counts,
    get_restock_costs,
    get_storage_location_counts,
    get_product_detail,
)


async def _seed_basics(db: AsyncSession):
    """Seed inventory items and logs for testing."""
    loc = StorageLocation(name="Kühlschrank")
    db.add(loc)
    await db.flush()

    milk = InventoryItem(
        barcode="111", name="Milch", quantity=3, category="Milchprodukte",
        storage_location_id=loc.id, is_pinned=True,
    )
    butter = InventoryItem(
        barcode="222", name="Butter", quantity=1, category="Milchprodukte",
        storage_location_id=loc.id, is_pinned=False,
    )
    bread = InventoryItem(
        barcode="333", name="Brot", quantity=5, category="Backwaren",
        is_pinned=True,
    )
    db.add_all([milk, butter, bread])
    await db.flush()

    # Tracked product for butter: min=2, so it's low stock (quantity=1)
    tp = TrackedProduct(
        barcode="222", picnic_id="p222", name="Butter",
        min_quantity=2, target_quantity=4,
    )
    db.add(tp)

    # Picnic product for cost lookup
    pp = PicnicProduct(picnic_id="p222", name="Butter", last_price_cents=199)
    db.add(pp)
    await db.flush()

    now = datetime.now(UTC)
    logs = [
        InventoryLog(barcode="111", action="remove", details="quantity: 4 → 3", timestamp=now - timedelta(days=1)),
        InventoryLog(barcode="111", action="remove", details="quantity: 5 → 4", timestamp=now - timedelta(days=3)),
        InventoryLog(barcode="111", action="scan-out", details="quantity: 6 → 5", timestamp=now - timedelta(days=5)),
        InventoryLog(barcode="222", action="remove", details="quantity: 2 → 1", timestamp=now - timedelta(days=2)),
        InventoryLog(barcode="222", action="restock_auto", details="qty→4, cart delta=3", timestamp=now - timedelta(days=10)),
        InventoryLog(barcode="333", action="add", details="quantity: 4 → 5", timestamp=now - timedelta(days=1)),
    ]
    db.add_all(logs)
    await db.commit()
    return {"loc": loc, "milk": milk, "butter": butter, "bread": bread}


@pytest.fixture
async def db(setup_db) -> AsyncSession:
    from tests.conftest import TestingSessionLocal
    async with TestingSessionLocal() as session:
        yield session


async def test_get_pinned_products(db: AsyncSession):
    await _seed_basics(db)
    result = await get_pinned_products(db)
    assert len(result) == 2
    names = {p.name for p in result}
    assert names == {"Milch", "Brot"}


async def test_get_low_stock(db: AsyncSession):
    await _seed_basics(db)
    result = await get_low_stock(db)
    assert len(result) == 1
    assert result[0].barcode == "222"
    assert result[0].quantity == 1
    assert result[0].min_quantity == 2


async def test_get_recent_activity(db: AsyncSession):
    await _seed_basics(db)
    result = await get_recent_activity(db, limit=3)
    assert len(result) == 3
    # Most recent first
    assert result[0].barcode in ("111", "333")


async def test_get_consumption_trend(db: AsyncSession):
    await _seed_basics(db)
    result = await get_consumption_trend(db, days=30)
    assert len(result.labels) > 0
    assert len(result.series) > 0
    # Milchprodukte should have consumption data
    dairy = next((s for s in result.series if s.category == "Milchprodukte"), None)
    assert dairy is not None
    assert sum(dairy.data) >= 4  # 3 milk removes + 1 butter remove


async def test_get_top_consumers(db: AsyncSession):
    await _seed_basics(db)
    result = await get_top_consumers(db, days=30)
    assert len(result) >= 2
    # Milch should be top (3 consumption events)
    assert result[0].barcode == "111"
    assert result[0].count == 3


async def test_get_category_counts(db: AsyncSession):
    await _seed_basics(db)
    result = await get_category_counts(db)
    assert len(result) >= 2
    cats = {r.category: r.inventory_count for r in result}
    assert cats["Milchprodukte"] == 2
    assert cats["Backwaren"] == 1


async def test_get_restock_costs(db: AsyncSession):
    await _seed_basics(db)
    result = await get_restock_costs(db, days=30)
    # 1 restock_auto for butter, delta=3, price=199 cents
    assert result.total_cents == 3 * 199


async def test_get_storage_location_counts(db: AsyncSession):
    await _seed_basics(db)
    result = await get_storage_location_counts(db)
    assert len(result) >= 1
    kuehl = next((s for s in result if s.name == "Kühlschrank"), None)
    assert kuehl is not None
    assert kuehl.item_count == 2  # milk + butter


async def test_get_product_detail(db: AsyncSession):
    await _seed_basics(db)
    result = await get_product_detail(db, barcode="111", days=30)
    assert result.barcode == "111"
    assert result.current_quantity == 3
    assert result.stats.total_consumed == 3
    assert len(result.history) >= 3


# ── What the log says about quantities ──


async def _lines(db: AsyncSession, *lines: tuple, days_ago: int = 20) -> None:
    """Log lines of one product, one a day, the first `days_ago`: action, details, before, after."""
    start = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=days_ago)
    db.add_all(
        InventoryLog(
            barcode="111", action=action, details=details, timestamp=start + timedelta(days=n),
            quantity_before=before, quantity_after=after,
        )
        for n, (action, details, before, after) in enumerate(lines)
    )
    await db.commit()


@pytest.mark.parametrize("details", [
    "expiration_date: — → 2026-12-27",
    "location: Keller → 2. Regal",
    "name: Cola → 7Up; category: Unbekannt → Getränke",
])
async def test_a_change_of_the_item_is_no_quantity(db: AsyncSession, details):
    db.add(InventoryItem(barcode="111", name="7Up", quantity=4))
    await _lines(
        db,
        ("scan-out", "quantity: 6 → 5", 6, 5), ("update", details, 5, 5), ("scan-out", "quantity: 5 → 4", 5, 4),
    )
    result = await get_product_detail(db, barcode="111", days=30)
    assert [h.quantity_after for h in result.history] == [5, 5, 4]
    assert (result.stats.total_consumed, result.stats.avg_per_week) == (2, 0.5)
    assert result.stats.estimated_days_remaining == 60

    # The same when it is the last line before the range, where the counting starts.
    result = await get_product_detail(db, barcode="111", days=19)
    assert (result.stats.total_consumed, len(result.history)) == (1, 1)


@pytest.mark.parametrize("details", ["re-lookup: Cola → 7Up", "Pflege: Cola → 7Up", "name: 3 → 5"])
async def test_a_name_is_no_quantity(db: AsyncSession, details):
    """These lines carry no quantity of their own, not even today."""
    await _lines(db, ("update", details, None, None), ("scan-out", "quantity: 3 → 2", None, None))
    for days in (30, 20):  # in the range, and as the last line before it
        result = await get_product_detail(db, barcode="111", days=days)
        assert [h.quantity_after for h in result.history] == [2]
        assert result.stats.total_consumed == 1  # counted from the 3 of the next line


async def test_old_lines_keep_their_numbers(db: AsyncSession):
    """Every kind of line the add-on has written since its first version, from
    before the log had columns for the quantities."""
    old = [
        ("add", None, []),
        ("scan-in", "new item", [1]),
        ("add", "quantity: 1 → 2", [2]),
        ("scan-in", "qty → 9", [9]),
        ("update", "quantity: 9 → 8", [8]),
        ("remove", "quantity: 8 → 7", [7]),
        ("scan-out", "quantity: 7 → 6", [6]),
        ("update", "re-lookup: Unbekanntes Produkt → Hafermilch", []),
        ("create-custom", "name: Hafermilch", []),
        ("restock_auto", "qty→4, list qty=3", [4]),  # the first auto-restock, before the cart
        ("restock_auto", "qty→3, cart delta=4", [3]),
        ("scan-out", "removed last item", [0]),
        ("remove", "quantity: 0 → -1", []),
        ("delete", "quantity set to 0", []),
        ("delete", None, []),
    ]
    await _lines(db, *((action, details, None, None) for action, details, _ in old))

    result = await get_product_detail(db, barcode="111", days=30)

    assert [h.quantity_after for h in result.history] == [q for _, _, quantity in old for q in quantity]
    assert result.stats.total_consumed == 9
    assert result.stats.times_restocked == 2
    # Each of them as the last line before the range: what came after it is counted from there.
    for n, (_, _, quantity) in enumerate(old[:-1]):
        start = quantity[0] if quantity else None
        after = [q for _, _, later in old[n + 1:] for q in later]
        counted = [start, *after] if start is not None else after
        drops = sum(max(a - b, 0) for a, b in zip(counted, counted[1:]))
        result = await get_product_detail(db, barcode="111", days=20 - n)
        assert result.stats.total_consumed == drops, old[n]


async def test_the_columns_say_more_than_the_text(db: AsyncSession):
    """Lines without a text about the quantity have had columns since migration 012."""
    await _lines(db, ("add", None, 0, 1), ("scan-in", "qty → 4", 1, 4), ("delete", None, 4, 0))
    result = await get_product_detail(db, barcode="111", days=30)
    assert [h.quantity_after for h in result.history] == [1, 4, 0]
    assert result.stats.total_consumed == 4


async def test_units_taken_out_in_one_act_before_the_range(db: AsyncSession):
    """They share one timestamp: the last of them says where the counting starts."""
    before, since = (datetime.now(UTC).replace(tzinfo=None) - timedelta(days=days) for days in (20, 5))
    db.add_all(
        InventoryLog(barcode="111", action="scan-out", timestamp=at, quantity_before=left + 1, quantity_after=left)
        for left, at in ((5, before), (4, before), (3, before), (2, since))
    )
    await db.commit()
    result = await get_product_detail(db, barcode="111", days=10)
    assert result.stats.total_consumed == 1


async def test_what_happened_in_one_act_is_shown_newest_first(db: AsyncSession):
    at = datetime.now(UTC).replace(tzinfo=None)
    db.add_all(
        InventoryLog(barcode="111", action="scan-out", details=f"quantity: {n + 1} → {n}", timestamp=at)
        for n in (2, 1, 0)
    )
    await db.commit()
    activity = await get_recent_activity(db, limit=2)
    assert [entry.details for entry in activity] == ["quantity: 1 → 0", "quantity: 2 → 1"]


async def test_the_counting_starts_at_the_next_known_quantity(db: AsyncSession):
    """The last line before the range doesn't say one, nor does the first one in it."""
    await _lines(
        db,
        ("update", "Pflege: Mlch → Milch", None, None), ("update", "re-lookup: Milch → H-Milch", None, None),
        ("scan-out", "quantity: 6 → 4", 6, 4), ("scan-out", "quantity: 4 → 3", 4, 3),
    )
    result = await get_product_detail(db, barcode="111", days=20)
    assert result.stats.total_consumed == 3
