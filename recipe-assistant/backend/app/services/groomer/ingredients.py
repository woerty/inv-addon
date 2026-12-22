"""Groomer task: link recipe ingredients to Picnic products.

The meal planner counts what to buy in whole Picnic packs, so an ingredient
only counts once it has a product and the share of a pack one batch of the
dish uses. This task finds both for every ingredient whose link_state is
"new", so nobody has to link each one by hand.

Dishes rebuild their ingredient rows (with new ids) on every save, so the task
never remembers ids: it works on one case per name (ingredient_key), and when an answer
comes back it looks up the rows of that name again. Claude only picks among
candidates the app found (the local catalog cache and a Picnic search), so it
cannot make up a product; one a person has taken back for the name is no
candidate any more. Picnic is only searched, with a pause between requests,
and its first error ends the task for this run.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.groom import GroomLog
from app.models.meal_plan import DishIngredient
from app.models.picnic import PicnicEanLink
from app.models.tracked_product import TrackedProduct
from app.schemas.picnic import PicnicSearchResult
from app.services.ai_json import AIError, ask_json, require_key
from app.services.groomer import log
from app.services.groomer.base import PICNIC_PAUSE_S, TaskResult
from app.services.groomer.ingredient_prompt import (
    INGREDIENT_PROMPT,
    INGREDIENT_SCHEMA,
    Antwort,
    Zuordnung,
)
from app.services.groomer.log import GroomConflict, Handlers
from app.services.groomer.search import PicnicSearch
from app.services.meal_plan import link_suggestions
from app.services.picnic.catalog import get_product
from app.services.picnic.client import PicnicClientProtocol
from app.services.picnic.matching import ingredient_key

KIND = "ingredient_link"
#: Cases per Claude request.
BATCH = 15
MAX_CANDIDATES = 10
SEARCH_HITS = 8
MIN_PACKS, MAX_PACKS = 0.05, 20.0
PICNIC_FAILED = "Die Picnic-Suche ist fehlgeschlagen; die übrigen Zutaten folgen beim nächsten Lauf."


@dataclass
class _Candidate:
    picnic_id: str
    name: str
    unit_quantity: str | None
    price_cents: int | None
    known: bool = False


@dataclass
class _Case:
    """The open rows of one ingredient name that one answer may touch, as found
    at the start of the run: the rows without a product, or, when every open
    row has one, the rows with the first row's (inherited) product."""

    key: str
    name: str                                  # as the first row spells it
    amounts: list[str]
    fixed: tuple[str, str | None] | None       # (picnic_id, picnic_name) every row already has
    undone: set[str] = field(default_factory=set)   # products a person has taken back for this name
    candidates: list[_Candidate] = field(default_factory=list)

    def candidate(self, picnic_id: str) -> _Candidate | None:
        return next((c for c in self.candidates if c.picnic_id == picnic_id), None)

    def as_json(self) -> dict:
        return {
            "schluessel": self.key,
            "zutat": self.name,
            "mengen": self.amounts,
            "festgelegt": self.fixed is not None,
            "kandidaten": [
                {"id": c.picnic_id, "name": c.name, "packung": c.unit_quantity,
                 "preis_cent": c.price_cents, "bekannt": c.known}
                for c in self.candidates
            ],
        }


#: An ingredient row the groomer still has to link.
_OPEN = (DishIngredient.staple.is_(False), DishIngredient.link_state == "new")
#: known(picnic_id, key): see _known_products.
_Known = Callable[[str, str], bool]


async def _rows_named(db: AsyncSession, key: str, *, open_only: bool = False) -> list[DishIngredient]:
    """The non-staple ingredient rows whose name has `key`, as they are now."""
    query = select(DishIngredient).where(DishIngredient.staple.is_(False))
    if open_only:
        query = query.where(DishIngredient.link_state == "new")
    # Read the rows afresh: another request may have changed them since this session saw them.
    query = query.order_by(DishIngredient.id).execution_options(populate_existing=True)
    rows = (await db.execute(query)).scalars().all()
    return [row for row in rows if ingredient_key(row.name) == key]


