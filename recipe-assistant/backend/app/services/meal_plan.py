"""Meal planner logic: dishes, the week plan, and what the plan needs bought.

The need is counted in whole packs of Picnic products, because that is what
the inventory counts: every non-staple ingredient of a planned dish adds its
packs (scaled to the portions cooked), the sum per product is rounded up, and
stock, cart and open orders are taken off. An ingredient without a Picnic
product can't be counted; it is reported separately so someone can link it.

Routers own the transaction: nothing here commits.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime

from rapidfuzz import fuzz
from sqlalchemy import CompoundSelect, case, delete, func, select, union, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.inventory import InventoryItem
from app.models.meal_plan import (
    SLOTS,
    Dish,
    DishIngredient,
    MealPlanEntry,
    meal_plan_entry_persons,
)
from app.models.person import Person
from app.models.picnic import PicnicEanLink, PicnicProduct
from app.models.tracked_product import TrackedProduct
from app.schemas.planner import (
    DishIn,
    EntryOut,
    LinkSuggestion,
    NeedItem,
    NeedUse,
    StockHint,
    UnlinkedNeed,
)
from app.services.custom_products import SYNTHETIC_BARCODE_PREFIX
from app.services.picnic.catalog import picnic_image_url
from app.services.picnic.matching import ingredient_key, normalize_name

#: Name likeness (0-100) from which stock counts as "sounds like the ingredient".
SIMILAR_STOCK = 88
#: Likeness from which a cached Picnic product is offered for an ingredient.
SUGGESTION_CUTOFF = 75
MAX_SUGGESTIONS = 6


class PlanError(ValueError):
    """A request the plan can't carry out; the router answers 4xx with the text."""


class UnknownPerson(PlanError):
    """A person id nobody in the household has."""


# --- Plan entries ---


def entry_out(entry: MealPlanEntry) -> EntryOut:
    return EntryOut(
        id=entry.id,
        day=entry.day,
        slot=entry.slot,
        position=entry.position,
        dish_id=entry.dish_id,
        title=entry.title,
        note=entry.note,
        servings=entry.servings,
        proposed=entry.proposed,
        person_ids=[p.id for p in entry.persons],
    )


def _plan_order(entry: MealPlanEntry) -> tuple:
    slot = SLOTS.index(entry.slot) if entry.slot in SLOTS else len(SLOTS)
    return (entry.day, slot, entry.position, entry.id)


async def load_range(db: AsyncSession, start: date, end: date) -> list[MealPlanEntry]:
    rows = (
        await db.execute(
            select(MealPlanEntry).where(MealPlanEntry.day >= start, MealPlanEntry.day <= end)
        )
    ).scalars().all()
    return sorted(rows, key=_plan_order)


async def resolve_persons(db: AsyncSession, ids: Iterable[int] | None) -> list[Person]:
    """The persons for `ids`; None means the whole household."""
    if ids is None:
        return list((await db.execute(select(Person).order_by(Person.name))).scalars())
    wanted = set(ids)
    if not wanted:
        return []
    found = list(
        (await db.execute(select(Person).where(Person.id.in_(wanted)).order_by(Person.name))).scalars()
    )
    if len(found) != len(wanted):
        raise UnknownPerson("Unbekannte Person")
    return found


async def _cell(db: AsyncSession, day: date, slot: str) -> list[MealPlanEntry]:
    rows = (
        await db.execute(
            select(MealPlanEntry).where(MealPlanEntry.day == day, MealPlanEntry.slot == slot)
        )
    ).scalars().all()
    return sorted(rows, key=lambda e: (e.position, e.id))


async def place_entry(
    db: AsyncSession, entry: MealPlanEntry, day: date, slot: str, index: int | None = None
) -> None:
    """Put `entry` into the cell at `index` (None = the end) and renumber it."""
    # Day and slot first: reading the cell flushes a new entry, which needs both.
    entry.day, entry.slot = day, slot
    others = [e for e in await _cell(db, day, slot) if e is not entry]
    at = len(others) if index is None else min(index, len(others))
    for position, item in enumerate([*others[:at], entry, *others[at:]]):
        item.position = position


async def cleanup_drafts(db: AsyncSession) -> None:
    """Delete draft dishes no entry uses any more."""
    await db.flush()
    used = select(MealPlanEntry.dish_id).where(MealPlanEntry.dish_id.is_not(None))
    orphans = (
        await db.execute(select(Dish).where(Dish.draft.is_(True), Dish.id.not_in(used)))
    ).scalars().all()
    for dish in orphans:
        await db.delete(dish)


