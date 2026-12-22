"""The assistant's reading tools for the household itself: who lives here and
where things are, what the database holds, what the week plan needs bought,
what is used up how fast, and what the cats eat.

None of them writes. Only get_needs may ask Picnic (for the cart and what is on
its way), and it answers without Picnic too.
"""

from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from rapidfuzz import fuzz
from sqlalchemy import Row, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.models.cat import CatFeeding, CatFood
from app.models.inventory import InventoryItem, StorageLocation
from app.models.log import InventoryLog
from app.models.person import Person
from app.models.picnic import PicnicProduct
from app.models.views import VIEWS, View
from app.schemas.planner import NeedItem, NeedUse
from app.services.assistant.args import (
    CatFoodArgs,
    ConsumptionArgs,
    DescribeSchemaArgs,
    NeedsArgs,
    NoArgs,
)
from app.services.assistant.context import ToolContext, ToolError
from app.services.assistant.limits import (
    MAX_COLUMN_VALUES,
    MAX_CONSUMPTION_CHARS,
    MAX_CONSUMPTION_PRODUCTS,
    MAX_NEEDS_DAYS,
    MAX_PURCHASE_DATES,
    MIN_ESTIMATE_DAYS,
)
from app.services.assistant.picnic_archive import aware
from app.services.assistant.picnic_reads import (
    is_available,
    is_picnic_error,
    picnic_error_text,
)
from app.services.assistant.query import DatabaseUnavailable, json_len, run_select
from app.services.dashboard import CONSUME_ACTIONS
from app.services.inventory_ops import logged_quantities
from app.services.meal_plan import compute_needs, picnic_id_by_barcode
from app.services.picnic.client import PicnicNotConfigured
from app.services.picnic.ean_links import rule_for_barcode
from app.services.picnic.matching import normalize_name

logger = logging.getLogger("assistant.household")

_BERLIN = ZoneInfo("Europe/Berlin")
_WEEKDAYS = ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag")


def _in_berlin(at: datetime) -> datetime:
    """Naive UTC, as the app stores it, in local time."""
    return aware(at).astimezone(_BERLIN)


# --- The household ---


async def get_household(ctx: ToolContext, args: NoArgs) -> dict:
    """Tool get_household: {persons, storage_locations, cat_foods, picnic_configured, today, weekday}."""
    persons = await ctx.db.scalars(select(Person).order_by(Person.name))
    places = await ctx.db.scalars(select(StorageLocation.name).order_by(StorageLocation.name))
    foods = await ctx.db.scalars(select(CatFood).order_by(CatFood.id))
    today = _in_berlin(ctx.now).date()
    return {
        "persons": [{"id": p.id, "name": p.name, "preferences": p.preferences} for p in persons],
        "storage_locations": list(places),
        "cat_foods": [{"name": f.name, "unit": f.unit, "amounts": _amounts(f)} for f in foods],
        "picnic_configured": ctx.picnic is not None,
        "today": today.isoformat(),
        "weekday": _WEEKDAYS[today.weekday()],
    }


def _amounts(food: CatFood) -> list[float]:
    """The amounts offered as buttons; none when the column holds no list of numbers."""
    try:
        return [float(amount) for amount in json.loads(food.amounts)]
    except (ValueError, TypeError):
        return []


# --- The views ---


async def describe_schema(ctx: ToolContext, args: DescribeSchemaArgs) -> dict:
    """Tool describe_schema: per view {rows, dates: {column: [first, last]}, values: {column:
    [the most frequent ones]}}, or {error} for one that cannot be read.

    An error only when there is nothing else to tell.
    """
    known = {view.name: view for view in VIEWS}
    found: dict[str, dict] = {}
    unavailable = ""
    for name in args.views or known:
        if name not in known:
            found[name] = {"error": "Diese Sicht gibt es nicht."}
            continue
        if unavailable:
            found[name] = {"error": unavailable}
            continue
        try:
            found[name] = await _described(ctx.readonly, known[name])
        except DatabaseUnavailable as exc:
            if all("error" in described for described in found.values()):
                raise
            unavailable = str(exc)  # each further try may take seconds
            found[name] = {"error": unavailable}
        except ToolError as exc:
            found[name] = {"error": f"Nicht lesbar: {exc}"}
    if all("error" in described for described in found.values()):
        name, described = next(iter(found.items()))
        raise ToolError(f"Keine der Sichten ist lesbar. {name}: {described['error']}")
    return found


