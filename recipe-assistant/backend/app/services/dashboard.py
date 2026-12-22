import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.inventory import InventoryItem, StorageLocation
from app.models.log import InventoryLog
from app.models.tracked_product import TrackedProduct
from app.models.picnic import PicnicProduct
from app.services.inventory_ops import logged_at, utc_text
from app.schemas.dashboard import (
    PinnedProduct,
    LowStockItem,
    ActivityEntry,
    ConsumptionTrend,
    TrendSeries,
    TopConsumer,
    CategoryCount,
    RestockCosts,
    WeeklyCost,
    StorageLocationCount,
    ProductDetailResponse,
    ProductHistoryEntry,
    ProductStats,
)
from app.services.inventory_ops import logged_quantities

CONSUME_ACTIONS = ("remove", "scan-out")

# ── Category normalisation ──────────────────────────────────────────
CATEGORY_MAP = [
    (["milch", "dairy", "milk", "käse", "cheese", "yogurt", "joghurt", "butter", "sahne", "cream", "quark"], "Milchprodukte"),
    (["fleisch", "meat", "wurst", "sausage", "chicken", "huhn", "rind", "beef", "schwein", "pork", "poultry", "geflügel"], "Fleisch & Wurst"),
    (["brot", "bread", "back", "gebäck", "pastry", "toast", "brötchen"], "Backwaren"),
    (["getränk", "beverage", "drink", "juice", "saft", "wasser", "water", "cola", "limo", "bier", "beer", "wein", "wine", "coffee", "kaffee", "tea", "tee"], "Getränke"),
    (["obst", "fruit", "gemüse", "vegetable", "salat", "salad", "tomate", "apfel", "banana", "karotte"], "Obst & Gemüse"),
    (["nudel", "pasta", "reis", "rice", "mehl", "flour", "zucker", "sugar", "öl", "oil", "essig", "vinegar", "gewürz", "spice", "sauce", "senf", "ketchup", "dressing"], "Vorratshaltung"),
    (["snack", "chip", "schoko", "chocolate", "candy", "süß", "sweet", "cookie", "keks", "riegel", "bar", "eis", "ice cream", "gummi"], "Snacks & Süßes"),
    (["tiefkühl", "frozen", "pizza", "fertig", "convenience"], "Tiefkühl & Fertig"),
    (["eier", "egg"], "Eier"),
    (["reinig", "clean", "wasch", "spül", "seife", "soap", "toilet", "hygien", "zahnpasta", "shampoo", "dusch"], "Haushalt & Hygiene"),
    (["tier", "pet", "hund", "katze", "dog", "cat", "futter"], "Tierbedarf"),
]


def _normalize_category(raw: str | None) -> str:
    if not raw or raw == "Unbekannt":
        return "Sonstiges"
    lower = raw.lower()
    for keywords, label in CATEGORY_MAP:
        for kw in keywords:
            if kw in lower:
                return label
    return "Sonstiges"


async def get_pinned_products(db: AsyncSession) -> list[PinnedProduct]:
    query = (
        select(
            InventoryItem.barcode,
            InventoryItem.name,
            InventoryItem.quantity,
            InventoryItem.image_url,
            TrackedProduct.min_quantity,
        )
        .outerjoin(TrackedProduct, InventoryItem.barcode == TrackedProduct.barcode)
        .where(InventoryItem.is_pinned == True)  # noqa: E712
        .order_by(InventoryItem.name)
    )
    rows = (await db.execute(query)).all()
    return [
        PinnedProduct(
            barcode=r.barcode,
            name=r.name,
            quantity=r.quantity,
            min_quantity=r.min_quantity,
            image_url=r.image_url,
        )
        for r in rows
    ]


async def get_low_stock(db: AsyncSession) -> list[LowStockItem]:
    query = (
        select(
            InventoryItem.barcode,
            InventoryItem.name,
            InventoryItem.quantity,
            TrackedProduct.min_quantity,
        )
        .join(TrackedProduct, InventoryItem.barcode == TrackedProduct.barcode)
        .where(InventoryItem.quantity < TrackedProduct.min_quantity)
        .order_by(
            (InventoryItem.quantity * 1.0 / TrackedProduct.min_quantity).asc()
        )
    )
    rows = (await db.execute(query)).all()
    return [
        LowStockItem(
            barcode=r.barcode,
            name=r.name,
            quantity=r.quantity,
            min_quantity=r.min_quantity,
        )
        for r in rows
    ]


