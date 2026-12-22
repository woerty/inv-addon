"""Groomer task: give typed plan entries a dish.

A plan entry without a dish is only a title: the planner knows none of its
ingredients, so it adds nothing to the shopping need. For the open entries
from yesterday on, this task asks Claude whether a saved dish means the same
meal, whether a new dish should be made (something cookable, or a ready-made
product as a dish of that one ingredient), or whether the entry needs none
(leftovers, eating out). Sure answers are applied, unsure ones wait as
suggestions. A new dish's ingredients are "new", so the ingredient task links
them in the same run.

Entries go to Claude in small batches, each applied and committed before the
next is asked, so nothing is written while Claude is asked. The entries are
read again when an answer comes back, and one a person has deleted, given a
dish or retitled meanwhile is left alone: it is not marked, so a later run
asks about it anew. Retitling or deleting an entry dismisses its open
suggestions (drop_suggestions), which answer the old question, and retitling
also takes back a dish the groomer gave it (release_dish).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.groom import GroomLog
from app.models.meal_plan import Dish, MealPlanEntry
from app.schemas.planner import DishIn, IngredientIn
from app.services.ai_json import AIError, ask_json
from app.services.groomer import log
from app.services.groomer.base import TaskResult
from app.services.groomer.entry_prompt import (
    ENTRY_PROMPT,
    ENTRY_SCHEMA,
    Antwort,
    Eintrag,
    NeuesGericht,
)
from app.services.groomer.log import GroomConflict, Handlers
from app.services.meal_plan import apply_dish, delete_dish

KIND = "entry_dish"
#: Entries per Claude request: a handful of new dishes with ingredients and
#: steps stays well inside the answer's token limit.
BATCH = 6
#: Saved dishes offered to Claude, as many as the planning assistant shows.
MAX_DISHES = 200
#: The dish form's limits (schemas.planner.DishIn).
MAX_INGREDIENTS = 80
MIN_SERVINGS, MAX_SERVINGS = 1, 50


@dataclass(frozen=True)
class _Sent:
    """An open entry as it was when the run read it, and as Claude is told about it."""

    id: int
    title: str
    note: str
    persons: int

    def as_json(self) -> dict:
        return {"id": self.id, "titel": self.title, "notiz": self.note, "personen": self.persons}


#: Dishes made in the current batch, by name (casefolded): (dish id, what was made).
_Made = dict[str, tuple[int, dict]]


def is_open(entry: MealPlanEntry | type[MealPlanEntry], today: date) -> Any:
    """The groomer still has to look at `entry`: a bool for a loaded entry, and
    for MealPlanEntry itself the same rule as an SQL condition.

    Hence == and & instead of `is` and `and`, which SQLAlchemy can't translate.
    """
    return (
        (entry.dish_id == None)  # noqa: E711
        & (entry.proposed == False)  # noqa: E712
        & (entry.groomed_at == None)  # noqa: E711
        & (entry.day >= today - timedelta(days=1))
    )


async def pending_count(db: AsyncSession, today: date) -> int:
    """Entries that wait for the groomer."""
    query = select(func.count()).select_from(MealPlanEntry).where(is_open(MealPlanEntry, today))
    return (await db.execute(query)).scalar_one()


async def drop_suggestions(db: AsyncSession, entry_id: int) -> None:
    """Dismiss the entry's open suggestions: it was retitled or deleted, so
    they answer a question nobody asks any more. The caller commits."""
    await db.execute(
        update(GroomLog)
        .where(GroomLog.kind == KIND, GroomLog.target == f"entry:{entry_id}",
               GroomLog.status == "suggested")
        .values(status="dismissed")
    )


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _label(entry: MealPlanEntry) -> str:
    return f"„{entry.title}“ am {entry.day.strftime('%d.%m.')}"


def _count(ingredients: list) -> str:
    return "1 Zutat" if len(ingredients) == 1 else f"{len(ingredients)} Zutaten"


def _dish_in(blueprint: NeuesGericht) -> DishIn | None:
    """The dish an answer describes, within the dish form's limits.

    None when it names no dish, or one without ingredients: such a dish would
    add nothing to the shopping need, so it counts as no dish.
    """
    if not blueprint.name.strip():
        return None
    ingredients = [
        IngredientIn(name=z.name, amount=z.menge, staple=z.grundzutat)
        for z in blueprint.zutaten
        if z.name.strip()
    ][:MAX_INGREDIENTS]
    if not ingredients:
        return None
    return DishIn(
        name=blueprint.name,
        instructions=blueprint.zubereitung,
        servings=min(MAX_SERVINGS, max(MIN_SERVINGS, blueprint.portionen)),
        ingredients=ingredients,
    )


async def _create_dish(db: AsyncSession, data: DishIn) -> Dish:
    dish = Dish(draft=False)
    await apply_dish(db, dish, data)
    db.add(dish)
    await db.flush()
    return dish


async def _ask(ai, dishes: list[tuple[int, str]], batch: list[_Sent]) -> dict[int, Eintrag]:
    request = {
        "gerichte": [{"id": dish_id, "name": name} for dish_id, name in dishes],
        "eintraege": [sent.as_json() for sent in batch],
    }
    text = await ask_json(
        ai,
        system=ENTRY_PROMPT,
        messages=[{"role": "user", "content": json.dumps(request, ensure_ascii=False)}],
        schema=ENTRY_SCHEMA,
        effort="medium",
    )
    try:
        parsed = Antwort.model_validate_json(text)
    except ValidationError as exc:
        raise AIError("Die Antwort von Claude war nicht lesbar.", kind="empty") from exc
    answers: dict[int, Eintrag] = {}
    for item in parsed.eintraege:
        answers.setdefault(item.id, item)
    return answers


async def _apply(db: AsyncSession, entry: MealPlanEntry, answer: Eintrag, dishes: dict[int, str],
                 made: _Made, result: TaskResult, run_id: str) -> bool:
    """Apply one answer to `entry` and log it; False when the answer can't be used.

    `dishes` are the offered dishes that still exist, with their names as they
    are now; `made` the dishes this batch has made so far.
    """
    sure = answer.sicher
    if answer.gericht_id:
        name = dishes.get(answer.gericht_id)
        if name is None:
            return False  # not a dish that was offered, or it is gone by now
        if sure:
            entry.dish_id = answer.gericht_id  # the title stays as it was typed
        after = {"dish_id": answer.gericht_id, "created": False}
        summary = f"{_label(entry)} → Gericht „{name}“"
    elif (data := _dish_in(answer.neues_gericht)) is not None:
        recipe = data.model_dump()  # also what undo compares with, to spare a person's edits
        key = data.name.casefold()
        if sure and key in made:
            # The same new dish for another entry of the batch: one dish for both.
            # "created" still holds: undo deletes it with the last entry using it.
            dish_id, recipe = made[key]
            entry.dish_id = dish_id
            after = {"dish_id": dish_id, "created": True, "dish": recipe}
            summary = f"{_label(entry)} → Gericht „{data.name}“"
        elif sure:
            dish = await _create_dish(db, data)
            made[key] = (dish.id, recipe)
            entry.dish_id = dish.id
            after = {"dish_id": dish.id, "created": True, "dish": recipe}
            summary = f"{_label(entry)}: Gericht mit {_count(data.ingredients)} angelegt"
        else:
            after = {"dish": recipe, "created": True}
            summary = f"{_label(entry)}: Gericht mit {_count(data.ingredients)} anlegen"
    else:
        result.done += 1  # leftovers, eating out: nothing to buy from a recipe
        return True
    await log.record(
        db, kind=KIND, target=f"entry:{entry.id}", summary=summary, reason=answer.grund.strip(),
        before={"dish_id": None, "title": entry.title}, after=after,
        status="applied" if sure else "suggested", unsure=not sure, run_id=run_id,
    )
    result.done += 1
    if sure:
        result.changed += 1
    else:
        result.suggested += 1
    return True


async def _settle(db: AsyncSession, ai, batch: list[_Sent], result: TaskResult, run_id: str) -> None:
    """Ask about one batch, apply the answers to the entries as they are now, commit.

    The dishes are read for each batch, so Claude sees those the batches
    before made and links them instead of making them again.
    """
    dishes = [(dish_id, name) for dish_id, name in (await db.execute(
        select(Dish.id, Dish.name).where(Dish.draft.is_(False)).order_by(Dish.name).limit(MAX_DISHES)
    )).all()]

    answers = await _ask(ai, dishes, batch)

    # A person may have changed entries and dishes while Claude was asked: read them again.
    current = {e.id: e for e in (await db.execute(
        select(MealPlanEntry).where(MealPlanEntry.id.in_([sent.id for sent in batch]))
        .execution_options(populate_existing=True)
    )).scalars()}
    chosen = {a.gericht_id for a in answers.values()} & {dish_id for dish_id, _ in dishes}
    names = dict((await db.execute(
        select(Dish.id, Dish.name).where(Dish.id.in_(chosen), Dish.draft.is_(False))
    )).all()) if chosen else {}
    made: _Made = {}
    now = _now()
    for sent in batch:
        answer, entry = answers.get(sent.id), current.get(sent.id)
        if answer is None or entry is None or entry.dish_id is not None or entry.title != sent.title:
            continue  # unanswered, or deleted, given a dish or retitled meanwhile: later
        if await _apply(db, entry, answer, names, made, result, run_id):
            entry.groomed_at = now
    await db.commit()


async def run(db: AsyncSession, ai, *, run_id: str, today: date, limit: int = 20) -> TaskResult:
    """Look at up to `limit` open entries, soonest first, BATCH per Claude
    request; commits after each batch.

    `more` is set when entries beyond the limit wait and this run settled at
    least one: a run that got nowhere asks for no follow-up. An AIError (no
    key, Claude unreachable, an unreadable answer) propagates unchanged; the
    batches before it stay committed, its own batch marks nothing.
    """
    result = TaskResult()
    entries = (await db.execute(
        select(MealPlanEntry).where(is_open(MealPlanEntry, today))
        .order_by(MealPlanEntry.day, MealPlanEntry.id).limit(limit + 1)
    )).scalars().all()
    if not entries:
        return result
    waiting = len(entries) > limit
    # Plain copies: the ORM objects are read again before an answer is applied.
    open_entries = [_Sent(e.id, e.title, e.note, len(e.persons)) for e in entries[:limit]]
    for start in range(0, len(open_entries), BATCH):
        await _settle(db, ai, open_entries[start:start + BATCH], result, run_id)
    result.more = waiting and result.done > 0
    return result


# --- Undo and accept from the log ---


async def _plan_entry(db: AsyncSession, row: GroomLog) -> MealPlanEntry | None:
    entry_id = int(row.target.removeprefix("entry:"))
    return await db.get(MealPlanEntry, entry_id, populate_existing=True)


def _as_made(dish: Dish, made: dict) -> bool:
    """The recipe still says what the groomer wrote (`made`, a DishIn; apply_dish
    strips its texts), and nobody has linked a product or set packs by hand."""
    return (
        (dish.name, dish.description, dish.instructions, dish.servings)
        == (made["name"], made["description"].strip(), made["instructions"].strip(), made["servings"])
        and [(i.name, i.amount, i.staple) for i in dish.ingredients]
        == [(i["name"], i["amount"], i["staple"]) for i in made["ingredients"]]
        and all(i.link_state != "manual" for i in dish.ingredients)
    )


async def _still_the_groomers(db: AsyncSession, dish: Dish, made: dict, entry_id: int) -> bool:
    """The dish is as the groomer made it and no other entry uses it."""
    if not _as_made(dish, made):
        return False  # a person has edited it: their work stays
    others = await db.execute(
        select(func.count()).select_from(MealPlanEntry)
        .where(MealPlanEntry.dish_id == dish.id, MealPlanEntry.id != entry_id)
    )
    return others.scalar_one() == 0


async def _undo(db: AsyncSession, row: GroomLog) -> None:
    """Take the dish off the entry; delete it if the groomer made it and nobody else has it.

    The entry keeps groomed_at: a person has decided, the groomer stays away.
    """
    entry = await _plan_entry(db, row)
    if entry is None or entry.dish_id is None:
        return  # the entry or its dish was deleted meanwhile: nothing to put back
    if entry.dish_id != row.after["dish_id"]:
        raise GroomConflict("Der Eintrag hat inzwischen ein anderes Gericht.")
    entry.dish_id = None
    if row.after.get("created"):
        dish = await db.get(Dish, row.after["dish_id"], populate_existing=True)
        if dish is not None and await _still_the_groomers(db, dish, row.after["dish"], entry.id):
            await delete_dish(db, dish)


async def release_dish(db: AsyncSession, entry: MealPlanEntry) -> bool:
    """Take back the dish the groomer gave `entry`, just as undo in the log
    does; False (and nothing done) when its dish is not from the groomer.

    For an entry that gets another title: the dish was for the old one. Call
    it before changing `entry`; the caller commits.
    """
    row = (await db.execute(
        select(GroomLog)
        .where(GroomLog.kind == KIND, GroomLog.target == f"entry:{entry.id}", GroomLog.status == "applied")
        .order_by(GroomLog.id.desc()).limit(1)
    )).scalar_one_or_none()
    if row is None or row.after["dish_id"] != entry.dish_id:
        return False
    await log.undo(db, row)
    return True


async def _accept(db: AsyncSession, row: GroomLog) -> None:
    """Apply a suggestion: link the saved dish, or make the new one now."""
    if row.status != "suggested":
        return  # this kind applies nothing unsure: confirming only clears the flag
    entry = await _plan_entry(db, row)
    if entry is None:
        raise GroomConflict("Den Eintrag gibt es nicht mehr.")
    if entry.dish_id is not None:
        raise GroomConflict("Der Eintrag hat inzwischen ein Gericht.")
    if entry.title != row.before["title"]:
        raise GroomConflict("Der Eintrag wurde inzwischen geändert.")
    if row.after.get("created"):
        dish = await _create_dish(db, DishIn.model_validate(row.after["dish"]))
        row.after = {**row.after, "dish_id": dish.id}  # what undo needs
    else:
        dish = await db.get(Dish, row.after["dish_id"], populate_existing=True)
        if dish is None:
            raise GroomConflict("Das Gericht gibt es nicht mehr.")
    entry.dish_id = dish.id


log.register(KIND, Handlers(undo=_undo, accept=_accept))