async def remove_person_from_plan(db: AsyncSession, person_id: int) -> None:
    """Unlink a person about to be deleted (the DB cascade is Postgres-only)."""
    await db.execute(
        delete(meal_plan_entry_persons).where(meal_plan_entry_persons.c.person_id == person_id)
    )


# --- Dishes ---


async def _known_links(db: AsyncSession) -> dict[str, DishIngredient]:
    """ingredient_key -> an ingredient of that name already linked to Picnic.

    Not a staple: nothing is bought for it, and undoing or changing the link
    of its name leaves its product as it is.
    """
    rows = (
        await db.execute(
            select(DishIngredient)
            .where(DishIngredient.picnic_id.is_not(None), DishIngredient.staple.is_(False))
            .order_by(DishIngredient.id)
        )
    ).scalars().all()
    return {ingredient_key(row.name): row for row in rows}


#: link_state a copied link gets, by the state of the ingredient it is copied
#: from. A person's link turns into the groomer's: undo may take the copy back.
_COPIED_STATE = {"manual": "auto", "auto": "auto", "unsure": "unsure"}


async def apply_dish(db: AsyncSession, dish: Dish, data: DishIn, *, autolink: bool = True) -> None:
    """Overwrite `dish` with `data`.

    An ingredient that comes without a Picnic product takes the one another
    dish already uses for the same name, so a link is made once per household,
    unless it comes as "none": a person removed the product on purpose.
    Each ingredient gets its link_state; "new" ones wait for the groomer.
    """
    known = await _known_links(db) if autolink else {}
    dish.name = data.name
    dish.description = data.description.strip()
    dish.instructions = data.instructions.strip()
    dish.servings = data.servings
    ingredients = []
    for position, item in enumerate(data.ingredients):
        picnic_id, picnic_name, packs = item.picnic_id, item.picnic_name, item.packs
        if item.staple:
            state = "none"
        elif picnic_id is not None:
            # "new" with a product: the packs still wait for the groomer.
            state = item.link_state if item.link_state in ("auto", "unsure", "manual", "new") else "manual"
        elif item.link_state == "none":
            # "No product" was decided (removed by hand, or nothing found): no
            # copy from another dish, and the groomer leaves it alone.
            state = "none"
        elif (match := known.get(ingredient_key(item.name))) is not None:
            picnic_id, picnic_name = match.picnic_id, match.picnic_name
            # The other dish's packs only fit when it uses the same amount;
            # otherwise the groomer estimates them.
            if match.amount == item.amount:
                packs = match.packs
                state = _COPIED_STATE.get(match.link_state, "new")
            else:
                packs, state = 1.0, "new"
        else:
            state = "new"
        ingredients.append(
            DishIngredient(
                position=position,
                name=item.name,
                amount=item.amount,
                staple=item.staple,
                picnic_id=picnic_id,
                picnic_name=picnic_name if picnic_id else None,
                packs=packs,
                link_state=state,
            )
        )
    dish.ingredients = ingredients


async def delete_dish(db: AsyncSession, dish: Dish) -> None:
    """Delete the dish; plan entries keep their title and lose the link.

    They count as groomed: the dish was deleted on purpose, so the groomer
    must not make it again for them. A new title reopens an entry.
    """
    await db.execute(
        update(MealPlanEntry)
        .where(MealPlanEntry.dish_id == dish.id)
        .values(dish_id=None, groomed_at=datetime.now(UTC).replace(tzinfo=None))
    )
    await db.delete(dish)


async def link_ingredient(
    db: AsyncSession,
    ingredient: DishIngredient,
    picnic_id: str | None,
    picnic_name: str | None,
    packs: float,
    *,
    same_name: bool,
) -> int:
    """Set (or clear) the Picnic product by hand; returns how many ingredients changed.

    A person decided, so the groomer leaves these ingredients alone from now
    on: "manual" with a product, "none" without. Other ingredients of the same
    name but another amount get the product and stay "new": the groomer then
    only estimates their packs (it never takes an inherited product away).
    """
    targets = [ingredient]
    if same_name and picnic_id is not None:
        key = ingredient_key(ingredient.name)
        others = (
            await db.execute(
                select(DishIngredient).where(
                    DishIngredient.picnic_id.is_(None),
                    DishIngredient.staple.is_(False),
                    DishIngredient.id != ingredient.id,
                )
            )
        ).scalars().all()
        targets += [o for o in others if ingredient_key(o.name) == key]
    for target in targets:
        target.picnic_id = picnic_id
        target.picnic_name = picnic_name if picnic_id else None
        if target is ingredient or target.amount == ingredient.amount:
            target.packs = packs
            target.link_state = "manual" if picnic_id else "none"
        else:
            target.link_state = "new"
    return len(targets)