#: Several units taken out in one act share a timestamp; only the id says which came last.
_NEWEST_FIRST = (InventoryLog.timestamp.desc(), InventoryLog.id.desc())


async def get_recent_activity(
    db: AsyncSession, limit: int = 15
) -> list[ActivityEntry]:
    query = (
        select(
            InventoryLog.action,
            InventoryLog.barcode,
            InventoryLog.details,
            InventoryLog.quantity_before,
            InventoryLog.quantity_after,
            logged_at(db).label("at"),
            InventoryItem.name,
            InventoryLog.name.label("logged_name"),  # still there when the article is gone
        )
        .outerjoin(InventoryItem, InventoryLog.barcode == InventoryItem.barcode)
        .order_by(*_NEWEST_FIRST)
        .limit(limit)
    )
    rows = (await db.execute(query)).all()
    return [
        ActivityEntry(
            action=r.action,
            barcode=r.barcode,
            product_name=r.name or r.logged_name or r.barcode,
            details=r.details,
            timestamp=utc_text(r.at),
            quantity_before=r.quantity_before,
            quantity_after=r.quantity_after,
        )
        for r in rows
    ]


def _week_label(dt: datetime) -> str:
    iso = dt.isocalendar()
    return f"KW{iso.week:02d}"


async def get_consumption_trend(
    db: AsyncSession, days: int = 30
) -> ConsumptionTrend:
    since = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=days)
    query = (
        select(
            InventoryLog.timestamp,
            InventoryItem.category,
        )
        .join(InventoryItem, InventoryLog.barcode == InventoryItem.barcode)
        .where(
            InventoryLog.action.in_(CONSUME_ACTIONS),
            InventoryLog.timestamp >= since,
        )
        .order_by(InventoryLog.timestamp)
    )
    rows = (await db.execute(query)).all()

    # Build daily buckets keyed by ISO date string (YYYY-MM-DD)
    day_set: dict[str, int] = {}
    cat_day: dict[str, dict[str, int]] = {}
    for r in rows:
        day = r.timestamp.strftime("%Y-%m-%d")
        if day not in day_set:
            day_set[day] = len(day_set)
        norm_cat = _normalize_category(r.category)
        cat_day.setdefault(norm_cat, {})
        cat_day[norm_cat][day] = cat_day[norm_cat].get(day, 0) + 1

    labels = sorted(day_set.keys())
    series = []
    for cat, day_counts in sorted(cat_day.items()):
        data = [day_counts.get(d, 0) for d in labels]
        series.append(TrendSeries(category=cat, data=data))

    return ConsumptionTrend(labels=labels, series=series)


