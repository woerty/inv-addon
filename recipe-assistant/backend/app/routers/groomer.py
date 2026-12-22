"""The groomer: its state, "run now", and its log — read it, undo, accept or dismiss an entry.

The work happens in app.services.groomer (runner, acts); this module turns a
GroomConflict into a 409 the frontend shows as is.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.models.groom import GroomLog
from app.schemas.groomer import GroomerStatus, GroomLogOut, RunOut, RunStarted
from app.services.ai_json import get_ai_client, has_key
from app.services.groomer import acts, runner
from app.services.groomer.log import GroomConflict

router = APIRouter()


@router.get("/status", response_model=GroomerStatus)
async def status(db: AsyncSession = Depends(get_db), ai=Depends(get_ai_client)):
    last = runner.last_run()
    return GroomerStatus(
        enabled=get_settings().groomer_enabled,
        has_key=has_key(ai),
        running=runner.is_running(),
        last_run=RunOut.model_validate(last) if last is not None else None,
        backlog=await runner.backlog(db, runner.local_today()),
        open=await acts.open_count(db),
    )


@router.post("/run", response_model=RunStarted, response_model_exclude_none=True, status_code=202)
async def run_now(response: Response):
    """Start a run in the background; the page follows it through /status."""
    started, message = acts.run_now()
    if not started:
        response.status_code = 200
    return RunStarted(started=started, message=message)


@router.get("/log", response_model=list[GroomLogOut])
async def list_log(
    open_only: bool = Query(default=False, alias="open"),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    """Newest first; `open` keeps only what still waits for a person."""
    query = select(GroomLog).order_by(GroomLog.created_at.desc(), GroomLog.id.desc())
    if open_only:
        query = query.where(*acts.OPEN)
    return (await db.execute(query.limit(limit).offset(offset))).scalars().all()


async def _act(db: AsyncSession, entry_id: int, action: acts.Action) -> GroomLog:
    try:
        return await acts.act(db, entry_id, action)
    except LookupError:
        raise HTTPException(status_code=404, detail="Eintrag nicht gefunden") from None
    except GroomConflict as exc:
        raise HTTPException(status_code=409, detail={"error": exc.message}) from exc


@router.post("/log/{entry_id}/undo", response_model=GroomLogOut)
async def undo_entry(entry_id: int, db: AsyncSession = Depends(get_db)):
    return await _act(db, entry_id, "undo")


@router.post("/log/{entry_id}/accept", response_model=GroomLogOut)
async def accept_entry(entry_id: int, db: AsyncSession = Depends(get_db)):
    return await _act(db, entry_id, "accept")


@router.post("/log/{entry_id}/dismiss", response_model=GroomLogOut)
async def dismiss_entry(entry_id: int, db: AsyncSession = Depends(get_db)):
    return await _act(db, entry_id, "dismiss")
