from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class LinkOperation(Base):
    """An act the ass3 link has booked, under the id its app gave it. Stored in
    the booking's own transaction, so the same act sent again gets this answer
    and is not booked twice (app.services.ass3_vorrat.book_once)."""

    __tablename__ = "link_operations"

    op: Mapped[str] = mapped_column(String, primary_key=True)
    action: Mapped[str] = mapped_column(String, nullable=False)
    #: The answer's `data`, as it went out the first time.
    result: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    #: Naive UTC, set by the app.
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_now, index=True)