async def link_suggestions(db: AsyncSession, name: str) -> list[LinkSuggestion]:
    """Picnic products for an ingredient name, from what is already known:
    the product other dishes use for it, then look-alikes in the catalog
    cache (everything ever ordered or searched). No request to Picnic."""
    key = normalize_name(name)
    if not key:
        return []
    products = (await db.execute(select(PicnicProduct))).scalars().all()
    by_id = {p.picnic_id: p for p in products}

    def suggestion(picnic_id: str, fallback: str, used_before: bool) -> LinkSuggestion:
        product = by_id.get(picnic_id)
        return LinkSuggestion(
            picnic_id=picnic_id,
            name=product.name if product else fallback,
            unit_quantity=product.unit_quantity if product else None,
            image_url=picnic_image_url(product.image_id) if product and product.image_id else None,
            price_cents=product.last_price_cents if product else None,
            used_before=used_before,
        )

    result: list[LinkSuggestion] = []
    seen: set[str] = set()
    known = (await _known_links(db)).get(ingredient_key(name))
    if known is not None and known.picnic_id:
        result.append(suggestion(known.picnic_id, known.picnic_name or name, True))
        seen.add(known.picnic_id)

    scored = []
    for product in products:
        if product.picnic_id in seen:
            continue
        score = _likeness(key, normalize_name(product.name))
        if score >= SUGGESTION_CUTOFF:
            scored.append((score, product))
    scored.sort(key=lambda pair: (-pair[0], pair[1].name))
    for _score, product in scored[: MAX_SUGGESTIONS - len(result)]:
        result.append(suggestion(product.picnic_id, product.name, False))
    return result


# --- Shopping need ---


# Plurals the ending rule in _singular() cannot reach.
_IRREGULAR_PLURALS = {"eier": "ei", "äpfel": "apfel", "nüsse": "nuss"}


def _singular(word: str) -> str:
    """A word without its plural ending, crudely: "zitronen", "zitrone" -> "zitron".

    Not a stemmer -- just enough that a recipe's "1 Zitrone" finds the shop's
    "Zitronen". Short words are left alone ("reis", "wein", "eis").
    """
    if word in _IRREGULAR_PLURALS:
        return _IRREGULAR_PLURALS[word]
    for ending in ("s", "n", "e"):
        if word.endswith(ending) and len(word) > 4:
            word = word[:-1]
    return word


def _likeness(ingredient: str, product: str) -> float:
    """How much a product name sounds like an ingredient name (both normalized).

    The ingredient as a whole word, or as the end of a compound ("milch" in
    "vollmilch"), counts fully; otherwise the token overlap decides. Singular
    and plural count as the same word.
    """
    ingredient = " ".join(_singular(token) for token in ingredient.split())
    product = " ".join(_singular(token) for token in product.split())
    if not ingredient or not product:
        return 0.0
    if len(ingredient) >= 4 and any(token.endswith(ingredient) for token in product.split()):
        return 100.0
    return fuzz.token_set_ratio(ingredient, product)


def entry_portions(entry: MealPlanEntry) -> float:
    """Portions cooked for an entry: set by hand, else one per person eating."""
    if entry.servings:
        return float(entry.servings)
    if entry.persons:
        return float(len(entry.persons))
    return float(entry.dish.servings) if entry.dish else 1.0


#: (barcode, picnic_id) columns by which a barcode belongs to a Picnic
#: product, strongest first: its stored EAN link, the catalog's EAN pairing,
#: a restock rule on it; last a placeholder, which names its product itself.
_PRODUCT_SOURCES = (
    (PicnicEanLink.ean, PicnicEanLink.picnic_id),
    (PicnicProduct.ean, PicnicProduct.picnic_id),
    (TrackedProduct.barcode, TrackedProduct.picnic_id),
    (InventoryItem.barcode, case((
        InventoryItem.barcode.startswith(SYNTHETIC_BARCODE_PREFIX),
        func.substr(InventoryItem.barcode, len(SYNTHETIC_BARCODE_PREFIX) + 1),
    ))),
)


