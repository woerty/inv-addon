"""Groomer task „Gilt als“: stock from other shops counts as the Picnic product it replaces.

The planner's need and the restock rules count an inventory row only when its
barcode is linked to a Picnic product (picnic_ean_links), and the reconcile
links only what Picnic's GTIN lookup knows. Carrots from REWE and products
the household made up itself (EIGEN- barcodes) never get a link that way, so
they never count. For such a row this task searches Picnic by its name and
lets Claude say which product, if any, it replaces: a sure answer becomes a
link with source "equivalent", an unsure one waits as a suggestion, and every
row looked at gets equivalent_checked_at, so it is not asked about again.

A wrong link takes something off the shopping list without anyone noticing,
so Claude only picks among the search hits, a row that already counts towards
a product in any way (meal_plan.counted_picnic_id: a link, the catalog's EAN
pairing, a person's restock rule) is never touched, and an answer is applied
only to a row that is still as it was when the question went out: in stock,
same name, still counting towards nothing. Picnic is only searched, with a
pause between requests, and its first error ends the task for this run.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.groom import GroomLog
from app.models.inventory import InventoryItem
from app.models.picnic import PicnicEanLink
from app.schemas.picnic import PicnicSearchResult
from app.services.ai_json import AIError, ask_json, require_key
from app.services.custom_products import is_custom_barcode
from app.services.groomer import log
from app.services.groomer.base import PICNIC_PAUSE_S, UNKNOWN_NAME, TaskResult
from app.services.groomer.equivalent_prompt import (
    EQUIVALENT_PROMPT,
    EQUIVALENT_SCHEMA,
    Antwort,
    Zuordnung,
)
from app.services.groomer.log import GroomConflict, Handlers
from app.services.groomer.search import PicnicSearch
from app.services.meal_plan import counted_picnic_id
from app.services.picnic.client import PicnicClientProtocol
from app.services.picnic.ean_links import link_for_update
from app.services.tracked_products import is_synthetic_barcode

KIND = "equivalent"
#: Cases per Claude request.
BATCH = 15
SEARCH_HITS = 8
MAX_CANDIDATES = 10
#: Raw categories from barcode databases can run long; the start says enough.
MAX_CATEGORY = 160
PICNIC_FAILED = "Die Picnic-Suche ist fehlgeschlagen; die übrigen Artikel folgen beim nächsten Lauf."


@dataclass
class _Case:
    """An open inventory row as the run read it, and the products it may count as."""

    barcode: str
    name: str
    category: str
    candidates: list[PicnicSearchResult] = field(default_factory=list)

    def candidate(self, picnic_id: str) -> PicnicSearchResult | None:
        return next((c for c in self.candidates if c.picnic_id == picnic_id), None)

    def as_json(self) -> dict:
        return {
            "ean": self.barcode,
            "artikel": self.name,
            "kategorie": self.category,
            "kandidaten": [
                {"id": c.picnic_id, "name": c.name, "packung": c.unit_quantity,
                 "preis_cent": c.price_cents}
                for c in self.candidates
            ],
        }


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _waits(item: InventoryItem, link: PicnicEanLink | None) -> bool:
    """In stock, a real product with a name, and either a GTIN miss nobody
    has looked at for an equivalent yet, or one of the household's own
    products without any link. A plain EAN without a link waits for the
    reconcile's GTIN lookup first."""
    if item.quantity <= 0 or is_synthetic_barcode(item.barcode):
        return False
    if not item.name.strip() or item.name == UNKNOWN_NAME:
        return False
    if link is None:
        return is_custom_barcode(item.barcode)
    return link.picnic_id is None and link.equivalent_checked_at is None


async def _has_product(db: AsyncSession, barcode: str) -> bool:
    """The barcode counts towards a Picnic product already: through a link, the
    catalog's EAN pairing or a person's restock rule on it. Another product
    would take it away from that one in the need and count it twice in the
    restock, so such a row is never the groomer's to link."""
    return await counted_picnic_id(db, barcode) is not None


