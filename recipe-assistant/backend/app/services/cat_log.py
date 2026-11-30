"""Writing the cat feeding log — for the router (web page, terminal) and for
the commands that come from ass3."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.cat import CatFeeding, CatFood


class FeedingInFuture(Exception):
    pass


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def record_feeding(
    db: AsyncSession, food: CatFood, amount: float, fed_at: datetime | None = None, *, now: datetime | None = None
) -> CatFeeding:
    """Log ``amount`` of ``food``; ``fed_at`` None = now, given = backdated
    (aware or naive UTC). Commits."""
    now = now or utcnow()
    at = now
    if fed_at is not None:
        at = fed_at.astimezone(timezone.utc).replace(tzinfo=None) if fed_at.tzinfo is not None else fed_at
        if at > now + timedelta(minutes=5):
            raise FeedingInFuture
    feeding = CatFeeding(food=food.name, amount=amount, unit=food.unit, fed_at=at)
    db.add(feeding)
    await db.commit()
    await db.refresh(feeding)
    return feeding
