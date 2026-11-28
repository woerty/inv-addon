from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Float, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class CatFood(Base):
    """A kind of food with its unit and the amounts offered as buttons."""

    __tablename__ = "cat_foods"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    unit: Mapped[str] = mapped_column(String, nullable=False, default="")
    # JSON list of numbers, e.g. "[0.5, 1, 2]".
    amounts: Mapped[str] = mapped_column(Text, nullable=False, default="[1]")


class CatFeeding(Base):
    """The cats got this much of one food at one time.

    Deliberately no cat and no person: the household does not tell the cats
    apart yet. `food` and `unit` are copied in, not referenced, so the log
    keeps its meaning after a food is renamed, re-united or deleted.
    """

    __tablename__ = "cat_feedings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    food: Mapped[str] = mapped_column(String, nullable=False)
    amount: Mapped[float] = mapped_column(Float, nullable=False)
    unit: Mapped[str] = mapped_column(String, nullable=False, default="")
    # Naive UTC, set by the application (not the DB server, whose TimeZone
    # differs between Postgres and SQLite, see inventory_log.timestamp).
    fed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