async def pending_count(db: AsyncSession) -> int:
    """Ingredient names that wait for a product (one case each)."""
    names = (await db.execute(select(DishIngredient.name).where(*_OPEN))).scalars()
    return len({ingredient_key(name) for name in names})


async def _undone_products(db: AsyncSession) -> dict[str, set[str]]:
    """Per case key, the products whose link a person has undone in the log.

    An undone pack estimate is not one: the product was the household's own
    and stayed.
    """
    undone: dict[str, set[str]] = defaultdict(set)
    rows = await db.execute(
        select(GroomLog.before, GroomLog.after).where(GroomLog.kind == KIND, GroomLog.status == "undone")
    )
    for before, after in rows.all():
        if after.get("picnic_id") and before.get("picnic_id") is None:
            undone[after["key"]].add(after["picnic_id"])
    return undone


async def _open_cases(db: AsyncSession) -> list[_Case]:
    """One case per open ingredient name, oldest rows first."""
    undone = await _undone_products(db)
    rows = (await db.execute(
        select(DishIngredient).where(*_OPEN).order_by(DishIngredient.id)
    )).scalars()
    groups: dict[str, list[DishIngredient]] = {}
    for row in rows:
        groups.setdefault(ingredient_key(row.name), []).append(row)
    cases = []
    for key, group in groups.items():
        # A product a row already has is never replaced by an answer about
        # another one: rows with other products wait for a later run.
        rows = [row for row in group if row.picnic_id is None]
        fixed = None
        if not rows:
            rows = [row for row in group if row.picnic_id == group[0].picnic_id]
            fixed = (rows[0].picnic_id, next((r.picnic_name for r in rows if r.picnic_name), None))
        amounts = list(dict.fromkeys(row.amount for row in rows))
        cases.append(_Case(key=key, name=rows[0].name, amounts=amounts, fixed=fixed,
                           undone=set() if fixed else undone.get(key, set())))
    return cases


async def _known_products(db: AsyncSession) -> _Known:
    """known(picnic_id, key): the household already has the product as an EAN
    link or restock rule, or uses it for an ingredient outside the case."""
    stocked = set((await db.execute(
        select(PicnicEanLink.picnic_id).where(PicnicEanLink.picnic_id.is_not(None))
    )).scalars())
    stocked |= set((await db.execute(select(TrackedProduct.picnic_id))).scalars())
    # An open row is listed under its case's key, so it does not vouch for its own case.
    used_by: dict[str, set[str | None]] = defaultdict(set)
    rows = await db.execute(
        select(DishIngredient.picnic_id, DishIngredient.name, DishIngredient.staple,
               DishIngredient.link_state).where(DishIngredient.picnic_id.is_not(None))
    )
    for picnic_id, name, staple, state in rows.all():
        used_by[picnic_id].add(ingredient_key(name) if not staple and state == "new" else None)

    def known(picnic_id: str, key: str) -> bool:
        return picnic_id in stocked or bool(used_by.get(picnic_id, set()) - {key})

    return known


def _candidates(hits: list[PicnicSearchResult]) -> list[_Candidate]:
    return [_Candidate(h.picnic_id, h.name, h.unit_quantity, h.price_cents) for h in hits]


def _set_candidates(case: _Case, found: list[_Candidate], known: _Known) -> None:
    seen = set(case.undone)
    case.candidates = []
    for candidate in found:
        if candidate.picnic_id not in seen and len(case.candidates) < MAX_CANDIDATES:
            seen.add(candidate.picnic_id)
            candidate.known = known(candidate.picnic_id, case.key)
            case.candidates.append(candidate)


