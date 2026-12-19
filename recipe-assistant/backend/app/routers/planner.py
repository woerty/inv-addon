"""Meal planner: dishes, the week plan, the shopping need, the planning assistant.

Logic lives in app.services.meal_plan and app.services.ai_planner; this module
validates, owns the transaction (services only flush) and talks to Picnic.

Picnic is asked live in two places only: reading cart and open orders for the
need (cached for a minute, because the date range gets changed a lot while
planning), and putting the need into the cart. The cart is never checked out.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import date, datetime
from zoneinfo import ZoneInfo

import anthropic
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.models.meal_plan import Dish, DishIngredient, MealPlanEntry
from app.schemas.planner import (
    MAX_RANGE_DAYS,
    AssistantRequest,
    AssistantResponse,
    CartLine,
    DishIn,
    DishOut,
    EntryCopy,
    EntryIn,
    EntryOut,
    EntryUpdate,
    IngredientLink,
    LinkSuggestion,
    NeedsResponse,
    ProposalsRequest,
    ToCartFailure,
    ToCartRequest,
    ToCartResponse,
)
from app.services import ai_planner, meal_plan
from app.services.meal_plan import PlanError
from app.services.picnic.client import (
    PicnicAPIError,
    PicnicClientProtocol,
    PicnicNotConfigured,
    PicnicReauthRequired,
    get_picnic_client,
)
from app.services.restock import _cart_and_incoming, restock_lock

log = logging.getLogger("planner.router")

router = APIRouter()

#: How long cart and open orders are reused between need calculations.
LIVE_MAX_AGE = 60.0
#: Pause between cart adds; Picnic blocks accounts that send bursts.
CART_ADD_PAUSE = 0.3

_live: tuple[float, dict[str, int], dict[str, int]] | None = None


def _picnic_enabled() -> bool:
    settings = get_settings()
    return bool(settings.picnic_email and settings.picnic_password)


def _check_range(start: date, end: date) -> None:
    if end < start:
        raise HTTPException(status_code=422, detail="Das Ende liegt vor dem Anfang.")
    if (end - start).days >= MAX_RANGE_DAYS:
        raise HTTPException(status_code=422, detail=f"Höchstens {MAX_RANGE_DAYS} Tage auf einmal.")


async def _dish_or_404(db: AsyncSession, dish_id: int) -> Dish:
    dish = await db.get(Dish, dish_id)
    if dish is None:
        raise HTTPException(status_code=404, detail="Gericht nicht gefunden")
    return dish


async def _entry_or_404(db: AsyncSession, entry_id: int) -> MealPlanEntry:
    entry = await db.get(MealPlanEntry, entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="Eintrag nicht gefunden")
    return entry


# --- Dishes ---


@router.get("/dishes", response_model=list[DishOut])
async def list_dishes(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Dish).where(Dish.draft.is_(False)).order_by(Dish.name))
    return result.scalars().all()


@router.post("/dishes", response_model=DishOut, status_code=201)
async def create_dish(body: DishIn, db: AsyncSession = Depends(get_db)):
    dish = Dish()
    await meal_plan.apply_dish(db, dish, body)
    db.add(dish)
    await db.commit()
    return dish


@router.get("/dishes/{dish_id}", response_model=DishOut)
async def get_dish(dish_id: int, db: AsyncSession = Depends(get_db)):
    return await _dish_or_404(db, dish_id)


@router.put("/dishes/{dish_id}", response_model=DishOut)
async def update_dish(dish_id: int, body: DishIn, db: AsyncSession = Depends(get_db)):
    dish = await _dish_or_404(db, dish_id)
    renamed = dish.name != body.name
    # What the form sends is what was meant: no filling in links behind it.
    await meal_plan.apply_dish(db, dish, body, autolink=False)
    if renamed:
        # Entries copy the name; keep the ones still pointing at the dish in step.
        entries = await db.execute(select(MealPlanEntry).where(MealPlanEntry.dish_id == dish.id))
        for entry in entries.scalars():
            entry.title = dish.name
    await db.commit()
    return dish


@router.delete("/dishes/{dish_id}")
async def delete_dish(dish_id: int, db: AsyncSession = Depends(get_db)):
    dish = await _dish_or_404(db, dish_id)
    await meal_plan.delete_dish(db, dish)
    await db.commit()
    return {"message": f'Gericht "{dish.name}" gelöscht.'}


# --- Ingredient <-> Picnic product ---


@router.get("/link-suggestions", response_model=list[LinkSuggestion])
async def link_suggestions(name: str, db: AsyncSession = Depends(get_db)):
    return await meal_plan.link_suggestions(db, name)


@router.put("/ingredients/{ingredient_id}/link")
async def link_ingredient(
    ingredient_id: int, body: IngredientLink, db: AsyncSession = Depends(get_db)
):
    ingredient = await db.get(DishIngredient, ingredient_id)
    if ingredient is None:
        raise HTTPException(status_code=404, detail="Zutat nicht gefunden")
    changed = await meal_plan.link_ingredient(
        db,
        ingredient,
        body.picnic_id,
        body.picnic_name,
        body.packs,
        same_name=body.same_name,
    )
    await db.commit()
    return {"changed": changed}


# --- Plan ---


@router.get("/plan", response_model=list[EntryOut])
async def get_plan(start: date, end: date, db: AsyncSession = Depends(get_db)):
    _check_range(start, end)
    return [meal_plan.entry_out(e) for e in await meal_plan.load_range(db, start, end)]


@router.post("/plan/entries", response_model=EntryOut, status_code=201)
async def create_entry(body: EntryIn, db: AsyncSession = Depends(get_db)):
    dish = await _dish_or_404(db, body.dish_id) if body.dish_id is not None else None
    try:
        persons = await meal_plan.resolve_persons(db, body.person_ids)
    except PlanError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    entry = MealPlanEntry(
        dish_id=dish.id if dish else None,
        title=(body.title or "").strip() or (dish.name if dish else ""),
        note=body.note.strip(),
        servings=body.servings,
    )
    entry.persons = persons
    db.add(entry)
    await meal_plan.place_entry(db, entry, body.day, body.slot)
    await db.commit()
    return meal_plan.entry_out(entry)


@router.put("/plan/entries/{entry_id}", response_model=EntryOut)
async def update_entry(entry_id: int, body: EntryUpdate, db: AsyncSession = Depends(get_db)):
    entry = await _entry_or_404(db, entry_id)
    sent = body.model_fields_set
    if "title" in sent:
        title = (body.title or "").strip()
        if not title:
            raise HTTPException(status_code=422, detail="Der Titel darf nicht leer sein.")
        entry.title = title
    if "note" in sent:
        entry.note = (body.note or "").strip()
    if "servings" in sent:
        entry.servings = body.servings
    if "person_ids" in sent:
        try:
            entry.persons = await meal_plan.resolve_persons(db, body.person_ids)
        except PlanError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    if sent & {"day", "slot", "index"}:
        day, slot = body.day or entry.day, body.slot or entry.slot
        moved = (day, slot) != (entry.day, entry.slot)
        if moved or body.index is not None:
            await meal_plan.place_entry(db, entry, day, slot, body.index)
    await db.commit()
    return meal_plan.entry_out(entry)


@router.post("/plan/entries/{entry_id}/copy", response_model=EntryOut, status_code=201)
async def copy_entry(entry_id: int, body: EntryCopy, db: AsyncSession = Depends(get_db)):
    source = await _entry_or_404(db, entry_id)
    entry = MealPlanEntry(
        dish_id=source.dish_id,
        title=source.title,
        note=source.note,
        servings=source.servings,
        proposed=source.proposed,
    )
    entry.persons = list(source.persons)
    db.add(entry)
    await meal_plan.place_entry(db, entry, body.day, body.slot)
    await db.commit()
    return meal_plan.entry_out(entry)


@router.delete("/plan/entries/{entry_id}")
async def delete_entry(entry_id: int, db: AsyncSession = Depends(get_db)):
    entry = await _entry_or_404(db, entry_id)
    await db.delete(entry)
    await meal_plan.cleanup_drafts(db)
    await db.commit()
    return {"message": "Eintrag gelöscht."}


async def _proposals(db: AsyncSession, body: ProposalsRequest) -> list[MealPlanEntry]:
    _check_range(body.start, body.end)
    entries = [e for e in await meal_plan.load_range(db, body.start, body.end) if e.proposed]
    if body.ids is not None:
        wanted = set(body.ids)
        entries = [e for e in entries if e.id in wanted]
    return entries


@router.post("/plan/proposals/accept")
async def accept_proposals(body: ProposalsRequest, db: AsyncSession = Depends(get_db)):
    entries = await _proposals(db, body)
    for entry in entries:
        entry.proposed = False
        if entry.dish is not None:
            entry.dish.draft = False  # the dish is the household's now
    await db.commit()
    return {"accepted": len(entries)}


@router.post("/plan/proposals/discard")
async def discard_proposals(body: ProposalsRequest, db: AsyncSession = Depends(get_db)):
    entries = await _proposals(db, body)
    for entry in entries:
        await db.delete(entry)
    await meal_plan.cleanup_drafts(db)
    await db.commit()
    return {"discarded": len(entries)}


# --- Shopping need ---


async def _cart_and_orders(
    db: AsyncSession, client: PicnicClientProtocol
) -> tuple[dict[str, int], dict[str, int], str | None]:
    """Cart and incoming quantities by picnic_id, plus why they are missing.

    A failure is not an error for the caller: the need is still worth showing,
    only without what is already ordered.
    """
    global _live
    if not _picnic_enabled():
        return {}, {}, "Picnic ist nicht eingerichtet."
    if _live is not None and time.monotonic() - _live[0] < LIVE_MAX_AGE:
        return _live[1], _live[2], None
    try:
        cart, incoming = await _cart_and_incoming(db, client)
    except (PicnicNotConfigured, PicnicReauthRequired):
        return {}, {}, "Picnic-Anmeldung fehlt oder ist abgelaufen."
    except PicnicAPIError as exc:
        return {}, {}, f"Picnic hat die Anfrage abgelehnt: {exc.message or exc.code}"
    except Exception:  # noqa: BLE001 - any Picnic failure degrades, never breaks, the need
        log.exception("reading cart and orders for the planner failed")
        return {}, {}, "Korb und offene Bestellungen konnten nicht gelesen werden."
    _live = (time.monotonic(), cart, incoming)
    return cart, incoming, None


def forget_live_cart() -> None:
    """Drop the cached cart, after something changed it (and between tests)."""
    global _live
    _live = None


@router.get("/needs", response_model=NeedsResponse)
async def get_needs(
    start: date,
    end: date,
    include_proposed: bool = False,
    db: AsyncSession = Depends(get_db),
    client: PicnicClientProtocol = Depends(get_picnic_client),
):
    _check_range(start, end)
    cart, incoming, problem = await _cart_and_orders(db, client)
    needs = await meal_plan.compute_needs(
        db, start, end, include_proposed=include_proposed, cart=cart, incoming=incoming
    )
    return NeedsResponse(
        start=start,
        end=end,
        items=needs.items,
        unlinked=needs.unlinked,
        entries=needs.entries,
        entries_without_dish=needs.entries_without_dish,
        picnic_live=problem is None,
        picnic_error=problem,
    )


@router.post("/needs/to-cart", response_model=ToCartResponse)
async def needs_to_cart(
    body: ToCartRequest,
    client: PicnicClientProtocol = Depends(get_picnic_client),
):
    """Put the need into the Picnic cart. Ordering stays with the household."""
    if not _picnic_enabled():
        raise HTTPException(status_code=503, detail={"error": "picnic_not_configured"})
    added: list[CartLine] = []
    failed: list[ToCartFailure] = []
    # Same lock as the restock, so its top-ups and these adds don't interleave.
    async with restock_lock:
        for position, line in enumerate(body.items):
            if position:
                await asyncio.sleep(CART_ADD_PAUSE)
            try:
                await client.add_product(line.picnic_id, count=line.count)
            except (PicnicNotConfigured, PicnicReauthRequired) as exc:
                forget_live_cart()
                raise HTTPException(
                    status_code=503, detail={"error": "picnic_reauth_required"}
                ) from exc
            except PicnicAPIError as exc:
                failed.append(
                    ToCartFailure(picnic_id=line.picnic_id, error=exc.message or exc.code)
                )
            except Exception as exc:  # noqa: BLE001 - Picnic unreachable or blocking
                # Don't keep knocking: report this line and the untried rest.
                log.exception("adding %s to the cart failed", line.picnic_id)
                failed.append(ToCartFailure(picnic_id=line.picnic_id, error=str(exc) or "Fehler"))
                failed += [
                    ToCartFailure(picnic_id=rest.picnic_id, error="nicht mehr versucht")
                    for rest in body.items[position + 1 :]
                ]
                break
            else:
                added.append(line)
    forget_live_cart()
    return ToCartResponse(added=added, failed=failed)


# --- Planning assistant ---


@router.post("/assistant", response_model=AssistantResponse)
async def assistant(
    body: AssistantRequest,
    db: AsyncSession = Depends(get_db),
    client: anthropic.AsyncAnthropic = Depends(ai_planner.get_planner_ai),
):
    _check_range(body.start, body.end)
    today = datetime.now(ZoneInfo("Europe/Berlin")).date()
    context = await ai_planner.build_context(db, body.start, body.end, today)
    messages = ai_planner.build_messages(context, body.message, body.history)
    try:
        draft = await ai_planner.ask(client, messages)
    except ai_planner.PlannerError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    applied = await ai_planner.apply_draft(db, draft, body.start, body.end)
    await db.commit()
    return AssistantResponse(
        reply=applied.reply,
        added=applied.added,
        removed=applied.removed,
        new_dishes=applied.new_dishes,
        skipped=applied.skipped,
    )
