"""Cat feeding log: what the cats got, how much, and when.

Used by the web page and by the scanner terminal. Like the persons router it
has no auth of its own; the terminal reads everything it needs from /status
in one call.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.cat import CatFeeding, CatFood
from app.schemas.cat import (
    FeedingCreate,
    FeedingResponse,
    FoodRequest,
    FoodResponse,
    FoodTotal,
    StatusResponse,
)

router = APIRouter()

# "Today" is the household's day, not the server's (the container runs in UTC).
try:
    LOCAL_TZ: timezone | ZoneInfo = ZoneInfo("Europe/Berlin")
except ZoneInfoNotFoundError:  # image without tzdata
    LOCAL_TZ = timezone.utc


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _start_of_today(now: datetime) -> datetime:
    """Local midnight as naive UTC."""
    local = now.replace(tzinfo=timezone.utc).astimezone(LOCAL_TZ)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.astimezone(timezone.utc).replace(tzinfo=None)


def _food_response(food: CatFood) -> FoodResponse:
    try:
        amounts = [float(a) for a in json.loads(food.amounts)]
    except (ValueError, TypeError):
        amounts = [1.0]
    return FoodResponse(id=food.id, name=food.name, unit=food.unit, amounts=amounts)


def _feeding_response(f: CatFeeding, now: datetime) -> FeedingResponse:
    return FeedingResponse(
        id=f.id,
        food=f.food,
        amount=f.amount,
        unit=f.unit,
        fed_at=f.fed_at.replace(tzinfo=timezone.utc),
        seconds_ago=max(0, int((now - f.fed_at).total_seconds())),
    )


# ---------- status ----------


@router.get("/status", response_model=StatusResponse)
async def get_status(db: AsyncSession = Depends(get_db)):
    now = _utcnow()
    foods = (await db.execute(select(CatFood).order_by(CatFood.id))).scalars().all()
    last = (
        await db.execute(
            select(CatFeeding).order_by(CatFeeding.fed_at.desc(), CatFeeding.id.desc()).limit(1)
        )
    ).scalar_one_or_none()
    totals = (
        await db.execute(
            select(
                CatFeeding.food,
                CatFeeding.unit,
                func.sum(CatFeeding.amount),
                func.count(),
                func.min(CatFeeding.fed_at),
            )
            .where(CatFeeding.fed_at >= _start_of_today(now))
            .group_by(CatFeeding.food, CatFeeding.unit)
        )
    ).all()
    totals.sort(key=lambda row: row[4])  # in the order the day went
    return StatusResponse(
        foods=[_food_response(f) for f in foods],
        last=_feeding_response(last, now) if last else None,
        today=[
            FoodTotal(food=food, unit=unit, amount=float(amount), count=count)
            for food, unit, amount, count, _ in totals
        ],
    )


# ---------- feedings ----------


@router.get("/feedings", response_model=list[FeedingResponse])
async def list_feedings(
    limit: int = Query(default=100, ge=1, le=1000),
    db: AsyncSession = Depends(get_db),
):
    now = _utcnow()
    rows = (
        await db.execute(
            select(CatFeeding).order_by(CatFeeding.fed_at.desc(), CatFeeding.id.desc()).limit(limit)
        )
    ).scalars()
    return [_feeding_response(f, now) for f in rows]


@router.post("/feedings", response_model=FeedingResponse, status_code=201)
async def create_feeding(req: FeedingCreate, db: AsyncSession = Depends(get_db)):
    food = await db.get(CatFood, req.food_id)
    if food is None:
        raise HTTPException(status_code=404, detail="Futter nicht gefunden")

    now = _utcnow()
    fed_at = now
    if req.fed_at is not None:
        fed_at = req.fed_at
        if fed_at.tzinfo is not None:
            fed_at = fed_at.astimezone(timezone.utc).replace(tzinfo=None)
        if fed_at > now + timedelta(minutes=5):
            raise HTTPException(status_code=422, detail="Zeitpunkt liegt in der Zukunft")

    feeding = CatFeeding(food=food.name, amount=req.amount, unit=food.unit, fed_at=fed_at)
    db.add(feeding)
    await db.commit()
    await db.refresh(feeding)
    return _feeding_response(feeding, now)


@router.delete("/feedings/{feeding_id}")
async def delete_feeding(feeding_id: int, db: AsyncSession = Depends(get_db)):
    feeding = await db.get(CatFeeding, feeding_id)
    if feeding is None:
        raise HTTPException(status_code=404, detail="Eintrag nicht gefunden")
    await db.delete(feeding)
    await db.commit()
    return {"message": "Eintrag gelöscht."}


# ---------- foods ----------


async def _name_taken(db: AsyncSession, name: str, except_id: int | None = None) -> bool:
    query = select(CatFood).where(CatFood.name == name)
    if except_id is not None:
        query = query.where(CatFood.id != except_id)
    return (await db.execute(query)).scalar_one_or_none() is not None


def _clean(req: FoodRequest) -> tuple[str, str, str]:
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Name fehlt")
    amounts = sorted(set(req.amounts))
    return name, req.unit.strip(), json.dumps(amounts)


@router.get("/foods", response_model=list[FoodResponse])
async def list_foods(db: AsyncSession = Depends(get_db)):
    foods = (await db.execute(select(CatFood).order_by(CatFood.id))).scalars().all()
    return [_food_response(f) for f in foods]


@router.post("/foods", response_model=FoodResponse, status_code=201)
async def create_food(req: FoodRequest, db: AsyncSession = Depends(get_db)):
    name, unit, amounts = _clean(req)
    if await _name_taken(db, name):
        raise HTTPException(status_code=409, detail=f'Futter "{name}" existiert bereits.')
    food = CatFood(name=name, unit=unit, amounts=amounts)
    db.add(food)
    await db.commit()
    await db.refresh(food)
    return _food_response(food)


@router.put("/foods/{food_id}", response_model=FoodResponse)
async def update_food(food_id: int, req: FoodRequest, db: AsyncSession = Depends(get_db)):
    name, unit, amounts = _clean(req)
    food = await db.get(CatFood, food_id)
    if food is None:
        raise HTTPException(status_code=404, detail="Futter nicht gefunden")
    if await _name_taken(db, name, except_id=food_id):
        raise HTTPException(status_code=409, detail=f'Futter "{name}" existiert bereits.')
    food.name, food.unit, food.amounts = name, unit, amounts
    await db.commit()
    await db.refresh(food)
    return _food_response(food)


@router.delete("/foods/{food_id}")
async def delete_food(food_id: int, db: AsyncSession = Depends(get_db)):
    food = await db.get(CatFood, food_id)
    if food is None:
        raise HTTPException(status_code=404, detail="Futter nicht gefunden")
    await db.delete(food)
    await db.commit()
    return {"message": f'Futter "{food.name}" gelöscht.'}
