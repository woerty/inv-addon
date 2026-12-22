"""The week plan and the dishes as the ass3 link hands them out, and the job
that puts the shopping need into the Picnic cart.

Two phone apps and a web page read these payloads by exactly these names, so
they are written out here instead of following the planner page's schemas.
Days are ISO strings. The commands themselves are in app.services.ass3_link.

Spec: docs/superpowers/specs/2026-12-20-haushalt-apps-design.md, 7.3.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.meal_plan import Dish, DishIngredient, MealPlanEntry
from app.models.person import Person
from app.models.picnic import PicnicProduct
from app.services import meal_plan, plan_ops
from app.services.groomer.entries import is_open
from app.services.picnic.catalog import picnic_image_url
from app.services.picnic.client import (
    PicnicClientProtocol,
    PicnicNotConfigured,
    PicnicReauthRequired,
    is_about_the_product,
    is_block,
)
from app.services.restock import restock_lock

# Below the link's logger, so it shows in the add-on log as well.
log = logging.getLogger("ass3_link.cart_job")

#: Longest stretch one command may cover.
MAX_DAYS = 14
#: Days of the plan in the mirror: today, tomorrow, the day after.
MEALS_DAYS = 3
DISHES_LIMIT = 500
#: Between two cart calls of a job: Picnic blocks accounts on bursts.
CART_JOB_PAUSE_S = 2.5
#: Longest job: as many lines as the link's Picnic window admits at once.
CART_JOB_MAX_LINES = 40

# Shown in the apps, hence German.
NO_LOGIN = "Picnic-Anmeldung fehlt oder ist abgelaufen."
UNREACHABLE = "Picnic nicht erreichbar"
BLOCKED = "Picnic nimmt gerade keine Anfragen an"
NOT_TRIED = "nicht mehr versucht"
CRASHED = "Zuhause ist ein Fehler passiert."


def berlin_today() -> date:
    return datetime.now(ZoneInfo("Europe/Berlin")).date()


# --- The plan ---


def persons_payload(persons: Iterable[Person]) -> list[dict[str, Any]]:
    """Who eats, by id and name only: preferences stay in the house."""
    return [{"id": p.id, "name": p.name} for p in persons]


def entry_payload(entry: MealPlanEntry, *, today: date, groomer_enabled: bool) -> dict[str, Any]:
    dish = entry.dish
    return {
        "id": entry.id,
        "day": entry.day.isoformat(),
        "slot": entry.slot,
        "position": entry.position,
        "title": entry.title,
        "note": entry.note,
        "servings": entry.servings,
        "proposed": entry.proposed,
        "person_ids": [p.id for p in entry.persons],
        "dish_id": entry.dish_id,
        "dish_name": dish.name if dish else None,
        # Ingredients whose product the groomer asks to check.
        "unsure": sum(i.link_state == "unsure" for i in dish.ingredients) if dish else 0,
        # The groomer will still look for a dish.
        "pending": groomer_enabled and is_open(entry, today),
    }


async def plan_week(
    db: AsyncSession, start: date, days: int, *, today: date, groomer_enabled: bool
) -> dict[str, Any]:
    """The plan for `days` days from `start`, in plan order, with the household."""
    end = start + timedelta(days=days - 1)
    entries = await meal_plan.load_range(db, start, end)
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "today": today.isoformat(),
        "persons": persons_payload(await meal_plan.resolve_persons(db, None)),
        "entries": [entry_payload(e, today=today, groomer_enabled=groomer_enabled) for e in entries],
        "groomer_enabled": groomer_enabled,
    }


async def build_meals(db: AsyncSession, today: date, *, groomer_enabled: bool) -> dict[str, Any]:
    """The next days' meals for the snapshot, proposals included: the entries as plan_week has them."""
    week = await plan_week(db, today, MEALS_DAYS, today=today, groomer_enabled=groomer_enabled)
    return {
        "start": week["start"],
        "days": MEALS_DAYS,
        "persons": week["persons"],
        "entries": week["entries"],
    }


async def meals_fingerprint(db: AsyncSession, today: date, *, groomer_enabled: bool) -> tuple[str, str]:
    """Changes whenever build_meals does, and at midnight. Taken from the whole
    payload, so nothing in it may change by itself, like a time of reading."""
    meals = await build_meals(db, today, groomer_enabled=groomer_enabled)
    return today.isoformat(), json.dumps(meals, sort_keys=True)


# --- Dishes ---


async def dishes_list(db: AsyncSession) -> dict[str, Any]:
    """The household's dishes to pick from, by name, with how many ingredients each has."""
    rows = await db.execute(
        select(Dish.id, Dish.name, Dish.servings, func.count(DishIngredient.id))
        .outerjoin(DishIngredient, DishIngredient.dish_id == Dish.id)
        .where(Dish.draft.is_(False))
        .group_by(Dish.id, Dish.name, Dish.servings)
        .order_by(Dish.name, Dish.id)
        .limit(DISHES_LIMIT)
    )
    return {
        "dishes": [
            {"id": dish_id, "name": name, "servings": servings, "ingredients": ingredients}
            for dish_id, name, servings, ingredients in rows.all()
        ]
    }


