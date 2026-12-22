"""The assistant's conversations: ask, follow the answer, tap its cards.

A question is answered in the background (services.assistant.loop). The page follows
the answer as an event stream, and can leave and come back; what is kept of it is in the
conversation. Nothing Claude proposes happens before somebody taps the card.

Errors come as {"detail": {"error": "<sentence for the page>"}}; a card that cannot be
carried out comes along as `card`, as it is now.
"""

from __future__ import annotations

import json
import unicodedata
from collections.abc import AsyncIterator, Awaitable
from contextlib import suppress

import anthropic
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.database import get_db, get_session_factory
from app.models.assistant import AssistantProposal, AssistantThread, AssistantTurn
from app.schemas.assistant import (
    AskIn,
    ProposalOut,
    StatusOut,
    ThreadCreated,
    ThreadOut,
    ThreadSummaryOut,
    TurnStarted,
    TurnStopped,
)
from app.services.ai_json import AIError, get_ai_client, has_key, require_key
from app.services.assistant.cart_fill import end_orphaned_fills, is_filling, start_fill
from app.services.assistant.context import utc_now
from app.services.assistant.hub import FINAL, hub
from app.services.assistant.limits import (
    MAX_AUTHOR_CHARS,
    MAX_QUESTION_CHARS,
    MAX_RUNNING_TURNS,
    PING_S,
    THREAD_MAX_TOKENS,
    THREAD_WARN_TOKENS,
)
from app.services.assistant.loop import add_question, recover_interrupted_turns, run_turn
from app.services.assistant.picnic_reads import AssistantPicnic, get_assistant_picnic
from app.services.assistant.proposals import (
    ProposalConflict,
    ProposalGone,
    apply_proposal,
    card,
    dismiss_proposal,
    expire_proposals,
)
from app.services.assistant.query import get_readonly_engine
from app.services.assistant.transcript import display_items

router = APIRouter()

NEEDS_KEY = "Der Assistent braucht einen Anthropic-API-Schlüssel. Bitte in den Add-on-Optionen eintragen."
BLANK = "Bitte eine Frage eingeben."
TOO_LONG = f"Die Frage ist zu lang (höchstens {MAX_QUESTION_CHARS} Zeichen)."
NO_THREAD = "Dieses Gespräch gibt es nicht mehr."
NO_TURN = "Diese Antwort gibt es nicht mehr."
ANSWERING = "Hier wird gerade noch geantwortet."
BUSY = "Der Assistent beantwortet gerade schon zwei Fragen. Bitte kurz warten."
CLOSED = "Dieses Gespräch ist lang. Bitte ein neues beginnen."
WORKING = "Hier läuft gerade noch etwas."


def _error(status: int, sentence: str, **more: object) -> HTTPException:
    return HTTPException(status_code=status, detail={"error": sentence, **more})


@router.get("/status", response_model=StatusOut)
async def status(
    client: anthropic.AsyncAnthropic = Depends(get_ai_client),
    picnic: AssistantPicnic | None = Depends(get_assistant_picnic),
):
    available = has_key(client)
    return StatusOut(available=available, reason=None if available else NEEDS_KEY,
                     picnic=picnic is not None)


# --- Conversations ---


@router.get("/threads", response_model=list[ThreadSummaryOut])
async def list_threads(db: AsyncSession = Depends(get_db)):
    waiting = and_(
        AssistantProposal.thread_id == AssistantThread.id,
        AssistantProposal.status == "pending", AssistantProposal.expires_at > utc_now(),
    )
    threads = await db.execute(
        select(AssistantThread, func.count(AssistantProposal.id))
        .outerjoin(AssistantProposal, waiting)
        .group_by(AssistantThread.id)
        .order_by(AssistantThread.updated_at.desc(), AssistantThread.id.desc())
    )
    return [
        ThreadSummaryOut(
            id=thread.id, title=thread.title, updated_at=thread.updated_at,
            running=hub.running_in_thread(thread.id) is not None, pending_proposals=pending,
        )
        for thread, pending in threads
    ]


@router.post("/threads", response_model=ThreadCreated, status_code=201)
async def create_thread(db: AsyncSession = Depends(get_db)):
    thread = AssistantThread()
    db.add(thread)
    await db.commit()
    return ThreadCreated(id=thread.id)


@router.get("/threads/{thread_id}", response_model=ThreadOut)
async def get_thread(thread_id: int, db: AsyncSession = Depends(get_db)):
    await end_orphaned_fills(db)
    await recover_interrupted_turns(db)
    await expire_proposals(db, thread_id)
    thread = await _thread(db, thread_id)
    # An answer that ends while its items are read is still named: the page follows it,
    # hears that it is over, and reads again.
    running = hub.running_in_thread(thread_id)
    items = await display_items(db, thread_id)
    return ThreadOut(
        id=thread.id, title=thread.title, items=items,
        running_turn_id=running or hub.running_in_thread(thread_id),
        long=thread.last_input_tokens >= THREAD_WARN_TOKENS,
        closed=thread.last_input_tokens >= THREAD_MAX_TOKENS,
    )


@router.delete("/threads/{thread_id}", status_code=204)
async def delete_thread(thread_id: int, db: AsyncSession = Depends(get_db)):
    async with hub.deciding:
        thread = await _thread(db, thread_id)
        if hub.running_in_thread(thread_id) is not None or is_filling(thread_id):
            raise _error(409, WORKING)
        await db.delete(thread)
        await db.commit()


async def _thread(db: AsyncSession, thread_id: int) -> AssistantThread:
    thread = await db.get(AssistantThread, thread_id)
    if thread is None:
        raise _error(404, NO_THREAD)
    return thread


# --- Questions and answers ---


