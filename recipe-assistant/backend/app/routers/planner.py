"""Meal planner: dishes, the week plan, the shopping need, the planning assistant.

Logic lives in app.services.meal_plan, app.services.plan_ops (the plan's
writers, shared with the ass3 link) and app.services.ai_planner; this module
validates, owns the transaction (services only flush) and talks to Picnic.

Picnic is asked live in two places only: reading cart and open orders for the
need (cached for a minute, because the date range gets changed a lot while
planning; `fresh` asks anew), and putting the need into the cart. The cart is
never checked out. What speaks against filling it (CartConflict) becomes a 409
in app.main.
"""

from __future__ import annotations

import asyncio
import logging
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
from app.services import ai_planner, meal_plan, plan_ops
from app.services.cart_claim import claim_cart
from app.services.groomer import runner
from app.services.meal_plan import PlanError
from app.services.picnic.client import (
    PicnicClientProtocol,
    PicnicNotConfigured,
    PicnicReauthRequired,
    is_about_the_product,
)
from app.services.picnic.pacing import page_picnic
from app.services.restock import restock_lock

log = logging.getLogger("planner.router")

router = APIRouter()

#: Pause between cart adds; Picnic blocks accounts that send bursts.
CART_ADD_PAUSE = 0.3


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
    runner.request_run("dish")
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
    runner.request_run("dish")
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
    if body.same_name:
        runner.request_run("link")  # others of that name may wait for their packs now
    return {"changed": changed}


# --- Plan ---


@router.get("/plan", response_model=list[EntryOut])
async def get_plan(start: date, end: date, db: AsyncSession = Depends(get_db)):
    _check_range(start, end)
    return [meal_plan.entry_out(e) for e in await meal_plan.load_range(db, start, end)]


@router.post("/plan/entries", response_model=EntryOut, status_code=201)
async def create_entry(body: EntryIn, db: AsyncSession = Depends(get_db)):
    try:
        entry = await plan_ops.create_entry(db, body)
    except plan_ops.NotFound as exc:
        raise HTTPException(status_code=404, detail="Gericht nicht gefunden") from exc
    except PlanError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await db.commit()
    if entry.dish_id is None:
        runner.request_run("entry")
    return meal_plan.entry_out(entry)


@router.put("/plan/entries/{entry_id}", response_model=EntryOut)
async def update_entry(entry_id: int, body: EntryUpdate, db: AsyncSession = Depends(get_db)):
    entry = await _entry_or_404(db, entry_id)
    try:
        reopened = await plan_ops.update_entry(db, entry, body)
    except PlanError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await db.commit()
    if reopened:
        runner.request_run("entry")
    return meal_plan.entry_out(entry)


@router.post("/plan/entries/{entry_id}/copy", response_model=EntryOut, status_code=201)
async def copy_entry(entry_id: int, body: EntryCopy, db: AsyncSession = Depends(get_db)):
    source = await _entry_or_404(db, entry_id)
    entry = await plan_ops.copy_entry(db, source, body.day, body.slot)
    await db.commit()
    if entry.dish_id is None and entry.groomed_at is None:
        runner.request_run("entry")
    return meal_plan.entry_out(entry)


@router.delete("/plan/entries/{entry_id}")
async def delete_entry(entry_id: int, db: AsyncSession = Depends(get_db)):
    entry = await _entry_or_404(db, entry_id)
    await plan_ops.delete_entry(db, entry)
    await db.commit()
    return {"message": "Eintrag gelöscht."}


@router.post("/plan/proposals/accept")
async def accept_proposals(body: ProposalsRequest, db: AsyncSession = Depends(get_db)):
    _check_range(body.start, body.end)
    accepted = await plan_ops.set_proposals(db, body.start, body.end, body.ids, accept=True)
    await db.commit()
    runner.request_run("proposals")
    return {"accepted": accepted}


@router.post("/plan/proposals/discard")
async def discard_proposals(body: ProposalsRequest, db: AsyncSession = Depends(get_db)):
    _check_range(body.start, body.end)
    discarded = await plan_ops.set_proposals(db, body.start, body.end, body.ids, accept=False)
    await db.commit()
    return {"discarded": discarded}


# --- Shopping need ---


@router.get("/needs", response_model=NeedsResponse)
async def get_needs(
    start: date,
    end: date,
    include_proposed: bool = False,
    fresh: bool = False,
    db: AsyncSession = Depends(get_db),
    client: PicnicClientProtocol = Depends(page_picnic),
):
    """`fresh`: ask Picnic now, for a page that knows or fears that the cart changed."""
    _check_range(start, end)
    cart, incoming, problem = await plan_ops.cart_and_orders(
        db, client, enabled=_picnic_enabled(), fresh=fresh
    )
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
    db: AsyncSession = Depends(get_db),
    client: PicnicClientProtocol = Depends(page_picnic),
):
    """Put the need into the Picnic cart. Ordering stays with the household.

    Refused (409) while somebody else fills or orders the cart, and when the
    cart has changed since the need was counted."""
    if not _picnic_enabled():
        raise HTTPException(status_code=503, detail={"error": "picnic_not_configured"})
    # Same lock as the restock, so its top-ups and these adds don't interleave;
    # one that was at work until now has changed the cart.
    with claim_cart("fill"):
        async with restock_lock:
            await plan_ops.recheck_old_cart(db, client)
            plan_ops.require_known_cart()
            return await _fill_cart(client, body.items)


async def _fill_cart(client: PicnicClientProtocol, lines: list[CartLine]) -> ToCartResponse:
    added: list[CartLine] = []
    failed: list[ToCartFailure] = []
    for position, line in enumerate(lines):
        if position:
            await asyncio.sleep(CART_ADD_PAUSE)
        try:
            with plan_ops.changing_cart():
                await client.add_product(line.picnic_id, count=line.count)
        except (PicnicNotConfigured, PicnicReauthRequired) as exc:
            raise HTTPException(
                status_code=503, detail={"error": "picnic_reauth_required"}
            ) from exc
        except Exception as exc:  # noqa: BLE001 - Picnic refuses it, blocks or is unreachable
            if is_about_the_product(exc):
                failed.append(
                    ToCartFailure(picnic_id=line.picnic_id, error=exc.message or exc.code)
                )
                continue
            # Don't keep knocking: report this line and the untried rest.
            log.exception("adding %s to the cart failed", line.picnic_id)
            failed.append(ToCartFailure(picnic_id=line.picnic_id, error=str(exc) or "Fehler"))
            failed += [
                ToCartFailure(picnic_id=rest.picnic_id, error="nicht mehr versucht")
                for rest in lines[position + 1 :]
            ]
            break
        else:
            added.append(line)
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
    runner.request_run("assistant")
    return AssistantResponse(
        reply=applied.reply,
        added=applied.added,
        removed=applied.removed,
        new_dishes=applied.new_dishes,
        skipped=applied.skipped,
    )
