"""What every assistant tool gets: the turn's context, its budget, and ToolError."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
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
