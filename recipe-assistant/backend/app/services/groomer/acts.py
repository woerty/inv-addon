"""What a person does with the groomer: undo, accept or dismiss an entry of its log, and
"run now". For the page (app.routers.groomer) and the apps (app.services.ass3_pflege)."""

from __future__ import annotations

from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.groom import GroomLog
from app.services.groomer import entries, ingredients, log, runner
from app.services.groomer.log import GroomConflict

ALREADY_RUNNING = "Die Pflege läuft bereits."
SWITCHED_OFF = "Die Pflege ist in den Add-on-Optionen abgeschaltet."

#: An entry that still waits for a person.
OPEN = (GroomLog.unsure.is_(True), GroomLog.status.in_(("applied", "suggested")))

Action = Literal["accept", "dismiss", "undo"]


async def open_count(db: AsyncSession) -> int:
    return await db.scalar(select(func.count()).select_from(GroomLog).where(*OPEN)) or 0


async def act(db: AsyncSession, entry_id: int, action: Action) -> GroomLog:
    """Do it and commit. LookupError without the entry; GroomConflict when it can't be done,
    then nothing is changed."""
    # Locked until the commit: a double click must not apply twice (SQLite ignores it).
    # Before what the action locks, see ean_links.pair_ean.
    entry = await db.get(GroomLog, entry_id, with_for_update=True)
    if entry is None:
        raise LookupError(entry_id)
    try:
        await {"accept": log.accept, "dismiss": log.dismiss, "undo": log.undo}[action](db, entry)
    except GroomConflict:
        await db.rollback()  # whatever the handler changed before it gave up
        raise
    await db.commit()
    if action == "undo" and entry.kind == ingredients.KIND and entry.after.get("picnic_id") is None:
        runner.request_run("undo")  # "no product found" taken back: look again
    if action == "accept" and entry.kind == entries.KIND:
        runner.request_run("accept")  # a new dish's ingredients want products
    return entry


def run_now() -> tuple[bool, str | None]:
    """Start a run in the background: (started, why not)."""
    if not get_settings().groomer_enabled:
        return False, SWITCHED_OFF
    if not runner.start_run():
        return False, ALREADY_RUNNING
    return True, None