async def _described(engine: AsyncEngine, view: View) -> dict:
    # run_select brings the time limit, the cut cells and the German errors.
    bounds = "".join(f", min({column}), max({column})" for column in view.date_columns)
    (row,) = (await run_select(engine, f"SELECT count(*){bounds} FROM {view.name}")).rows
    values = {}
    for column in view.enum_columns:
        result = await run_select(
            engine,
            f"SELECT {column}, count(*) FROM {view.name} WHERE {column} IS NOT NULL "
            f"GROUP BY {column} ORDER BY count(*) DESC, {column} LIMIT {MAX_COLUMN_VALUES}",
        )
        values[column] = [value for value, _count in result.rows]
    return {
        "rows": row[0],
        "dates": {column: row[1 + 2 * i:3 + 2 * i] for i, column in enumerate(view.date_columns)},
        "values": values,
    }


# --- What the plan needs ---


async def get_needs(ctx: ToolContext, args: NeedsArgs) -> dict:
    """Tool get_needs: {range, items, unlinked, entries_without_dish, note}.

    Counted from today on, as on the planner page: `range` is what was used.
    `packs` is what the planned dishes use, `missing` what is left to buy of it
    in whole packs. Without Picnic, in_cart and incoming are null (unknown, not
    0) and `note` says why.
    """
    if args.end < args.start:
        raise ToolError("Der Zeitraum endet, bevor er anfängt.")
    today = _in_berlin(ctx.now).date()
    if args.end < today:
        raise ToolError("Dieser Zeitraum ist vorbei, dafür ist nichts mehr zu kaufen; "
                        f"heute ist der {today:%d.%m.%Y}.")
    start, notes = args.start, []
    if start < today:
        start = today
        notes.append(f"Gerechnet ab heute ({today:%d.%m.%Y}): Für vergangene Tage ist nichts mehr zu "
                     "kaufen.")
    if (args.end - start).days >= MAX_NEEDS_DAYS:
        raise ToolError(f"Höchstens {MAX_NEEDS_DAYS} Tage auf einmal.")
    cart, incoming, problem = await _cart_and_incoming(ctx)
    if problem:
        notes.append(f"{problem.removesuffix('.')}. Korb und offene Bestellungen sind nicht abgezogen.")
    needs = await compute_needs(
        ctx.db, start, args.end,
        include_proposed=args.include_proposed, cart=cart, incoming=incoming,
    )
    return {
        "range": [start.isoformat(), args.end.isoformat()],
        "items": [_need(item, picnic_read=not problem) for item in needs.items],
        "unlinked": [
            {"name": row.name, "amount": ", ".join(row.amounts), "for": _titles(row.uses)}
            for row in needs.unlinked
        ],
        "entries_without_dish": needs.entries_without_dish,
        "note": " ".join(notes),
    }


async def _cart_and_incoming(ctx: ToolContext) -> tuple[dict[str, int], dict[str, int], str]:
    """Packs in the cart and on their way by picnic_id, and what kept Picnic from telling."""
    if ctx.picnic is None:
        return {}, {}, picnic_error_text(PicnicNotConfigured())
    try:
        return *await ctx.picnic.quantities(ctx.budget, ctx.db), ""
    except ToolError as exc:
        return {}, {}, str(exc)
    except Exception as exc:
        if is_picnic_error(exc):
            return {}, {}, picnic_error_text(exc)
        logger.exception("get_needs: reading the cart and the orders failed")
        return {}, {}, "Beim Lesen von Korb und Bestellungen ist ein Fehler im Add-on aufgetreten."


def _need(item: NeedItem, *, picnic_read: bool) -> dict:
    return {
        "picnic_id": item.picnic_id,
        "name": item.name,
        "unit_quantity": item.unit_quantity,
        "packs": item.packs,
        "stock": item.stock,
        "in_cart": item.in_cart if picnic_read else None,
        "incoming": item.incoming if picnic_read else None,
        "missing": item.missing,
        **_offer(item.price_cents),
        "for": _titles(item.uses),
        "unsure": item.unsure,
    }


def _offer(price_cents: int | None) -> dict:
    """What the catalog says of a product: its last price, and whether Picnic can deliver it."""
    available = is_available(price_cents)
    return {"price_cents": price_cents if available else None, "available": available}


#: Of a product the catalog does not have.
_NOT_KNOWN = {"price_cents": None, "available": None}