@router.post("/threads/{thread_id}/messages", response_model=TurnStarted, status_code=202)
async def ask(
    thread_id: int,
    question: AskIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    client: anthropic.AsyncAnthropic = Depends(get_ai_client),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
    picnic: AssistantPicnic | None = Depends(get_assistant_picnic),
    readonly: AsyncEngine = Depends(get_readonly_engine),
):
    """Start the answer; the page follows it at /turns/{turn_id}/events."""
    if len(question.text) > MAX_QUESTION_CHARS:
        raise _error(422, TOO_LONG)
    async with hub.deciding:  # of several questions at once, each sees the one before running
        thread = await _thread(db, thread_id)
        try:
            require_key(client)
        except AIError as exc:
            raise _error(exc.status_code, exc.message) from exc
        if hub.running_in_thread(thread_id) is not None:
            raise _error(409, ANSWERING)
        if thread.last_input_tokens >= THREAD_MAX_TOKENS:
            raise _error(409, CLOSED)
        if hub.running_count() >= MAX_RUNNING_TURNS:
            raise _error(429, BUSY)
        try:
            turn = await add_question(db, thread_id=thread_id, text=question.text,
                                      author=_author(request), now=utc_now())
        except ValueError as exc:
            raise _error(422, BLANK) from exc
        await db.commit()
        hub.start(turn.id, thread_id, run_turn(
            turn.id, client=client, session_factory=session_factory, picnic=picnic,
            readonly=readonly,
        ))
    return TurnStarted(turn_id=turn.id)


def _author(request: Request) -> str:
    """Who is typing, as Home Assistant says. Only a name to show: anybody who reaches
    the add-on past Home Assistant can send any."""
    name = request.headers.get("X-Remote-User-Display-Name", "")
    with suppress(UnicodeError):  # sent as UTF-8, and read as latin-1 as HTTP has it
        name = name.encode("latin-1").decode("utf-8")
    visible = "".join(each for each in name if not unicodedata.category(each).startswith("C"))
    return " ".join(visible.split())[:MAX_AUTHOR_CHARS].rstrip()


@router.get("/turns/{turn_id}/events", response_class=StreamingResponse)
async def turn_events(
    turn_id: int,
    request: Request,
    after: str = "",
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
):
    """The events of an answer (see services.assistant.loop) from the beginning, or after
    the one a page has seen last, up to its end.

    An answer that ended long ago, or before the add-on was started again, ends at once with
    a `done` that has the turn's status, whatever that is; the conversation says the rest.
    """
    # A browser that connects again sends the header, with the `after` of the first time.
    seen = _event_id(request.headers.get("Last-Event-ID") or after)
    if not hub.knows(turn_id) and await _how_it_ended(session_factory, turn_id) is None:
        raise _error(404, NO_TURN)
    return StreamingResponse(
        _stream(turn_id, seen, session_factory), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _event_id(given: str) -> int:
    return int(given) if given.isdecimal() and len(given) < 10 else 0


async def _stream(
    turn_id: int, seen: int, session_factory: async_sessionmaker[AsyncSession]
) -> AsyncIterator[str]:
    async for event in hub.subscribe(turn_id, seen, idle_s=PING_S):
        if event is None:
            yield ": ping\n\n"
            continue
        seen, type, data = event
        yield _sse(seen, type, data)
        if type in FINAL:
            return
    ended = await _how_it_ended(session_factory, turn_id)
    yield _sse(seen + 1, "done", ended or {"status": "failed", "cost_usd_micros": 0})


def _sse(id: int, type: str, data: dict) -> str:
    return f"id: {id}\nevent: {type}\ndata: {json.dumps(data)}\n\n"  # JSON has no line breaks


async def _how_it_ended(
    session_factory: async_sessionmaker[AsyncSession], turn_id: int
) -> dict | None:
    """What `done` says of a turn, from the database; None when it was deleted. In a
    session of its own: a stream must not hold a connection for minutes."""
    async with session_factory() as db:
        await recover_interrupted_turns(db)
        turn = await db.get(AssistantTurn, turn_id)
    return turn and {"status": turn.status, "cost_usd_micros": turn.cost_usd_micros}


@router.post("/turns/{turn_id}/stop", response_model=TurnStopped)
async def stop_turn(turn_id: int):
    """Answers when it is over, so that the next question can be asked."""
    stopped = hub.stop(turn_id)
    if stopped:
        await hub.wait(turn_id)
    return TurnStopped(stopped=stopped)


# --- Cards ---


@router.post("/proposals/{proposal_id}/apply", response_model=ProposalOut)
async def apply(
    proposal_id: int,
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
    picnic: AssistantPicnic | None = Depends(get_assistant_picnic),
):
    """Carry the card out as it is stored. A cart card comes back `running`, and the
    page asks for the conversation until it is through."""
    async with hub.deciding:  # so that its thread is not deleted before the job is there
        return await _decided(db, proposal_id, apply_proposal(
            db, proposal_id,
            start_cart_fill=lambda id: start_fill(id, session_factory=session_factory, picnic=picnic),
        ))


@router.post("/proposals/{proposal_id}/dismiss", response_model=ProposalOut)
async def dismiss(proposal_id: int, db: AsyncSession = Depends(get_db)):
    return await _decided(db, proposal_id, dismiss_proposal(db, proposal_id))


async def _decided(db: AsyncSession, proposal_id: int, decision: Awaitable[AssistantProposal]) -> dict:
    try:
        return card(await decision)
    except (ProposalConflict, ProposalGone) as exc:
        now = await db.get(AssistantProposal, proposal_id)  # rolled back, so read again
        raise _error(409 if isinstance(exc, ProposalConflict) else 410, str(exc),
                     card=None if now is None else card(now)) from exc