async def picnic_id_by_barcode(
    db: AsyncSession, picnic_ids: Iterable[str] | None = None
) -> dict[str, str]:
    """The Picnic product each barcode belongs to; with `picnic_ids`, only these products.

    A barcode belongs to a product through its stored EAN link, the catalog's
    EAN pairing, or a restock rule on it -- the same sources the restock uses. What a
    delivery brought without an EAN belongs to the product it is named after.
    To one only, whichever products are asked about: the catalog may still pair
    milk with what is linked to butter.
    """
    if picnic_ids is None:
        return await _owners(db)
    ids = set(picnic_ids)
    # Everything any source knows about the barcodes that one of them pairs with these.
    asked = union(*(
        select(barcode_column).where(picnic_column.in_(ids), barcode_column.is_not(None))
        for barcode_column, picnic_column in _PRODUCT_SOURCES
    ))
    owners = await _owners(db, asked)
    return {barcode: picnic_id for barcode, picnic_id in owners.items() if picnic_id in ids}


async def _owners(db: AsyncSession, barcodes: CompoundSelect | list[str] | None = None) -> dict[str, str]:
    """picnic_id_by_barcode for these barcodes, or for all."""
    owners: dict[str, str] = {}
    for barcode_column, picnic_column in _PRODUCT_SOURCES:  # earlier sources win
        query = select(barcode_column, picnic_column).where(
            picnic_column.is_not(None), barcode_column.is_not(None)
        )
        if barcodes is not None:
            query = query.where(barcode_column.in_(barcodes))
        if barcode_column is PicnicProduct.ean:  # may be several, see catalog.get_product_by_ean
            query = query.order_by(PicnicProduct.last_seen.desc())
        for barcode, picnic_id in (await db.execute(query)).all():
            owners.setdefault(barcode, picnic_id)
    return owners


async def stock_by_picnic_id(
    db: AsyncSession, picnic_ids: Iterable[str]
) -> tuple[dict[str, int], set[str]]:
    """Packs in the house per Picnic product, and the barcodes counted for it
    (picnic_id_by_barcode)."""
    ids = set(picnic_ids)
    if not ids:
        return {}, set()
    owner = await picnic_id_by_barcode(db, ids)
    stock: dict[str, int] = defaultdict(int)
    if owner:
        rows = await db.execute(
            select(InventoryItem.barcode, InventoryItem.quantity).where(
                InventoryItem.barcode.in_(owner), InventoryItem.quantity > 0
            )
        )
        for barcode, quantity in rows.all():
            stock[owner[barcode]] += quantity
    return dict(stock), set(owner)


async def counted_picnic_id(db: AsyncSession, barcode: str) -> str | None:
    """picnic_id_by_barcode for one barcode, None without a product."""
    return (await _owners(db, [barcode])).get(barcode)


def _similar_stock(
    names: Iterable[str], inventory: list[tuple[str, str, int]], counted: set[str]
) -> list[StockHint]:
    """Inventory rows that sound like one of `names` and were not counted."""
    keys = [k for k in {normalize_name(n) for n in names} if len(k) >= 3]
    hints = [
        StockHint(name=name, quantity=quantity)
        for barcode, name, quantity in inventory
        if barcode not in counted
        and any(_likeness(key, normalize_name(name)) >= SIMILAR_STOCK for key in keys)
    ]
    hints.sort(key=lambda h: (-h.quantity, h.name))
    return hints[:3]


async def _equivalent_stock(db: AsyncSession, picnic_ids: Iterable[str]) -> dict[str, list[StockHint]]:
    """Per product, the rows in stock that count as it through a groomer's
    "counts as" link (stock_by_picnic_id counts every linked barcode)."""
    ids = set(picnic_ids)
    if not ids:
        return {}
    rows = await db.execute(
        select(PicnicEanLink.picnic_id, InventoryItem.name, InventoryItem.quantity)
        .join(InventoryItem, InventoryItem.barcode == PicnicEanLink.ean)
        .where(PicnicEanLink.source == "equivalent", PicnicEanLink.picnic_id.in_(ids),
               InventoryItem.quantity > 0)
        .order_by(InventoryItem.quantity.desc(), InventoryItem.name)
    )
    hints: dict[str, list[StockHint]] = defaultdict(list)
    for picnic_id, name, quantity in rows.all():
        hints[picnic_id].append(StockHint(name=name, quantity=quantity))
    return hints