async def _gather(db: AsyncSession, case: _Case, search: PicnicSearch, known: _Known) -> bool:
    """Find the case's candidates; False when Picnic could not be searched."""
    if case.fixed:
        picnic_id, picnic_name = case.fixed
        product = await get_product(db, picnic_id)
        found = [_Candidate(picnic_id, product.name, product.unit_quantity, product.last_price_cents)
                 if product else _Candidate(picnic_id, picnic_name or case.name, None, None)]
    else:
        found = [_Candidate(s.picnic_id, s.name, s.unit_quantity, s.price_cents)
                 for s in await link_suggestions(db, case.name)]
        if search.available:
            hits = await search(case.name)
            if hits is None:
                return False
            found += _candidates(hits)
    _set_candidates(case, found, known)
    return True


async def _ask(ai, cases: list[_Case]) -> dict[str, Zuordnung]:
    text = await ask_json(
        ai,
        system=INGREDIENT_PROMPT,
        messages=[{"role": "user",
                   "content": json.dumps([c.as_json() for c in cases], ensure_ascii=False)}],
        schema=INGREDIENT_SCHEMA,
        effort="medium",
    )
    try:
        parsed = Antwort.model_validate_json(text)
    except ValidationError as exc:
        raise AIError("Die Antwort von Claude war nicht lesbar.", kind="empty") from exc
    answers: dict[str, Zuordnung] = {}
    for item in parsed.zuordnungen:
        answers.setdefault(ingredient_key(item.schluessel), item)  # it may echo "weißkohl" for "weisskohl"
    return answers


def _amount_key(amount: str) -> str:
    return " ".join(amount.split()).casefold()


def _number(value: float) -> str:
    return f"{value:g}".replace(".", ",")


def _clear(row: DishIngredient) -> None:
    row.picnic_id, row.picnic_name, row.packs, row.link_state = None, None, 1.0, "none"


async def _applied_links(db: AsyncSession, target: str, picnic_id: str) -> list[GroomLog]:
    """The applied log rows of `target` about this product: the link itself and the pack estimates."""
    rows = (await db.execute(select(GroomLog).where(
        GroomLog.kind == KIND, GroomLog.target == target, GroomLog.status == "applied"
    ))).scalars()
    return [row for row in rows if row.after.get("picnic_id") == picnic_id]


def _by_hand(rows: list[DishIngredient], picnic_id: str) -> bool:
    """A person has set this product for the name in one of `rows`."""
    return any(row.picnic_id == picnic_id and row.link_state == "manual" for row in rows)


async def _apply(db, case: _Case, product: _Candidate | None, answer: Zuordnung,
                 result: TaskResult, run_id: str) -> None:
    """Link the case's open rows to `product` (None: nothing fits) and log it.

    `product` is the one the answer named, or the case's inherited product,
    which is never taken away: if the answer named another one (or none), it
    stays with one pack per amount, flagged unsure. So does an amount the
    answer left out. The rows are looked up now, not when the case was built:
    the dish may have been saved meanwhile, with new rows and amounts.
    """
    owned = case.fixed[0] if case.fixed else None
    rows = [row for row in await _rows_named(db, case.key, open_only=True) if row.picnic_id == owned]
    if not rows:
        return  # the dishes were changed meanwhile; nothing left to settle
    before = {"key": case.key, "picnic_id": owned}
    target = f"zutat:{case.key}"
    if owned and _by_hand(await _rows_named(db, case.key), owned) and any(
        link.before.get("picnic_id") is None for link in await _applied_links(db, target, owned)
    ):
        # The groomer has linked it, and a person too. Undo has to know: the
        # person's row may be gone by then.
        before["by_hand"] = True
    estimated = product is not None and answer.produkt_id == product.picnic_id
    unsure = product is not None and not (estimated and answer.sicher)
    if product is None:
        for row in rows:
            _clear(row)
        after = {"key": case.key, "picnic_id": None}
        summary = f"„{case.name}“: kein passendes Picnic-Produkt gefunden"
    else:
        packs = {_amount_key(p.menge): round(min(MAX_PACKS, max(MIN_PACKS, p.packungen)), 2)
                 for p in answer.packungen} if estimated else {}
        applied: dict[str, float] = {}
        guessed: list[str] = []   # amounts the answer left out, as shown to the household
        for row in rows:
            estimate = packs.get(_amount_key(row.amount))
            if estimated and estimate is None:
                guessed.append(f"„{row.amount}“" if row.amount else "ohne Menge")
            row.picnic_id, row.picnic_name = product.picnic_id, product.name
            row.packs = 1.0 if estimate is None else estimate
            row.link_state = "unsure" if unsure or estimate is None else "auto"
            applied.setdefault(row.amount, row.packs)
        after = {"key": case.key, "picnic_id": product.picnic_id, "picnic_name": product.name,
                 "packs": applied}
        linked = f"„{case.name}“ → {product.name}"
        if product.unit_quantity:
            linked += f" ({product.unit_quantity})"
        if estimated:
            values = list(dict.fromkeys(applied.values()))
            unit = "Packung" if values == [1.0] else "Packungen"
            summary = f"{linked}, {' / '.join(map(_number, values))} {unit}"
            if guessed:
                unsure = True
                summary += f"; {', '.join(dict.fromkeys(guessed))} nicht geschätzt, bitte prüfen"
        else:
            summary = f"{linked}: Packungen nicht geschätzt, bitte prüfen"
    await log.record(
        db, kind=KIND, target=target, summary=summary, reason=answer.grund.strip(),
        before=before, after=after, unsure=unsure, run_id=run_id,
    )
    result.done += 1
    result.changed += 1
    if unsure:
        result.suggested += 1


