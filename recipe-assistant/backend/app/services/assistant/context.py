"""What every assistant tool gets: the turn's context, its budget, ToolError; and what
the loop and the tools share."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import wraps
from typing import TYPE_CHECKING, Literal

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.services.assistant.limits import (
    MAX_PICNIC_READS_PER_TURN,
    MAX_SEARCHES_PER_TURN,
    MAX_SELECTS_PER_TURN,
)

if TYPE_CHECKING:
    from app.services.assistant.picnic_reads import AssistantPicnic


class ToolError(Exception):
    """A tool could not do what was asked. Its text is one German sentence,
    returned to Claude as the tool result (marked as an error)."""


def utc_now() -> datetime:
    """Naive, as in the database."""
    return datetime.now(UTC).replace(tzinfo=None)


def storable(text: str) -> str:
    """The text without what Postgres and the API refuse: NUL, and halves of
    surrogate pairs (which become a question mark)."""
    return text.replace("\0", "").encode("utf-8", "replace").decode("utf-8")


def whole(write: Callable[..., Awaitable[None]]) -> Callable[..., Awaitable[None]]:
    """For what writes to the database: a stop that comes meanwhile is raised when it is
    through. Else the end of a turn could be lost, or nobody would know what is saved."""
    @wraps(write)
    async def to_its_end(*args, **kwargs) -> None:
        task, stop = asyncio.ensure_future(write(*args, **kwargs)), None
        while not task.done():
            try:
                await asyncio.wait([task])
            except asyncio.CancelledError as exc:
                stop = exc
        if stop is not None:
            raise stop from task.exception()
        task.result()  # raises what went wrong
    return to_its_end


@dataclass
class TurnBudget:
    """How many of the costly calls one answer has made so far."""

    searches: int = 0
    picnic_reads: int = 0
    selects: int = 0
    #: Completed deliveries fetched for the archive (HISTORY_FETCH_PER_TURN).
    history_fetches: int = 0

    def take(self, kind: Literal["search", "picnic", "select"]) -> None:
        """Count one call of this kind, or refuse it once the answer's limit is reached."""
        field, limit, label = {
            "search": ("searches", MAX_SEARCHES_PER_TURN, "Picnic-Suchen"),
            "picnic": ("picnic_reads", MAX_PICNIC_READS_PER_TURN, "Picnic-Abfragen"),
            "select": ("selects", MAX_SELECTS_PER_TURN, "SQL-Abfragen"),
        }[kind]
        used = getattr(self, field)
        if used >= limit:
            raise ToolError(f"Budget für {label} in dieser Antwort aufgebraucht.")
        setattr(self, field, used + 1)


@dataclass
class ToolContext:
    """Everything a tool may use during one model round of one answer."""

    db: AsyncSession
    thread_id: int
    turn_id: int
    tool_use_id: str
    #: None when Picnic is not set up.
    picnic: AssistantPicnic | None
    #: The read-only engine of the SQL tool (see query.get_readonly_engine).
    readonly: AsyncEngine
    #: Shared by all rounds of one answer.
    budget: TurnBudget
    #: Naive UTC.
    now: datetime
    #: Sends an event (type, data) to the pages following the answer.
    emit: Callable[[str, dict], None]
