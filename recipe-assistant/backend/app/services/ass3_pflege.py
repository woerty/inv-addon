"""The groomer's list and the cats' foods over the ass3 link: arguments, payloads and
commands. What is done is the page's, in app.services.groomer.acts and
app.services.cat_foods; here nothing changes that the person has not seen (`seen`)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any

from pydantic import Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.cat import CatFood
from app.models.groom import GroomLog
from app.schemas.cat import Amount
from app.schemas.groomer import GroomLogOut
from app.services.ai_json import get_ai_client, has_key
from app.services.ass3_vorrat import set_or_conflict
from app.services.cat_foods import FoodExists, all_foods, amounts_of, delete_food, in_order, save_food
from app.services.groomer import acts, runner
from app.services.groomer.log import GroomConflict
from app.services.link_base import Args, CommandError, EmptyArgs, RowId

#: As much of a German sentence as goes into an error.
MAX_SENTENCE = 200


class GroomLogArgs(Args):
    open: bool
    limit: Annotated[int, Field(ge=1, le=50)] = 50
    offset: Annotated[int, Field(ge=0, le=10_000)] = 0


class GroomActionArgs(Args):
    id: RowId
    action: acts.Action


class FoodSeen(Args):
    """What the person had on the screen. Only compared: the page sets no limits."""

    name: str
    unit: str
    amounts: list[float]


class CatFoodPutArgs(Args):
    # None = a new food.
    id: RowId | None = None
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
    unit: Annotated[str, StringConstraints(strip_whitespace=True, max_length=20)]
    amounts: Annotated[list[Amount], Field(min_length=1, max_length=5)]
    # None for a new one.
    seen: FoodSeen | None = None


class CatFoodDeleteArgs(Args):
    id: RowId
    seen: FoodSeen


# ── The groomer ──


def _iso(at: datetime | None) -> str | None:
    """The database and the runner have naive UTC."""
    return at.replace(tzinfo=UTC).isoformat(timespec="seconds") if at is not None else None


def groom_payload(entry: GroomLog) -> dict[str, Any]:
    shown = GroomLogOut.model_validate(entry)
    return {
        "id": shown.id,
        "created_at": _iso(entry.created_at),
        "kind": shown.kind,
        "summary": shown.summary,
        "reason": shown.reason,
        "status": shown.status,
        "unsure": shown.unsure,
        "can_undo": shown.can_undo,
        "can_accept": shown.can_accept,
    }


async def groom_status(db: AsyncSession) -> dict[str, Any]:
    last = runner.last_run()
    return {
        "enabled": get_settings().groomer_enabled,
        "has_key": has_key(get_ai_client()),
        "running": runner.is_running(),
        "finished_at": _iso(last.finished_at) if last else None,
        "error": last.error if last else None,
        "picnic_waiting": last.picnic_waiting if last else False,
        "backlog": await runner.backlog(db, runner.local_today()),
        "open": await acts.open_count(db),
    }


async def groom_log_get(db: AsyncSession, args: GroomLogArgs) -> dict[str, Any]:
    """The log, newest first, and how the groomer is: the screen shows both."""
    query = select(GroomLog).order_by(GroomLog.created_at.desc(), GroomLog.id.desc())
    if args.open:
        query = query.where(*acts.OPEN)
    entries = await db.scalars(query.limit(args.limit).offset(args.offset))
    return {"entries": [groom_payload(e) for e in entries], "status": await groom_status(db)}


async def groom_log_action(db: AsyncSession, args: GroomActionArgs) -> dict[str, Any]:
    try:
        entry = await acts.act(db, args.id, args.action)
    except LookupError:
        raise CommandError("not_found") from None
    except GroomConflict as exc:
        raise CommandError(f"groom_conflict: {exc.message[:MAX_SENTENCE]}") from None
    await db.refresh(entry)
    return {"entry": groom_payload(entry), "open": await acts.open_count(db)}


async def groom_run(_args: EmptyArgs) -> dict[str, Any]:
    """Only starts it; the screen follows it through groom_log_get."""
    started, message = acts.run_now()
    return {"started": started, "message": message}


# ── The cats' foods ──


def _food_payload(food: CatFood) -> dict[str, Any]:
    return {"id": food.id, "name": food.name, "unit": food.unit, "amounts": amounts_of(food)}


async def foods_payload(db: AsyncSession) -> list[dict[str, Any]]:
    """All of them, so ass3 can offer the same buttons."""
    return [_food_payload(food) for food in await all_foods(db)]


def _values(food: CatFood | CatFoodPutArgs | FoodSeen) -> tuple[str, str, list[float]]:
    amounts = amounts_of(food) if isinstance(food, CatFood) else food.amounts
    return food.name, food.unit, in_order(amounts)


async def _food_for_update(db: AsyncSession, food_id: int) -> CatFood:
    food = await db.get(CatFood, food_id, with_for_update=True)
    if food is None:
        raise CommandError("not_found")
    return food


async def cat_food_put(db: AsyncSession, args: CatFoodPutArgs) -> dict[str, Any]:
    """Make a food or change one; the caller commits. A new one that is there already, just
    so, was sent twice."""
    if args.id is not None:
        food = await _food_for_update(db, args.id)
        there = not set_or_conflict(_values(food), _values(args), args.seen and _values(args.seen))
    else:
        food = next((f for f in await all_foods(db) if _values(f) == _values(args)), None)
        there = food is not None
    if not there:
        try:
            food = await save_food(db, food, args.name, args.unit, args.amounts)
        except FoodExists:
            raise CommandError("food_exists") from None
    return {"food": _food_payload(food), "foods": await foods_payload(db)}


async def cat_food_delete(db: AsyncSession, args: CatFoodDeleteArgs) -> dict[str, Any]:
    food = await _food_for_update(db, args.id)
    if _values(food) != _values(args.seen):
        raise CommandError("changed_meanwhile")
    await delete_food(db, food)
    return {"foods": await foods_payload(db)}