async def _settle(db, ai, cases: list[_Case], search: PicnicSearch, known: _Known, result: TaskResult,
                  run_id: str) -> None:
    """Ask Claude about `cases` and apply the answers, with one more search
    round for the cases where it names a better search term.

    Each round's changes are committed before anything waits again (Picnic
    pause, search, Claude): a dish save must not hang on locked rows, and an
    error in the extra round must not take round one with it.
    """
    retry: list[tuple[_Case, str]] = []
    answers = await _ask(ai, cases)
    for case in cases:
        answer = answers.get(case.key)
        if answer is None:
            continue
        if case.fixed:
            # Inherited from a same-named link, maybe a person's: the product
            # stays whatever the answer says; only the packs are open.
            await _apply(db, case, case.candidate(case.fixed[0]), answer, result, run_id)
        elif answer.produkt_id:
            if (product := case.candidate(answer.produkt_id)) is not None:
                await _apply(db, case, product, answer, result, run_id)
        elif term := answer.neue_suche.strip():
            if search.available:
                retry.append((case, term))
            # else Picnic is absent or failing: the better search waits for a later run
        elif search.picnic is not None:
            await _apply(db, case, None, answer, result, run_id)
        # else only the local cache was looked at: "nothing fits" is no verdict yet
    await db.commit()

    again = []
    for case, term in retry:
        hits = await search(term)
        if hits is None:
            break
        _set_candidates(case, _candidates(hits) + case.candidates, known)
        again.append(case)
    if not again:
        return
    answers = await _ask(ai, again)
    for case in again:
        answer = answers.get(case.key)
        if answer is None:
            continue
        if not answer.produkt_id:
            await _apply(db, case, None, answer, result, run_id)
        elif (product := case.candidate(answer.produkt_id)) is not None:
            await _apply(db, case, product, answer, result, run_id)
    await db.commit()