async def _open_cases(db: AsyncSession) -> list[_Case]:
    """The rows that wait for an equivalent, oldest first."""
    rows = (await db.execute(
        select(InventoryItem, PicnicEanLink)
        .outerjoin(PicnicEanLink, PicnicEanLink.ean == InventoryItem.barcode)
        .where(InventoryItem.quantity > 0)
        .order_by(InventoryItem.id)
    )).all()
    return [
        _Case(item.barcode, item.name, item.category[:MAX_CATEGORY])
        for item, link in rows
        if _waits(item, link) and not await _has_product(db, item.barcode)
    ]


async def pending_count(db: AsyncSession) -> int:
    """Inventory rows that wait for an equivalent (one case each)."""
    return len(await _open_cases(db))


def _merge(found: list[PicnicSearchResult],
           earlier: list[PicnicSearchResult]) -> list[PicnicSearchResult]:
    seen: set[str] = set()
    merged = []
    for candidate in found + earlier:
        if candidate.picnic_id not in seen and len(merged) < MAX_CANDIDATES:
            seen.add(candidate.picnic_id)
            merged.append(candidate)
    return merged


async def _ask(ai, cases: list[_Case]) -> dict[str, Zuordnung]:
    text = await ask_json(
        ai,
        system=EQUIVALENT_PROMPT,
        messages=[{"role": "user",
                   "content": json.dumps([c.as_json() for c in cases], ensure_ascii=False)}],
        schema=EQUIVALENT_SCHEMA,
        effort="medium",
    )
    try:
        parsed = Antwort.model_validate_json(text)
    except ValidationError as exc:
        raise AIError("Die Antwort von Claude war nicht lesbar.", kind="empty") from exc
    answers: dict[str, Zuordnung] = {}
    for item in parsed.zuordnungen:
        answers.setdefault(item.ean, item)
    return answers


def _set_equivalent(link: PicnicEanLink, picnic_id: str, now: datetime) -> None:
    link.picnic_id, link.source = picnic_id, "equivalent"
    link.checked_at = link.equivalent_checked_at = now


def _summary(name: str, product: PicnicSearchResult) -> str:
    label = f"{product.name} {product.unit_quantity}" if product.unit_quantity else product.name
    return f"„{name}“ gilt als Picnic „{label}“"


