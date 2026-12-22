"""Groomer task „Inventar aufräumen“: a name for every item, one short list of categories.

A scan takes name and category from public barcode databases. The names are
mostly fine; the categories are tag soup („Pflanzliche Lebensmittel und
Getränke, …“, „en:fruits-based-foods, …“) or „Unbekannt“, and the inventory
list is grouped by them. Two steps, each change reversible through the log:

name_unknown (first in a run, no Claude): a row still called UNKNOWN_NAME
gets the name of its Picnic product from the local catalog, or else of a new
barcode lookup. Found: renamed, and left for tidy to sort in. Not found:
groomed_at marks the try, and the row is tried again after UNKNOWN_RETRY. A
lookup that raised was not made and marks nothing. A found name a person has
undone is not looked up again.

tidy (last in a run): each row the groomer has not seen goes to Claude, in
batches. Claude names a category from CATEGORIES and returns the name,
changed only where it is unusable. The category is set unless the row has
one from the list already (a person may have picked it); a run's category
changes share one log row. A sure new name is applied, an unsure one waits as
a suggestion. The household's own products (EIGEN- barcodes) keep the names
it typed, whatever Claude answers.

Nothing is written while a barcode database or Claude is asked: the rows are
read again afterwards, changed and committed. What changed meanwhile stands.
A renamed row gets no new name but counts as groomed; a row with another
category keeps it and is asked about again in the next run; a deleted row is
skipped.
The groomer writes only name, category, image_url (where there is none) and
groomed_at; it never deletes a row or changes a quantity. Each write moves
updated_date (its onupdate rule), so the frontend and the ass3 snapshot see it.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from pydantic import ValidationError
from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.groom import GroomLog
from app.models.inventory import InventoryItem
from app.models.picnic import PicnicProduct
from app.services.ai_json import AIError, ask_json
from app.services.barcode import FALLBACK, lookup_barcode
from app.services.custom_products import is_custom_barcode
from app.services.groomer import log
from app.services.groomer.base import UNKNOWN_NAME, TaskResult
from app.services.groomer.inventory_prompt import (
    CATEGORIES,
    TIDY_PROMPT,
    TIDY_SCHEMA,
    Antwort,
    Artikel,
)
from app.services.groomer.log import GroomConflict, Handlers
from app.services.inventory_ops import items_for_update, log_action
from app.services.picnic.catalog import get_product, picnic_image_url
from app.services.picnic.ean_links import stored_picnic_id
from app.services.tracked_products import is_synthetic_barcode

NAME_KIND = "inventory_name"
CATEGORIES_KIND = "inventory_categories"
#: A barcode nobody knew is looked up again after this long: the databases grow.
UNKNOWN_RETRY = timedelta(days=7)
#: The longest name the groomer gives an item; a longer answer is no name.
MAX_NAME = 80
#: Raw categories from barcode databases can run long; the start says enough.
MAX_CATEGORY = 160
RENAMED = "Der Artikel wurde inzwischen umbenannt."
GONE = "Den Artikel gibt es nicht mehr."
FROM_CATALOG = "Name aus dem Picnic-Katalog."
FROM_DATABASE = "Name aus einer Barcode-Datenbank."
#: Structured outputs do not guarantee the case of an enum value.
_BY_FOLDED = {category.casefold(): category for category in CATEGORIES}

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _target(barcode: str) -> str:
    return f"inventory:{barcode}"


async def _fresh(db: AsyncSession, barcodes: list[str]) -> dict[str, InventoryItem]:
    """The rows as they are now, by barcode (deleted ones missing), and locked
    until the commit: whoever is just renaming one comes first or after."""
    items = await items_for_update(db, InventoryItem.barcode.in_(barcodes))
    return {item.barcode: item for item in items}


async def _rename(db: AsyncSession, item: InventoryItem, name: str, what: str = "Pflege") -> None:
    """Give the item `name`, with a line in the inventory history."""
    old, item.name = item.name, name
    await log_action(db, item.barcode, "update", f"{what}: {old} → {name}", name=name)


async def _catalog_product(db: AsyncSession, barcode: str) -> PicnicProduct | None:
    """The Picnic product the barcode is linked to, from the local catalog (never asks Picnic)."""
    _, picnic_id = await stored_picnic_id(db, barcode)
    return await get_product(db, picnic_id) if picnic_id else None


# --- Unknown items ---


@dataclass(frozen=True)
class _Found:
    name: str
    category: str | None    # raw, from a barcode database
    image_url: str | None
    reason: str


async def _said_no(db: AsyncSession) -> set[str]:
    """Barcodes whose new name a person has undone."""
    targets = await db.execute(
        select(GroomLog.target).where(GroomLog.kind == NAME_KIND, GroomLog.status == "undone")
    )
    return {target.removeprefix("inventory:") for target in targets.scalars()}


async def _unknown_barcodes(db: AsyncSession) -> list[str]:
    """Rows still called UNKNOWN_NAME, never tried or tried more than
    UNKNOWN_RETRY ago, never tried first."""
    said_no = await _said_no(db)
    barcodes = await db.execute(
        select(InventoryItem.barcode)
        .where(InventoryItem.name == UNKNOWN_NAME,
               or_(InventoryItem.groomed_at.is_(None), InventoryItem.groomed_at < _now() - UNKNOWN_RETRY))
        .order_by(InventoryItem.groomed_at.is_not(None), InventoryItem.groomed_at, InventoryItem.id)
    )
    return [barcode for barcode in barcodes.scalars() if barcode not in said_no]


async def unknown_count(db: AsyncSession) -> int:
    """Rows name_unknown would look up now."""
    return len(await _unknown_barcodes(db))


async def _from_catalog(db: AsyncSession, barcode: str) -> _Found | None:
    product = await _catalog_product(db, barcode)
    if product is None or not product.name.strip():
        return None
    image_url = picnic_image_url(product.image_id) if product.image_id else None
    return _Found(product.name.strip(), None, image_url, FROM_CATALOG)


async def _from_databases(barcode: str) -> _Found | None:
    """What a barcode database knows; None for "nothing". lookup_barcode turns
    an unreachable database into "nothing" too: it cannot tell them apart.
    Whatever else it raises (a broken answer) propagates: then it was not asked."""
    data = await lookup_barcode(barcode)
    name = (data.get("name") or "").strip()
    if not name or name == UNKNOWN_NAME:
        return None
    return _Found(name, data.get("category"), data.get("image_url"), FROM_DATABASE)


async def _apply_found(db: AsyncSession, item: InventoryItem, found: _Found, run_id: str) -> None:
    old = item.name
    await _rename(db, item, found.name)
    raw = found.category
    if raw and raw != FALLBACK["category"] and item.category not in CATEGORIES:
        item.category = raw   # tidy's hint; a category from the list is a person's and stays
    if found.image_url and not item.image_url:
        item.image_url = found.image_url
    item.groomed_at = None    # tidy sorts it in next, also after an earlier miss
    await log.record(
        db, kind=NAME_KIND, target=_target(item.barcode),
        summary=f"Unbekannter Artikel {item.barcode} heißt jetzt „{found.name}“", reason=found.reason,
        before={"name": old}, after={"name": found.name}, run_id=run_id,
    )


async def name_unknown(db: AsyncSession, *, run_id: str, limit: int = 10) -> TaskResult:
    """Look for the names of up to `limit` unknown rows; commits after each.

    `more` is set when rows beyond the limit wait and this run settled at
    least one. Never sets `error`: a failed lookup only leaves its row open.
    """
    result = TaskResult()
    barcodes = await _unknown_barcodes(db)
    for barcode in barcodes[:limit]:
        found = await _from_catalog(db, barcode)
        if found is None and not (is_custom_barcode(barcode) or is_synthetic_barcode(barcode)):
            # The household's own products and Picnic placeholders are in no database.
            try:
                found = await _from_databases(barcode)
            except Exception:
                logger.warning("barcode lookup for %s failed", barcode, exc_info=True)
                continue
        item = (await _fresh(db, [barcode])).get(barcode)
        if item is None or item.name != UNKNOWN_NAME:
            await db.commit()  # lets go of the row before the next lookup
            continue          # deleted or named meanwhile: not the groomer's to name
        if found is None:
            item.groomed_at = _now()
        else:
            await _apply_found(db, item, found, run_id)
            result.changed += 1
        result.done += 1
        await db.commit()
    result.more = len(barcodes) > limit and result.done > 0
    return result


# --- Names and categories ---


@dataclass(frozen=True)
class _Sent:
    """A row as the run read it, and as Claude is told about it."""

    barcode: str
    name: str
    category: str
    picnic_name: str

    def as_json(self) -> dict:
        return {"barcode": self.barcode, "name": self.name, "eigen": is_custom_barcode(self.barcode),
                "kategorie": self.category[:MAX_CATEGORY], "picnic_name": self.picnic_name}


def _untidy() -> tuple:
    """A row tidy has not looked at, with a name to go by."""
    return InventoryItem.groomed_at.is_(None), InventoryItem.name != UNKNOWN_NAME


async def pending_count(db: AsyncSession) -> int:
    """Rows that wait for tidy."""
    query = select(func.count()).select_from(InventoryItem).where(*_untidy())
    return (await db.execute(query)).scalar_one()


async def _ask(ai, batch: list[_Sent]) -> dict[str, Artikel]:
    text = await ask_json(
        ai,
        system=TIDY_PROMPT,
        messages=[{"role": "user", "content": json.dumps([s.as_json() for s in batch], ensure_ascii=False)}],
        schema=TIDY_SCHEMA,
        effort="low",
    )
    try:
        parsed = Antwort.model_validate_json(text)
    except ValidationError as exc:
        raise AIError("Die Antwort von Claude war nicht lesbar.", kind="empty") from exc
    answers: dict[str, Artikel] = {}
    for item in parsed.artikel:
        answers.setdefault(item.barcode, item)
    return answers


async def _name(db: AsyncSession, item: InventoryItem, name: str, sure: bool, run_id: str) -> None:
    """Rename the item (sure) or suggest it, and log it."""
    old = item.name
    if sure:
        await _rename(db, item, name)
    await log.record(
        db, kind=NAME_KIND, target=_target(item.barcode),
        summary=f"„{old}“ heißt jetzt „{name}“" if sure else f"„{old}“ umbenennen in „{name}“",
        before={"name": old}, after={"name": name},
        status="applied" if sure else "suggested", unsure=not sure, run_id=run_id,
    )


def _sorted_in(count: int) -> str:
    return "1 Artikel in eine Kategorie einsortiert" if count == 1 else f"{count} Artikel in Kategorien einsortiert"


async def _categories_entry(db: AsyncSession, run_id: str) -> GroomLog | None:
    """The run's one log row for its categories, locked until the commit. None before
    the first, and when a person has undone the earlier batches meanwhile.

    To be asked for before the items: whoever undoes it has the two in that order."""
    return (await db.execute(
        select(GroomLog)
        .where(GroomLog.kind == CATEGORIES_KIND, GroomLog.target == f"run:{run_id}", GroomLog.status == "applied")
        .order_by(GroomLog.id.desc()).limit(1)
        .with_for_update()
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()


async def _log_categories(
    db: AsyncSession, entry: GroomLog | None, before: dict[str, str], after: dict[str, str], run_id: str
) -> None:
    """Add the batch's category changes to the run's one log row, `entry`."""
    if not after:
        return
    if entry is None:
        await log.record(db, kind=CATEGORIES_KIND, target=f"run:{run_id}", summary=_sorted_in(len(after)),
                         before=before, after=after, run_id=run_id)
        return
    # New dicts: SQLAlchemy does not notice a JSON value changed in place.
    entry.before = {**entry.before, **before}
    entry.after = {**entry.after, **after}
    entry.summary = _sorted_in(len(entry.after))


async def _settle(db: AsyncSession, ai, batch: list[_Sent], result: TaskResult, run_id: str) -> None:
    """Ask about one batch, apply the answers to the rows as they are now, commit."""
    answers = await _ask(ai, batch)
    entry = await _categories_entry(db, run_id)
    current = await _fresh(db, [sent.barcode for sent in batch])
    before: dict[str, str] = {}
    after: dict[str, str] = {}
    now = _now()
    for sent in batch:
        answer, item = answers.get(sent.barcode), current.get(sent.barcode)
        category = _BY_FOLDED.get(answer.kategorie.strip().casefold()) if answer else None
        if item is None or category is None or item.category != sent.category:
            # Deleted, or given another category meanwhile (a relookup, an
            # import): the next run asks with that one. Or no usable answer.
            continue
        changed = False
        if item.category not in CATEGORIES:   # one from the list stays: a person may have picked it
            before[item.barcode], after[item.barcode] = item.category, category
            item.category = category
            changed = True
        name = answer.name.strip()
        # The household typed its own products' names; a person's new name stands;
        # surrounding spaces alone are no reason for a new name.
        if (not is_custom_barcode(item.barcode) and item.name == sent.name and name
                and len(name) <= MAX_NAME and name != item.name.strip()):
            await _name(db, item, name, answer.name_sicher, run_id)
            if answer.name_sicher:
                changed = True
            else:
                result.suggested += 1
        item.groomed_at = now     # also when a person renamed it meanwhile: their name stands
        result.done += 1
        if changed:
            result.changed += 1
    await _log_categories(db, entry, before, after, run_id)
    await db.commit()


async def tidy(db: AsyncSession, ai, *, run_id: str, limit: int = 120, batch: int = 40) -> TaskResult:
    """Sort in and name up to `limit` rows, in stock first, `batch` per Claude
    request; commits after each batch.

    `more` is set when rows beyond the limit wait and this run settled at
    least one. An AIError propagates unchanged; the batches before it stay
    committed, its own batch marks nothing.
    """
    result = TaskResult()
    items = (await db.execute(
        select(InventoryItem).where(*_untidy())
        .order_by(case((InventoryItem.quantity > 0, 0), else_=1), InventoryItem.id)
        .limit(limit + 1)
    )).scalars().all()
    sent = []
    for item in items[:limit]:
        product = await _catalog_product(db, item.barcode)
        sent.append(_Sent(item.barcode, item.name, item.category, product.name if product else ""))
    for start in range(0, len(sent), batch):
        await _settle(db, ai, sent[start:start + batch], result, run_id)
    result.more = len(items) > limit and result.done > 0
    return result


# --- Undo and accept from the log ---


async def _item(db: AsyncSession, entry: GroomLog) -> InventoryItem | None:
    barcode = entry.target.removeprefix("inventory:")
    return (await _fresh(db, [barcode])).get(barcode)


async def _undo_name(db: AsyncSession, entry: GroomLog) -> None:
    """Put the old name back. groomed_at stays, and an unknown item is not
    looked up again: a person has decided."""
    item = await _item(db, entry)
    if item is None:
        return  # the item is gone: nothing to put back
    if item.name != entry.after["name"]:
        raise GroomConflict(RENAMED)
    await _rename(db, item, entry.before["name"], "Pflege rückgängig")


async def _accept_name(db: AsyncSession, entry: GroomLog) -> None:
    """Apply a suggested name."""
    if entry.status != "suggested":
        return  # this kind applies nothing unsure: confirming only clears the flag
    item = await _item(db, entry)
    if item is None:
        raise GroomConflict(GONE)
    if item.name != entry.before["name"]:
        raise GroomConflict(RENAMED)
    await _rename(db, item, entry.after["name"])


async def _undo_categories(db: AsyncSession, entry: GroomLog) -> None:
    """Put back each category that is still the groomer's; one changed since
    stays. groomed_at stays too: the rows are not sorted in again."""
    current = await _fresh(db, list(entry.after))
    for barcode, category in entry.after.items():
        item = current.get(barcode)
        if item is not None and item.category == category:
            item.category = entry.before[barcode]


log.register(NAME_KIND, Handlers(undo=_undo_name, accept=_accept_name))
log.register(CATEGORIES_KIND, Handlers(undo=_undo_categories, accept=None))