async def get_top_consumers(
    db: AsyncSession, days: int = 30, limit: int = 10
) -> list[TopConsumer]:
    since = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=days)

    # Total counts
    count_q = (
        select(
            InventoryLog.barcode,
            func.count().label("cnt"),
        )
        .where(
            InventoryLog.action.in_(CONSUME_ACTIONS),
            InventoryLog.timestamp >= since,
        )
        .group_by(InventoryLog.barcode)
        .order_by(func.count().desc())
        .limit(limit)
    )
    count_rows = (await db.execute(count_q)).all()
    if not count_rows:
        return []

    barcodes = [r.barcode for r in count_rows]
    count_map = {r.barcode: r.cnt for r in count_rows}

    # Get names
    name_q = select(InventoryItem.barcode, InventoryItem.name).where(
        InventoryItem.barcode.in_(barcodes)
    )
    name_map = {r.barcode: r.name for r in (await db.execute(name_q)).all()}

    # Sparkline data: split time range into 4 buckets
    bucket_size = max(days // 4, 1)
    now = datetime.now(UTC).replace(tzinfo=None)

    result = []
    for bc in barcodes:
        sparkline = []
        for i in range(4):
            bucket_end = now - timedelta(days=i * bucket_size)
            bucket_start = now - timedelta(days=(i + 1) * bucket_size)
            sq = (
                select(func.count())
                .where(
                    InventoryLog.barcode == bc,
                    InventoryLog.action.in_(CONSUME_ACTIONS),
                    InventoryLog.timestamp >= bucket_start,
                    InventoryLog.timestamp < bucket_end,
                )
            )
            cnt = (await db.execute(sq)).scalar() or 0
            sparkline.append(cnt)
        sparkline.reverse()  # oldest first

        result.append(
            TopConsumer(
                barcode=bc,
                name=name_map.get(bc, bc),
                count=count_map[bc],
                sparkline=sparkline,
            )
        )

    return result


async def get_category_counts(db: AsyncSession) -> list[CategoryCount]:
    query = (
        select(
            InventoryItem.category,
            func.count().label("cnt"),
        )
        .group_by(InventoryItem.category)
    )
    rows = (await db.execute(query)).all()

    # Normalize raw OpenFoodFacts categories and re-aggregate
    merged: dict[str, int] = {}
    for r in rows:
        norm = _normalize_category(r.category)
        merged[norm] = merged.get(norm, 0) + r.cnt

    return sorted(
        [CategoryCount(category=cat, inventory_count=cnt, on_order_count=0) for cat, cnt in merged.items()],
        key=lambda c: c.inventory_count,
        reverse=True,
    )


def _parse_restock_delta(details: str | None) -> int:
    """Parse cart delta from restock_auto log details like 'qty->4, cart delta=3'."""
    if not details:
        return 1
    m = re.search(r"cart delta=(\d+)", details)
    return int(m.group(1)) if m else 1


async def get_restock_costs(
    db: AsyncSession, days: int = 30
) -> RestockCosts:
    since = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=days)
    previous_since = since - timedelta(days=days)

    # Current period
    query = (
        select(InventoryLog.barcode, InventoryLog.details, InventoryLog.timestamp)
        .where(
            InventoryLog.action == "restock_auto",
            InventoryLog.timestamp >= since,
        )
    )
    rows = (await db.execute(query)).all()

    # Get prices for all barcodes involved
    barcodes = list({r.barcode for r in rows})
    price_map: dict[str, int] = {}
    if barcodes:
        price_q = (
            select(TrackedProduct.barcode, PicnicProduct.last_price_cents)
            .join(PicnicProduct, TrackedProduct.picnic_id == PicnicProduct.picnic_id)
            .where(TrackedProduct.barcode.in_(barcodes))
        )
        for r in (await db.execute(price_q)).all():
            if r.last_price_cents is not None:
                price_map[r.barcode] = r.last_price_cents

    total_cents = 0
    week_costs: dict[str, int] = {}
    for r in rows:
        delta = _parse_restock_delta(r.details)
        cost = delta * price_map.get(r.barcode, 0)
        total_cents += cost
        wk = _week_label(r.timestamp)
        week_costs[wk] = week_costs.get(wk, 0) + cost

    # Previous period
    prev_query = (
        select(InventoryLog.barcode, InventoryLog.details)
        .where(
            InventoryLog.action == "restock_auto",
            InventoryLog.timestamp >= previous_since,
            InventoryLog.timestamp < since,
        )
    )
    prev_rows = (await db.execute(prev_query)).all()
    prev_total = sum(
        _parse_restock_delta(r.details) * price_map.get(r.barcode, 0)
        for r in prev_rows
    )

    weekly = sorted(
        [WeeklyCost(week=wk, cents=c) for wk, c in week_costs.items()],
        key=lambda w: w.week,
    )

    return RestockCosts(
        total_cents=total_cents,
        previous_period_cents=prev_total,
        weekly=weekly,
    )


async def get_storage_location_counts(
    db: AsyncSession,
) -> list[StorageLocationCount]:
    query = (
        select(
            StorageLocation.name,
            func.count(InventoryItem.id).label("cnt"),
        )
        .join(InventoryItem, StorageLocation.id == InventoryItem.storage_location_id)
        .group_by(StorageLocation.name)
        .order_by(func.count(InventoryItem.id).desc())
    )
    rows = (await db.execute(query)).all()
    return [
        StorageLocationCount(name=r.name, item_count=r.cnt)
        for r in rows
    ]


def _stock_after(entry: InventoryLog) -> int | None:
    """What was left after `entry`; None when it doesn't say, or says less than
    nothing (the scan page used to count an empty row down to -1)."""
    _, after = logged_quantities(entry)
    return after if after is not None and after >= 0 else None