async def _apply(db: AsyncSession, case: _Case, product: PicnicSearchResult | None,
                 answer: Zuordnung, result: TaskResult, run_id: str) -> None:
    """Settle the case with `product` (None: nothing fits) and log it.

    The row and its link are read again first: if it was used up, deleted,
    renamed, linked or looked at meanwhile, the answer is to a question
    nobody asks any more, and the row is left as it is.
    """
    item = (await db.execute(
        select(InventoryItem).where(InventoryItem.barcode == case.barcode)
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()
    link = await db.get(PicnicEanLink, case.barcode, populate_existing=True, with_for_update=True)
    if item is None or item.name != case.name or not _waits(item, link):
        return
    if await _has_product(db, case.barcode):
        return
    had_row, now = link is not None, _now()
    if link is None:  # one of the household's own products: a row to hold the mark
        link = await link_for_update(db, case.barcode)
        if not _waits(item, link):  # somebody has just paired it
            return
    result.done += 1
    if product is None:
        link.equivalent_checked_at = now
        return
    if answer.sicher:
        _set_equivalent(link, product.picnic_id, now)
        result.changed += 1
    else:
        link.equivalent_checked_at = now
        result.suggested += 1
    await log.record(
        db, kind=KIND, target=f"ean:{case.barcode}", summary=_summary(case.name, product),
        reason=answer.grund.strip(), before={"picnic_id": None, "had_row": had_row},
        after={"picnic_id": product.picnic_id, "picnic_name": product.name},
        status="applied" if answer.sicher else "suggested", unsure=not answer.sicher, run_id=run_id,
    )


async def _use(db: AsyncSession, case: _Case, answer: Zuordnung, result: TaskResult,
               run_id: str) -> None:
    """Apply an answer naming a product (ignored unless it is a candidate) or
    none, and commit: a delivery that is booked now may pair several EANs, and
    who holds one link must not wait for another."""
    if not answer.produkt_id:
        await _apply(db, case, None, answer, result, run_id)
    elif (product := case.candidate(answer.produkt_id)) is not None:
        await _apply(db, case, product, answer, result, run_id)
    await db.commit()


async def _settle(db: AsyncSession, ai, cases: list[_Case], search: PicnicSearch, result: TaskResult,
                  run_id: str) -> None:
    """Ask Claude about `cases` and apply the answers, with one more search
    round for the cases where it names a better search term.

    Each change is committed on its own, before anything waits again (Picnic
    pause, search, Claude), and an error in the extra round keeps round one.
    """
    retry: list[tuple[_Case, str]] = []
    answers = await _ask(ai, cases)
    for case in cases:
        answer = answers.get(case.barcode)
        if answer is None:
            continue
        if not answer.produkt_id and (term := answer.neue_suche.strip()):
            if search.available:
                retry.append((case, term))
            # else Picnic is failing: the better search waits for a later run
        else:
            await _use(db, case, answer, result, run_id)

    again = []
    for case, term in retry:
        hits = await search(term)
        if hits is None:
            break
        case.candidates = _merge(hits, case.candidates)
        again.append(case)
    if not again:
        return
    answers = await _ask(ai, again)
    for case in again:
        if (answer := answers.get(case.barcode)) is not None:
            await _use(db, case, answer, result, run_id)


async def run(db: AsyncSession, picnic: PicnicClientProtocol | None, ai, *, run_id: str,
              limit: int = 25, pause_s: float = PICNIC_PAUSE_S) -> TaskResult:
    """Look for equivalents of up to `limit` open rows; commits after each
    search and each batch's rounds.

    Without Picnic there is nothing to choose from, so nothing is done.
    `more` is set when rows beyond the limit wait and this run settled at
    least one. An AIError propagates unchanged; batches committed before it
    stay. A Picnic failure ends the run with `error` set, the search ceiling
    with `waiting`; the rows not yet answered stay open.
    """
    result = TaskResult()
    if picnic is None:
        return result
    cases = await _open_cases(db)
    if not cases:
        return result
    require_key(ai)  # before any Picnic search is spent on questions nobody can ask
    waiting = len(cases) > limit
    cases = cases[:limit]
    search = PicnicSearch(db, picnic, pause_s, hits=SEARCH_HITS)
    for start in range(0, len(cases), BATCH):
        batch = []
        for case in cases[start:start + BATCH]:
            hits = await search(case.name)
            if hits is None:
                break
            case.candidates = _merge(hits, [])
            batch.append(case)
        if batch:
            await _settle(db, ai, batch, search, result, run_id)
        if search.failed:
            result.error = PICNIC_FAILED
        result.waiting = search.capped
        if search.failed or search.capped:
            break
    result.more = waiting and result.done > 0
    return result


# --- Undo and accept from the log ---


def _barcode(entry: GroomLog) -> str:
    return entry.target.removeprefix("ean:")


async def _undo(db: AsyncSession, entry: GroomLog) -> None:
    """Take the link away. equivalent_checked_at stays: a person has said no,
    so the groomer does not suggest it again."""
    link = await db.get(PicnicEanLink, _barcode(entry), populate_existing=True, with_for_update=True)
    if link is None or link.source != "equivalent" or link.picnic_id != entry.after["picnic_id"]:
        raise GroomConflict("Die Zuordnung wurde inzwischen geändert.")
    link.picnic_id, link.source, link.checked_at = None, "gtin", _now()


async def _accept(db: AsyncSession, entry: GroomLog) -> None:
    """Apply a suggestion: write the link a sure answer would have written."""
    if entry.status != "suggested":
        return  # this kind applies nothing unsure: confirming only clears the flag
    barcode = _barcode(entry)
    link = await link_for_update(db, barcode)
    if await _has_product(db, barcode):
        raise GroomConflict("Der Artikel ist inzwischen einem Picnic-Produkt zugeordnet.")
    _set_equivalent(link, entry.after["picnic_id"], _now())


log.register(KIND, Handlers(undo=_undo, accept=_accept))