@dataclass
class Needs:
    items: list[NeedItem] = field(default_factory=list)
    unlinked: list[UnlinkedNeed] = field(default_factory=list)
    entries: int = 0
    entries_without_dish: int = 0


async def compute_needs(
    db: AsyncSession,
    start: date,
    end: date,
    *,
    include_proposed: bool = False,
    cart: dict[str, int] | None = None,
    incoming: dict[str, int] | None = None,
) -> Needs:
    """What the plan from `start` to `end` needs, against stock, cart and orders."""
    cart, incoming = cart or {}, incoming or {}
    needs = Needs()
    packs: dict[str, float] = defaultdict(float)
    uses: dict[str, list[NeedUse]] = defaultdict(list)
    names: dict[str, set[str]] = defaultdict(set)
    fallback_name: dict[str, str] = {}
    unsure: set[str] = set()
    unlinked: dict[str, UnlinkedNeed] = {}

    for entry in await load_range(db, start, end):
        if entry.proposed and not include_proposed:
            continue
        if entry.dish is None:
            needs.entries_without_dish += 1
            continue
        needs.entries += 1
        factor = entry_portions(entry) / max(1, entry.dish.servings)
        for ingredient in entry.dish.ingredients:
            if ingredient.staple:
                continue
            amount = ingredient.packs * factor
            use = NeedUse(title=entry.title, day=entry.day, packs=round(amount, 2))
            if ingredient.picnic_id:
                packs[ingredient.picnic_id] += amount
                uses[ingredient.picnic_id].append(use)
                names[ingredient.picnic_id].add(ingredient.name)
                fallback_name.setdefault(
                    ingredient.picnic_id, ingredient.picnic_name or ingredient.name
                )
                if ingredient.link_state == "unsure":
                    unsure.add(ingredient.picnic_id)
                continue
            key = ingredient_key(ingredient.name)  # what link_ingredient links together
            row = unlinked.setdefault(
                key, UnlinkedNeed(name=ingredient.name, ingredient_ids=[], amounts=[], uses=[])
            )
            if ingredient.id not in row.ingredient_ids:
                row.ingredient_ids.append(ingredient.id)
            if ingredient.amount and ingredient.amount not in row.amounts:
                row.amounts.append(ingredient.amount)
            row.uses.append(use)
            if ingredient.link_state == "new":
                row.auto_pending = True

    stock, counted = await stock_by_picnic_id(db, packs)
    equivalent = await _equivalent_stock(db, packs)
    inventory = [
        (barcode, name, quantity)
        for barcode, name, quantity in (
            await db.execute(
                select(InventoryItem.barcode, InventoryItem.name, InventoryItem.quantity).where(
                    InventoryItem.quantity > 0
                )
            )
        ).all()
    ]
    products = {
        p.picnic_id: p
        for p in (
            await db.execute(select(PicnicProduct).where(PicnicProduct.picnic_id.in_(set(packs))))
        ).scalars()
    } if packs else {}

    for picnic_id, total in packs.items():
        product = products.get(picnic_id)
        # 1.0000001 packs from float sums is still one pack.
        needed = max(1, math.ceil(total - 1e-6))
        have = stock.get(picnic_id, 0)
        in_cart = cart.get(picnic_id, 0)
        on_the_way = incoming.get(picnic_id, 0)
        needs.items.append(
            NeedItem(
                picnic_id=picnic_id,
                name=product.name if product else fallback_name[picnic_id],
                unit_quantity=product.unit_quantity if product else None,
                image_url=picnic_image_url(product.image_id)
                if product and product.image_id
                else None,
                price_cents=product.last_price_cents if product else None,
                packs=round(total, 2),
                needed=needed,
                stock=have,
                in_cart=in_cart,
                incoming=on_the_way,
                missing=max(0, needed - have - in_cart - on_the_way),
                uses=uses[picnic_id],
                similar_stock=_similar_stock(names[picnic_id], inventory, counted),
                unsure=picnic_id in unsure,
                equivalent_stock=equivalent.get(picnic_id, []),
            )
        )
    needs.items.sort(key=lambda item: (item.missing == 0, item.name.lower()))

    for row in unlinked.values():
        row.similar_stock = _similar_stock([row.name], inventory, set())
    needs.unlinked = sorted(unlinked.values(), key=lambda row: row.name.lower())
    return needs