def _product_payload(
    ingredient: DishIngredient, products: dict[str, PicnicProduct]
) -> dict[str, Any] | None:
    """The linked Picnic product as the catalog cache knows it; None without a link."""
    if ingredient.picnic_id is None:
        return None
    product = products.get(ingredient.picnic_id)
    return {
        "picnic_id": ingredient.picnic_id,
        "name": product.name if product else ingredient.picnic_name or ingredient.name,
        "unit_quantity": product.unit_quantity if product else None,
        "image_url": picnic_image_url(product.image_id) if product and product.image_id else None,
        "price_cents": product.last_price_cents if product else None,
    }


async def dish_payload(db: AsyncSession, dish: Dish) -> dict[str, Any]:
    """The whole recipe, with what is bought for it. No request to Picnic."""
    picnic_ids = {i.picnic_id for i in dish.ingredients if i.picnic_id is not None}
    rows = await db.execute(select(PicnicProduct).where(PicnicProduct.picnic_id.in_(picnic_ids)))
    products = {p.picnic_id: p for p in rows.scalars()}
    return {
        "id": dish.id,
        "name": dish.name,
        "description": dish.description,
        "instructions": dish.instructions,
        "servings": dish.servings,
        # Drafts are readable: a proposal points at one.
        "draft": dish.draft,
        "ingredients": [
            {
                "name": i.name,
                "amount": i.amount,
                "staple": i.staple,
                "link_state": i.link_state,
                "packs": i.packs,
                "product": _product_payload(i, products),
            }
            for i in dish.ingredients
        ],
    }


# --- The need into the cart ---


@dataclass
class CartJob:
    """Filling the Picnic cart in the background; lives in memory only."""

    id: str
    total: int
    started_at: datetime
    state: Literal["running", "done", "stopped"] = "running"
    #: Lines Picnic was asked for, whatever came of it.
    done: int = 0
    added: list[dict[str, Any]] = field(default_factory=list)  # {picnic_id, name, count}
    failed: list[dict[str, Any]] = field(default_factory=list)  # {picnic_id, name, error}
    #: Why it stopped before the last line.
    reason: str | None = None
    finished_at: datetime | None = None

    def payload(self) -> dict[str, Any]:
        """The job as it is now; a copy, the job goes on."""
        return asdict(self) | {
            "started_at": self.started_at.isoformat(timespec="seconds"),
            "finished_at": self.finished_at.isoformat(timespec="seconds") if self.finished_at else None,
        }


async def run_cart_job(
    job: CartJob,
    lines: list[tuple[str, int, str]],
    *,
    picnic_factory: Callable[[], PicnicClientProtocol],
    pause_s: float,
) -> None:
    """Put the lines (picnic_id, count, name) into the cart, one after the
    other, and note in `job` what came of each. Raises nothing but its own
    cancellation. The caller has claimed the cart (app.services.cart_claim)."""
    reason: str | None = CRASHED  # so also when cancelled
    try:
        reason = await _add_lines(job, lines, picnic_factory, pause_s)
    except Exception:
        log.exception("cart job %s crashed", job.id)
    finally:
        for picnic_id, _count, name in lines[job.done:]:
            job.failed.append({"picnic_id": picnic_id, "name": name, "error": NOT_TRIED})
        job.reason = reason
        job.state = "stopped" if reason else "done"
        job.finished_at = datetime.now(UTC)
        log.info("cart job %s %s: %d of %d lines added", job.id, job.state, len(job.added), job.total)


async def _add_lines(
    job: CartJob,
    lines: list[tuple[str, int, str]],
    picnic_factory: Callable[[], PicnicClientProtocol],
    pause_s: float,
) -> str | None:
    """Work through the lines; the reason when it has to stop before the last one.

    No line is tried twice: an add whose answer got lost may have worked."""
    for position, (picnic_id, count, name) in enumerate(lines):
        if position:
            await asyncio.sleep(pause_s)
        try:
            # Not around the pause: a restock would wait for the whole job.
            async with restock_lock:
                with plan_ops.changing_cart():
                    await picnic_factory().add_product(picnic_id, count=count)
        except (PicnicNotConfigured, PicnicReauthRequired):
            return NO_LOGIN
        except Exception as exc:
            if not is_about_the_product(exc):
                log.warning("cart job %s: adding %s failed", job.id, picnic_id, exc_info=True)
                reason = BLOCKED if is_block(exc) else UNREACHABLE
                job.failed.append({"picnic_id": picnic_id, "name": name, "error": reason})
                job.done += 1
                return reason  # don't keep knocking
            job.failed.append({"picnic_id": picnic_id, "name": name, "error": exc.message or exc.code})
        else:
            job.added.append({"picnic_id": picnic_id, "name": name, "count": count})
        job.done += 1
    return None
