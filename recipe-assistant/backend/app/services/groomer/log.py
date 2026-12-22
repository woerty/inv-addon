"""The groomer's log: record each change, and let a person undo, accept or dismiss it.

Only the task that wrote an entry knows how to put its change back or into
place, so each task registers Handlers for its kind. These functions check
the entry's status, call the handler, set the new status and flush; the
caller commits, or rolls back on GroomConflict.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.groom import GroomLog

ALREADY_DONE = "Das ist schon erledigt."


class GroomConflict(Exception):
    """The entry cannot be undone/accepted/dismissed; `message` is shown to the household."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class Handlers:
    undo: Callable[[AsyncSession, GroomLog], Awaitable[None]]            # raise GroomConflict
    accept: Callable[[AsyncSession, GroomLog], Awaitable[None]] | None   # apply a suggestion / confirm an unsure one


_handlers: dict[str, Handlers] = {}


def register(kind: str, handlers: Handlers) -> None:
    _handlers[kind] = handlers


def _handlers_for(entry: GroomLog) -> Handlers:
    handlers = _handlers.get(entry.kind)
    if handlers is None:
        raise GroomConflict("Diese Art Eintrag kennt der Pfleger nicht.")
    return handlers


async def record(
    db: AsyncSession,
    *,
    kind: str,
    target: str,
    summary: str,
    reason: str = "",
    before: dict,
    after: dict,
    status: str = "applied",
    unsure: bool = False,
    run_id: str = "",
) -> GroomLog:
    """Add one log row and flush, so its id and created_at can be read."""
    if status not in ("applied", "suggested"):
        raise ValueError(f"a new log entry is applied or suggested, not {status!r}")
    entry = GroomLog(kind=kind, target=target, summary=summary, reason=reason, before=before,
                     after=after, status=status, unsure=unsure, run_id=run_id)
    db.add(entry)
    await db.flush()
    return entry


async def undo(db: AsyncSession, entry: GroomLog) -> GroomLog:
    """applied -> undone, after the handler has put the change back."""
    if entry.status != "applied":
        raise GroomConflict(ALREADY_DONE)
    await _handlers_for(entry).undo(db, entry)
    entry.status = "undone"
    await db.flush()
    return entry


async def accept(db: AsyncSession, entry: GroomLog) -> GroomLog:
    """suggested -> applied, after the handler has applied it; applied and unsure -> sure."""
    if entry.status == "suggested":
        apply = _handlers_for(entry).accept
        if apply is None:
            raise GroomConflict("Das kann der Pfleger nicht übernehmen.")
        await apply(db, entry)
        entry.status = "applied"
    elif entry.status == "applied" and entry.unsure:
        confirm = _handlers_for(entry).accept
        if confirm is not None:
            await confirm(db, entry)
    else:
        raise GroomConflict(ALREADY_DONE)
    entry.unsure = False
    await db.flush()
    return entry


async def dismiss(db: AsyncSession, entry: GroomLog) -> GroomLog:
    """suggested -> dismissed; nothing was applied, so no handler is needed."""
    if entry.status != "suggested":
        raise GroomConflict(ALREADY_DONE)
    entry.status = "dismissed"
    await db.flush()
    return entry
