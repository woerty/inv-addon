"""The groomer's log: every change it made or suggested, one row each.

`before` and `after` hold what undo and accept need to put things back or
into place; `target` names what was changed ("ean:<barcode>",
"zutat:<key>", "entry:<id>", ...), so later runs and the household can see
what has been decided about it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, Integer, String, Text, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class GroomLog(Base):
    __tablename__ = "groom_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False,
        default=lambda: datetime.now(UTC).replace(tzinfo=None),
        server_default=func.now(),
    )
    #: Which groomer task wrote the row: "ingredient_link", "equivalent", ...
    kind: Mapped[str] = mapped_column(String, nullable=False, index=True)
    target: Mapped[str] = mapped_column(String, nullable=False, index=True)
    #: One line for the household, in German.
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    #: Why the groomer decided so (the model's reason, if it gave one).
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    before: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    after: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    #: "applied", "suggested" (waits for accept), "undone" or "dismissed".
    status: Mapped[str] = mapped_column(String, nullable=False, index=True)
    #: The groomer was not sure: an applied change asks to be checked.
    unsure: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    #: Groups the rows of one groomer run.
    run_id: Mapped[str] = mapped_column(String, nullable=False, default="", server_default="")