def _titles(uses: Iterable[NeedUse]) -> list[str]:
    return list(dict.fromkeys(use.title for use in uses))


# --- Consumption ---

#: Entries that brought something in. restock_auto only filled the cart.
_PURCHASE_ACTIONS = ("scan-in", "add", "import")


@dataclass
class _Product:
    """A Picnic product under all its barcodes, or an article Picnic does not know,
    with what the log says about it inside the window."""

    picnic_id: str | None
    barcodes: set[str] = field(default_factory=set)
    #: Its rows in the inventory: barcode, name, quantity, location.
    articles: list[Row] = field(default_factory=list)
    #: Under which names it was logged, the newest last.
    log_names: list[str] = field(default_factory=list)
    #: The day of its first entry ever, also before the window.
    first_logged: date | None = None
    consumed: int = 0
    bought: int = 0
    purchase_days: set[date] = field(default_factory=set)
    last_consumed: date | None = None

    def add(self, entry: InventoryLog) -> None:
        day = entry.timestamp.date()
        if entry.action in _PURCHASE_ACTIONS:
            self.bought += _packs_bought(entry)
            self.purchase_days.add(day)
        elif packs := _packs_consumed(entry):
            self.consumed += packs
            self.last_consumed = day
        if entry.name:
            self.log_names.append(entry.name)

    @property
    def moved(self) -> int:
        return self.consumed + self.bought

    @property
    def names(self) -> list[str]:
        """Every name it has or had, the best one first."""
        return [*(article.name for article in self.articles), *reversed(self.log_names)] or [
            min(self.barcodes)
        ]


def _packs_bought(entry: InventoryLog) -> int:
    before, after = logged_quantities(entry)
    if before is None or after is None:
        return 1
    return max(1, after - before)


def _packs_consumed(entry: InventoryLog) -> int:
    """The minus button logs the last piece as "delete". Deleting several pieces, or an
    unknown number, is tidying up."""
    before, after = logged_quantities(entry)
    if entry.action == "delete":
        return 1 if before == 1 else 0
    if before is None or after is None:
        return 1
    return max(0, before - after)


async def get_consumption(ctx: ToolContext, args: ConsumptionArgs) -> dict:
    """Tool get_consumption: {days, products, note}, the most active products first.

    Counted from the inventory log of the last `days` days, in packs. Its times
    are local and ctx.now is UTC, which is near enough for days. A product that
    did not move is listed only when `product` names it.
    """
    products = await _products(ctx.db, ctx.now - timedelta(days=args.days))
    if args.product:
        wanted = args.product.casefold()
        products = [p for p in products if (p.moved or p.articles)
                    and any(wanted in name.casefold() for name in p.names)]
        if not products:
            return {"days": args.days, "products": [], "note": (
                f"Kein Artikel mit „{args.product}“ im Namen: weder im Bestand noch im Zeitraum "
                "gekauft oder verbraucht."
            )}
    else:
        products = [p for p in products if p.moved]
    products.sort(key=lambda p: (-p.moved, p.names[0]))

    today = _in_berlin(ctx.now).date()
    shown = products[:MAX_CONSUMPTION_PRODUCTS]
    catalog = await _catalog(ctx.db, (product.picnic_id for product in shown))
    listed = [await _consumption_of(ctx.db, product, catalog.get(product.picnic_id), args.days, today)
              for product in shown]
    while True:
        found = {"days": args.days, "products": listed,
                 "note": _consumption_note(listed, len(products) - len(listed))}
        if json_len(found) <= MAX_CONSUMPTION_CHARS or not listed:
            return found
        listed.pop()


async def _products(db: AsyncSession, since: datetime) -> list[_Product]:
    """Everything in the inventory, or moved since then."""
    owners = await picnic_id_by_barcode(db)
    products: dict[str, _Product] = {}

    def product_of(barcode: str) -> _Product:
        picnic_id = owners.get(barcode)
        product = products.setdefault(picnic_id or barcode, _Product(picnic_id))
        product.barcodes.add(barcode)
        return product

    articles = await db.execute(
        select(InventoryItem.barcode, InventoryItem.name, InventoryItem.quantity,
               StorageLocation.name.label("location"))
        .outerjoin(StorageLocation, StorageLocation.id == InventoryItem.storage_location_id)
        .order_by(InventoryItem.quantity.desc(), InventoryItem.barcode)
    )
    for article in articles:
        product_of(article.barcode).articles.append(article)
    entries = await db.scalars(
        select(InventoryLog)
        .where(InventoryLog.action.in_((*CONSUME_ACTIONS, "delete", *_PURCHASE_ACTIONS)),
               InventoryLog.timestamp >= since)
        .order_by(InventoryLog.timestamp, InventoryLog.id)
    )
    for entry in entries:
        product_of(entry.barcode).add(entry)
    first_entries = await db.execute(
        select(InventoryLog.barcode, func.min(InventoryLog.timestamp)).group_by(InventoryLog.barcode)
    )
    for barcode, first in first_entries:
        product = products.get(owners.get(barcode) or barcode)
        if product is not None:
            product.first_logged = min(first.date(), product.first_logged or date.max)
    return list(products.values())