async def run(db: AsyncSession, picnic: PicnicClientProtocol | None, ai, *, run_id: str,
              limit: int = 30, pause_s: float = PICNIC_PAUSE_S) -> TaskResult:
    """Link up to `limit` open ingredient names; commits as soon as anything
    was written (each search, each batch's rounds).

    `more` is set when cases beyond the limit wait and this run settled at
    least one: a run that got nowhere asks for no follow-up; `waiting` when
    the Picnic search ceiling stopped it. An AIError (no key, Claude
    unreachable, ...) propagates unchanged; batches committed before it stay.
    """
    result = TaskResult()
    cases = await _open_cases(db)
    if not cases:
        return result
    require_key(ai)  # before any Picnic search is spent on questions nobody can ask
    known = await _known_products(db)
    search = PicnicSearch(db, picnic, pause_s, hits=SEARCH_HITS)
    if picnic is None:
        # Local candidates cost no request. Without Picnic a case with none has
        # nothing to choose from yet, so it must not use up the limit.
        workable = []
        for case in cases:
            await _gather(db, case, search, known)
            if case.candidates:
                workable.append(case)
                if len(workable) > limit:
                    break
        cases = workable
    waiting = len(cases) > limit
    cases = cases[:limit]
    for start in range(0, len(cases), BATCH):
        batch = []
        for case in cases[start:start + BATCH]:
            if picnic is not None and not await _gather(db, case, search, known):
                break
            batch.append(case)
        if batch:
            await _settle(db, ai, batch, search, known, result, run_id)
        if search.failed:
            result.error = PICNIC_FAILED
        result.waiting = search.capped
        if search.failed or search.capped:
            break
    result.more = waiting and result.done > 0
    return result


# --- Undo and accept from the log ---


async def _undo(db: AsyncSession, entry: GroomLog) -> None:
    """Put back what was there before the groomer: no product, or the product
    a person chose with one pack (then "manual": a person has decided, the
    groomer stays away).

    A new amount makes the groomer estimate the packs of its own link again,
    in a row of its own that starts with the product. That product is still
    the groomer's: undoing either row takes it away and settles both. Unless a
    person has set it for the name too, in a dish that is there now or was
    when the packs were estimated (`by_hand`): then undoing the estimate leaves
    it, and touches only the amounts it was about.

    The note `by_hand` stops counting when a person has since set another
    product for the name, but not when they have only removed this one: that
    can't be told from a name nobody has touched. And it takes no note where
    the groomer had not linked the product before the estimate: then it came
    from a person, and stays also if they have since changed to another.
    """
    key, picnic_id = entry.after["key"], entry.after.get("picnic_id")
    rows = await _rows_named(db, key)
    if picnic_id is None:  # "no product found": let the groomer try again
        for row in rows:
            if row.link_state == "none":
                row.link_state = "new"
        return
    same_link = await _applied_links(db, entry.target, picnic_id)
    by_hand = _by_hand(rows, picnic_id)
    replaced = any(r.link_state == "manual" and r.picnic_id not in (None, picnic_id) for r in rows)
    inherited = entry.before.get("picnic_id") is not None and (
        by_hand
        or (not replaced and any(e.before.get("by_hand") for e in same_link))
        # No link of the groomer's before this estimate: the product can't be from it.
        or all(e.before.get("picnic_id") is not None for e in same_link if e.id < entry.id)
    )
    # A row that waits for new packs has the product a person chose for the name, if one did.
    states = ("auto", "unsure") if inherited or by_hand else ("auto", "unsure", "new")
    if inherited:
        estimated = {_amount_key(amount) for amount in entry.after["packs"]}
        rows = [r for r in rows if _amount_key(r.amount) in estimated]
    linked = [r for r in rows if r.picnic_id == picnic_id and r.link_state in states]
    if rows and not linked:
        raise GroomConflict("Die Zutat wurde inzwischen von Hand geändert.")
    for row in linked:
        if inherited:
            row.packs, row.link_state = 1.0, "manual"
        else:
            _clear(row)
    if not inherited:
        for other in same_link:
            other.status = "undone"


async def _accept(db: AsyncSession, entry: GroomLog) -> None:
    """Confirm an unsure link: it becomes one the groomer was sure about."""
    key, picnic_id = entry.after["key"], entry.after.get("picnic_id")
    for row in await _rows_named(db, key):
        if row.link_state == "unsure" and row.picnic_id == picnic_id:
            row.link_state = "auto"


log.register(KIND, Handlers(undo=_undo, accept=_accept))
