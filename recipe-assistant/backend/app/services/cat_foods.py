"""The cats' foods, each with its unit and the amounts offered as buttons: for the page
(app.routers.cats) and the apps (app.services.ass3_pflege). The feeding log has copies of
name and unit, so it stays as it is whatever happens to a food."""

from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.cat import CatFood


class FoodExists(Exception):
    """Another food has this name."""


def amounts_of(food: CatFood) -> list[float]:
    try:
        return [float(a) for a in json.loads(food.amounts)]
    except (ValueError, TypeError):
        return [1.0]


def in_order(amounts: list[float]) -> list[float]:
    """As they are stored: sorted, each once."""
    return sorted(set(amounts))


async def all_foods(db: AsyncSession) -> list[CatFood]:
    return list(await db.scalars(select(CatFood).order_by(CatFood.id)))


async def save_food(
    db: AsyncSession, food: CatFood | None, name: str, unit: str, amounts: list[float]
) -> CatFood:
    """Change `food`, or make a new one. FoodExists when another one has the name, also in
    other letters ("nass", "Nass"). Flushes, the caller commits."""
    if food is None or food.name != name:
        others = [f for f in await all_foods(db) if food is None or f.id != food.id]
        if any(f.name.casefold() == name.casefold() for f in others):
            raise FoodExists(name)
    if food is None:
        food = CatFood()
        db.add(food)
    food.name, food.unit, food.amounts = name, unit, json.dumps(in_order(amounts))
    try:
        await db.flush()
    except IntegrityError:  # somebody else has just taken it
        await db.rollback()
        raise FoodExists(name) from None
    return food


async def delete_food(db: AsyncSession, food: CatFood) -> None:
    """Flushes, the caller commits."""
    await db.delete(food)
    await db.flush()