async def _catalog(db: AsyncSession, picnic_ids: Iterable[str | None]) -> dict[str, Row]:
    """The size of a pack and the last price of these products, by picnic_id."""
    products = await db.execute(
        select(PicnicProduct.picnic_id, PicnicProduct.unit_quantity, PicnicProduct.last_price_cents)
        .where(PicnicProduct.picnic_id.in_({picnic_id for picnic_id in picnic_ids if picnic_id}))
    )
    return {product.picnic_id: product for product in products}


async def _consumption_of(db: AsyncSession, product: _Product, offered: Row | None, days: int,
                          today: date) -> dict:
    """One product of get_consumption. Its name and place are those of the article with the
    most stock, whose barcode is the first; `offered` is its row of the catalog."""
    best = product.articles[0] if product.articles else None
    barcodes = [article.barcode for article in product.articles]
    barcodes += sorted(product.barcodes - set(barcodes))
    # -1 is what taking something out at 0 leaves behind.
    stock = sum(max(0, article.quantity) for article in product.articles)
    purchases = sorted(product.purchase_days)
    between = None
    if len(purchases) > 1:
        between = round((purchases[-1] - purchases[0]).days / (len(purchases) - 1), 1)
    seen = min(days, (today - product.first_logged).days) if product.first_logged else 0
    days_left = None
    if product.consumed and seen >= MIN_ESTIMATE_DAYS:
        days_left = round(stock / (product.consumed / seen), 1)
    rule = None
    for barcode in barcodes:
        if (rule := await rule_for_barcode(db, barcode)) is not None:
            break
    return {
        "barcodes": barcodes,
        "name": product.names[0],
        "picnic_id": product.picnic_id,
        **(_offer(offered.last_price_cents) if offered else _NOT_KNOWN),
        "consumed": product.consumed,
        "bought": product.bought,
        "purchase_dates": [day.isoformat() for day in purchases[-MAX_PURCHASE_DATES:]],
        "avg_days_between_purchases": between,
        "last_consumed": product.last_consumed.isoformat() if product.last_consumed else None,
        "last_bought": purchases[-1].isoformat() if purchases else None,
        "stock": stock,
        "location": best.location if best else None,
        "rule": {"min": rule.min_quantity, "target": rule.target_quantity} if rule else None,
        "days_left_estimate": days_left,
    }


def _consumption_note(listed: list[dict], left_out: int) -> str:
    notes = []
    if left_out:
        notes.append(f"Nur die {len(listed)} Artikel mit den meisten Bewegungen, {left_out} weitere "
                     "fehlen hier; mit product nach einem bestimmten fragen.")
    if any(product["consumed"] and product["days_left_estimate"] is None for product in listed):
        notes.append(f"days_left_estimate fehlt, wo weniger als {MIN_ESTIMATE_DAYS} Tage zu sehen "
                     "sind: zu kurz für eine Schätzung.")
    return " ".join(notes)


# --- The cats ---

#: The category the groomer gives everything for the cats, litter included.
_PET_CATEGORY = "Tierbedarf"
#: What stands for "nobody has sorted this in yet".
_NO_CATEGORY = (None, "", "Unbekannt")
#: Name likeness (0-100) from which an article without a category may be a cat food.
_SIMILAR_FOOD = 80
#: Words for cat food in a normalized name, compounds like "katzenfutter" included.
_CAT_WORDS = re.compile(r"\bkatze|\bcats?\b|\bkitten\b|(nass|trocken)futter\b")