async def get_product_detail(
    db: AsyncSession, barcode: str, days: int = 30
) -> ProductDetailResponse:
    since = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=days)

    # Get current item
    item = (
        await db.execute(
            select(InventoryItem).where(InventoryItem.barcode == barcode)
        )
    ).scalar_one_or_none()

    name = item.name if item else barcode
    current_qty = item.quantity if item else 0

    # Get tracked product for min_quantity
    tp = (
        await db.execute(
            select(TrackedProduct.min_quantity).where(TrackedProduct.barcode == barcode)
        )
    ).scalar_one_or_none()

    # Get the last log entry BEFORE the range to know starting quantity
    pre_log_q = (
        select(InventoryLog)
        .where(
            InventoryLog.barcode == barcode,
            InventoryLog.timestamp < since,
        )
        .order_by(*_NEWEST_FIRST)
        .limit(1)
    )
    pre_log = (await db.execute(pre_log_q)).scalars().first()

    # Get all logs in range
    logs_q = (
        select(InventoryLog, logged_at(db).label("at"))
        .where(
            InventoryLog.barcode == barcode,
            InventoryLog.timestamp >= since,
        )
        .order_by(InventoryLog.timestamp, InventoryLog.id)
    )
    logged = (await db.execute(logs_q)).all()
    logs = [log for log, _ in logged]
    stock = [(log, at, after) for log, at in logged if (after := _stock_after(log)) is not None]

    # Build history: one data point per day (end-of-day quantity).
    # Multiple events on the same day collapse into the last known quantity.
    daily_qty: dict[str, tuple[str, int, str]] = {}  # date -> (iso_ts, qty, action)
    for log, at, qty_after in stock:
        day = log.timestamp.strftime("%Y-%m-%d")
        # Keep latest entry per day (logs are ordered by timestamp)
        daily_qty[day] = (utc_text(at), qty_after, log.action)

    history = [
        ProductHistoryEntry(timestamp=ts, quantity_after=qty, action=act)
        for ts, qty, act in daily_qty.values()
    ]

    # Stats: calculate gross consumption by summing all quantity drops
    # between consecutive log entries. Restocks (quantity increases) are ignored,
    # so the rate reflects actual usage, not net change.
    all_qty = []

    # Seed with starting quantity (before the first change in range). The last
    # log before the range says it; if there is none, or it is about something
    # else, the first one in the range that knows a quantity.
    start_qty_val = _stock_after(pre_log) if pre_log else None
    if start_qty_val is None and stock:
        start_qty_val, _ = logged_quantities(stock[0][0])
    if start_qty_val is not None:
        all_qty.append(start_qty_val)
    all_qty.extend(after for _, _, after in stock)

    consumed = 0
    for i in range(1, len(all_qty)):
        drop = all_qty[i - 1] - all_qty[i]
        if drop > 0:  # only count decreases, ignore restocks
            consumed += drop

    restocked = sum(1 for log in logs if log.action == "restock_auto")

    days_in_range = max(days, 1)
    avg_per_week = consumed / days_in_range * 7

    # Cost
    cost_cents = 0
    if restocked > 0:
        price_q = (
            select(PicnicProduct.last_price_cents)
            .join(TrackedProduct, TrackedProduct.picnic_id == PicnicProduct.picnic_id)
            .where(TrackedProduct.barcode == barcode)
        )
        price = (await db.execute(price_q)).scalar_one_or_none()
        if price:
            for log in logs:
                if log.action == "restock_auto":
                    delta = _parse_restock_delta(log.details)
                    cost_cents += delta * price

    # Estimated days remaining
    estimated_days = None
    if avg_per_week > 0 and current_qty > 0:
        estimated_days = round(current_qty / avg_per_week * 7, 1)

    return ProductDetailResponse(
        barcode=barcode,
        name=name,
        current_quantity=current_qty,
        min_quantity=tp,
        history=history,
        stats=ProductStats(
            total_consumed=consumed,
            avg_per_week=round(avg_per_week, 1),
            times_restocked=restocked,
            total_cost_cents=cost_cents,
            estimated_days_remaining=estimated_days,
        ),
    )