async def get_cat_food(ctx: ToolContext, args: CatFoodArgs) -> dict:
    """Tool get_cat_food: {foods, stock_candidates, incoming_candidates, estimate, note}.

    A feeding names a food, not a product, so what of the stock and the open
    orders belongs to it is a guess by category and name.
    """
    feedings = (await ctx.db.scalars(
        select(CatFeeding)
        .where(CatFeeding.fed_at >= ctx.now - timedelta(days=args.days))
        .order_by(CatFeeding.fed_at, CatFeeding.id)
    )).all()
    foods = {feeding.food for feeding in feedings} | set(await ctx.db.scalars(select(CatFood.name)))
    food_names = {normalize_name(food) for food in foods}
    owners = await picnic_id_by_barcode(ctx.db)
    articles = (await ctx.db.execute(
        select(InventoryItem.barcode, InventoryItem.name, InventoryItem.quantity, InventoryItem.category)
        .order_by(InventoryItem.name)
    )).all()

    incoming, note = [], ""
    if ctx.picnic is not None:
        categories: dict[str, set[str]] = defaultdict(set)  # by picnic_id
        for article in articles:
            if article.barcode in owners and article.category not in _NO_CATEGORY:
                categories[owners[article.barcode]].add(article.category)
        orders = ctx.picnic.cached_orders()  # never asks Picnic
        incoming = [
            {"name": line["name"], "quantity": line["quantity"],
             "delivery_window": [order["slot_start"], order["slot_end"]]}
            for order in orders
            for line in order["items"]
            if _is_cat_food(line["name"], categories.get(line["picnic_id"]), food_names)
        ]
        if not orders:
            note = "Ob etwas unterwegs ist, ist hier gerade nicht bekannt; get_orders fragt Picnic."
    return {
        "foods": _fed(feedings, _in_berlin(ctx.now).date(), args.days),
        "stock_candidates": await _food_in_stock(ctx.db, articles, owners, food_names),
        "incoming_candidates": incoming,
        "estimate": True,
        "note": note,
    }


def _fed(feedings: Iterable[CatFeeding], today: date, days: int) -> list[dict]:
    """Per food and unit what the cats got. Days are days in Berlin."""
    by_food: dict[tuple[str, str], list[CatFeeding]] = defaultdict(list)
    for feeding in feedings:  # oldest first
        by_food[feeding.food, feeding.unit].append(feeding)
    foods = []
    for (food, unit), fed in by_food.items():
        since_first = (today - _in_berlin(fed[0].fed_at).date()).days + 1
        foods.append({
            "name": food,
            "unit": unit,
            "per_day": round(sum(f.amount for f in fed) / max(1, min(days, since_first)), 2),
            "today": round(sum(f.amount for f in fed if _in_berlin(f.fed_at).date() == today), 2),
            "last_fed_local": _in_berlin(fed[-1].fed_at).isoformat(timespec="minutes"),
        })
    return sorted(foods, key=lambda food: (food["name"], food["unit"]))


def _is_cat_food(name: str, categories: set[str] | None, food_names: set[str]) -> bool:
    """Whether an order line may be cat food. The categories its articles have decide;
    without one, its name must hold a food's name or a word for cat food. Mere likeness
    is not enough: "Butter" is much like "Nassfutter"."""
    if categories:
        return _PET_CATEGORY in categories
    name = normalize_name(name)
    return bool(_CAT_WORDS.search(name)) or any(f" {food} " in f" {name} " for food in food_names)


async def _food_in_stock(db: AsyncSession, articles: Iterable[Row], owners: dict[str, str],
                         food_names: set[str]) -> list[dict]:
    """The articles that may be cat food: the pet category first, then those without a
    category that sound like a food."""
    pets = [article for article in articles if article.category == _PET_CATEGORY]
    similar = [
        article for article in articles
        if article.category in _NO_CATEGORY and any(
            fuzz.partial_ratio(food, normalize_name(article.name)) >= _SIMILAR_FOOD
            for food in food_names
        )
    ]
    catalog = await _catalog(db, (owners.get(article.barcode) for article in pets + similar))
    found = []
    for article in pets + similar:
        picnic_id = owners.get(article.barcode)
        offered = catalog.get(picnic_id)
        found.append({
            "barcode": article.barcode,
            "picnic_id": picnic_id,
            "name": article.name,
            "quantity": max(0, article.quantity),
            "unit_quantity": offered.unit_quantity if offered else None,
            **(_offer(offered.last_price_cents) if offered else _NOT_KNOWN),
            "category": article.category,
        })
    return found
