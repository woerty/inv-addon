"""The groomer's runner: the five tasks in order, in the background and on request.

A run goes through the tasks in one session:

1. inventory.name_unknown — "Unbekanntes Produkt" rows get a name (no Claude)
2. entries.run            — typed plan entries get a dish
3. ingredients.run        — ingredients get a Picnic product, the new dishes' included
4. equivalents.run        — stock from other shops counts as a Picnic product
5. inventory.tidy         — categories and names

Each task commits as it goes; the runner commits after each as a net. A run
never takes the add-on down: a task that fails is rolled back and noted in
its result, and the next one runs. One run at a time (groom_lock), and none
while a restock reconcile talks to Picnic.

Nothing is spent for nothing (the numbers and the bookkeeping are in
groomer.limits). When Claude is away — the key or the account refused, or
Claude overloaded or unreachable — the run's Claude tasks end (their Picnic
searches would serve answers nobody can get), and later runs skip them without
asking until the retry time is up. A request Claude refuses for itself holds
back only its task; a second 400 in the same run, from another task, counts as
Claude being away, because an account whose own spend limit is reached answers
everything that way. A failed Picnic search ends Picnic for the run. And a run
that starts by itself leaves the two Picnic tasks out while the Picnic search
budget of the last half hour is used up. A run by hand (the button) tries
Claude and Picnic at once, up to the ceiling no run searches beyond; what that
leaves over, the loop takes on.

groom_forever runs shortly after startup, then every INTERVAL_S, or
DEBOUNCE_S after request_run() (something changed): several changes in a row
make one run. When work beyond a task's limit waits and nothing went wrong,
the next run comes sooner (_next_pause). A run that settles nothing never
reports `more`, so this cannot turn into a loop.

request_run is called by routers and services; this module imports no router.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import async_session
from app.services.ai_json import AIError, get_ai_client
from app.services.groomer import entries, equivalents, ingredients, inventory, limits
from app.services.groomer.base import TaskResult
from app.services.picnic.client import (
    PicnicClientProtocol,
    PicnicNotConfigured,
    PicnicReauthRequired,
    get_picnic_client,
)
from app.services.restock import reconcile_lock

logger = logging.getLogger("groomer.runner")

STARTUP_DELAY_S = 120
DEBOUNCE_S = 30

#: A task stopped on an error nobody expected; the traceback is in the log.
CRASHED = "Unerwarteter Fehler; Einzelheiten stehen im Protokoll des Add-ons."
#: What the two Picnic tasks report (instead of raising) when a search failed.
_PICNIC_FAILED = {"ingredients": ingredients.PICNIC_FAILED, "equivalents": equivalents.PICNIC_FAILED}
_PICNIC_TASKS = tuple(_PICNIC_FAILED)

_BERLIN = ZoneInfo("Europe/Berlin")

groom_lock = asyncio.Lock()


@dataclass
class RunSummary:
    run_id: str
    started_at: datetime                  # naive UTC, like the database
    finished_at: datetime | None = None   # None while the run goes on
    #: keys: unknown, entries, ingredients, equivalents, inventory; a task
    #: that did not run (yet) is missing
    tasks: dict[str, TaskResult] = field(default_factory=dict)
    #: first reason a task stopped early; the error that ended the Claude tasks wins.
    #: A task left out because Claude refused it earlier only says so in its result.
    error: str | None = None
    #: Picnic work waits: the search budget held the tasks back, or they reached the ceiling
    picnic_waiting: bool = False


@dataclass
class _Context:
    """What the tasks of one run get; picnic goes after a failed search."""

    db: AsyncSession
    picnic: PicnicClientProtocol | None
    ai: Any
    run_id: str
    today: date


#: The tasks of a run, in order: (name, asks Claude, call). Entries come before
#: ingredients, so a dish the groomer makes gets its products in the same run.
_TASKS: tuple[tuple[str, bool, Callable[[_Context], Awaitable[TaskResult]]], ...] = (
    ("unknown", False, lambda c: inventory.name_unknown(c.db, run_id=c.run_id)),
    ("entries", True, lambda c: entries.run(c.db, c.ai, run_id=c.run_id, today=c.today)),
    ("ingredients", True, lambda c: ingredients.run(c.db, c.picnic, c.ai, run_id=c.run_id)),
    ("equivalents", True, lambda c: equivalents.run(c.db, c.picnic, c.ai, run_id=c.run_id)),
    ("inventory", True, lambda c: inventory.tidy(c.db, c.ai, run_id=c.run_id)),
)

_wake = asyncio.Event()
_last: RunSummary | None = None
#: Runs started by start_run, held until they are done.
_background: set[asyncio.Task] = set()


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def local_today() -> date:
    """The household's day (the container runs in UTC)."""
    return datetime.now(_BERLIN).date()


def picnic_client() -> PicnicClientProtocol:
    """The Picnic client, for requests in a slot of the pacer; PicnicNotConfigured
    when the add-on options name no account.

    get_picnic_client itself never refuses, so without this check a run would
    only find out with its first search, and report a failed search each time.
    """
    settings = get_settings()
    if not (settings.picnic_email and settings.picnic_password):
        raise PicnicNotConfigured("PICNIC_MAIL / PICNIC_PASSWORD not set")
    return get_picnic_client()


def _picnic_failed(name: str, result: TaskResult) -> bool:
    """A Picnic task returned with its "search failed" error: no more Picnic this run.

    A task that raised has crashed, which says nothing about Picnic; the other
    tasks never talk to Picnic.
    """
    return name in _PICNIC_FAILED and result.error == _PICNIC_FAILED[name]


async def _rollback(db: AsyncSession) -> None:
    try:
        await db.rollback()
    except Exception:
        logger.exception("groomer: rollback failed")


def _picnic(picnic_factory: Callable[[], PicnicClientProtocol]) -> PicnicClientProtocol | None:
    try:
        return picnic_factory()
    except (PicnicNotConfigured, PicnicReauthRequired) as exc:
        logger.info("groomer runs without Picnic: %s", type(exc).__name__)
    except Exception:
        logger.exception("groomer runs without Picnic: no client")
    return None


async def _picnic_work_waits(db: AsyncSession) -> bool:
    try:
        return await ingredients.pending_count(db) + await equivalents.pending_count(db) > 0
    except Exception:
        logger.exception("groomer: counting the Picnic work failed")
        await _rollback(db)
        return False


async def _run_tasks(
    summary: RunSummary,
    session_factory: Callable[[], AsyncSession],
    picnic_factory: Callable[[], PicnicClientProtocol],
    ai_factory: Callable[[], Any],
    today: date,
    by_hand: bool,
) -> None:
    picnic = _picnic(picnic_factory)
    # Without Picnic the two tasks run as they always did; a run by hand never waits.
    hold_picnic = picnic is not None and not by_hand and limits.picnic_free_in() > 0
    away = limits.claude_away()
    if away is not None:
        summary.error = away  # Claude was away a moment ago: not asked again yet
    async with session_factory() as db:
        context = _Context(db, picnic, ai_factory(), summary.run_id, today)
        without_claude = away is not None
        got_400 = False
        held = False
        for name, asks_claude, call in _TASKS:
            if asks_claude and without_claude:
                continue
            if asks_claude and (refused := limits.task_refused(name)) is not None:
                summary.tasks[name] = TaskResult(error=refused)
                continue
            if hold_picnic and name in _PICNIC_TASKS:
                held = True
                continue
            ends_claude = False
            try:
                result = await call(context)
                await db.commit()
            except AIError as exc:
                logger.warning("groomer task %s stopped: %s", name, exc.message)
                await _rollback(db)
                result = TaskResult(error=exc.message)
                is_400 = exc.kind == "bad_request"
                ends_claude = limits.says_claude_away(exc) or (is_400 and got_400)
                got_400 = got_400 or is_400
                if ends_claude:
                    without_claude = True
                    limits.remember_claude_away(exc)
                elif limits.refused_one_request(exc):
                    limits.remember_refused(name, exc)
            except Exception:
                logger.exception("groomer task %s crashed", name)
                await _rollback(db)
                result = TaskResult(error=CRASHED)
            else:
                if _picnic_failed(name, result):
                    context.picnic = None
                if result.waiting:
                    summary.picnic_waiting = True
            summary.tasks[name] = result
            if result.error is not None and (summary.error is None or ends_claude):
                summary.error = result.error
        if held:
            summary.picnic_waiting = await _picnic_work_waits(db)
    if by_hand and summary.picnic_waiting:
        request_run("rest of a run by hand")  # the loop comes back when its budget lets it


async def run_once(
    session_factory: Callable[[], AsyncSession] = async_session,
    picnic_factory: Callable[[], PicnicClientProtocol] = picnic_client,
    ai_factory: Callable[[], Any] = get_ai_client,
    *,
    today: date | None = None,
    by_hand: bool = False,
) -> RunSummary:
    """One run of the five tasks, in a fresh session. Never raises: what goes
    wrong ends up in the summary and in the log.

    `by_hand`: a person asked for it, so Claude is asked even if it was away or
    refused a task a moment ago, and Picnic is searched even when the search
    budget is used up (never beyond the ceiling).
    """
    global _last
    async with groom_lock:
        # A running reconcile talks to Picnic: let it finish, without holding it up after.
        async with reconcile_lock:
            pass
        _wake.clear()  # what was asked for until now, this run covers: its tasks read after this
        if by_hand:
            limits.forget_claude_away()
        summary = RunSummary(run_id=secrets.token_hex(4), started_at=_now())
        _last = summary
        try:
            await _run_tasks(summary, session_factory, picnic_factory, ai_factory,
                             today or local_today(), by_hand)
        except Exception:
            logger.exception("groomer run %s crashed", summary.run_id)
            summary.error = summary.error or CRASHED
        finally:
            summary.finished_at = _now()
    logger.info(
        "groomer run %s: %s, error: %s", summary.run_id,
        {name: (r.done, r.changed, r.suggested, r.more) for name, r in summary.tasks.items()},
        summary.error,
    )
    return summary


def last_run() -> RunSummary | None:
    """The run going on, or else the last one since the add-on started."""
    return _last


def is_running() -> bool:
    """A run is going on, or one was just started and waits for its turn."""
    return groom_lock.locked() or bool(_background)


def start_run() -> bool:
    """Start a run in the background now; False when one is going on already."""
    if is_running():
        return False
    task = asyncio.create_task(run_once(by_hand=True))
    _background.add(task)
    task.add_done_callback(_background.discard)
    return True


async def cancel_runs() -> None:
    """Cancel the runs started by hand (at shutdown, next to the loop)."""
    tasks = list(_background)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def backlog(db: AsyncSession, today: date) -> dict[str, int]:
    """What each task would look at now, under the keys of RunSummary.tasks.

    Above 0 while no task reports `more` is normal: cases a task leaves open
    on purpose (Picnic away, nothing to choose from) count too.
    """
    return {
        "unknown": await inventory.unknown_count(db),
        "entries": await entries.pending_count(db, today),
        "ingredients": await ingredients.pending_count(db),
        "equivalents": await equivalents.pending_count(db),
        "inventory": await inventory.pending_count(db),
    }


# --- In the background ---


def request_run(reason: str = "") -> None:
    """Ask for a run soon: something the groomer works on has changed.

    Only sets a signal, so it is harmless when no loop runs (groomer off, tests).
    """
    logger.debug("groomer run requested: %s", reason)
    _wake.set()


async def _pause(seconds: float) -> None:
    await asyncio.sleep(seconds)


async def _woken_within(seconds: float) -> bool:
    """Wait for request_run() or until `seconds` are up; True when woken."""
    if _wake.is_set():
        return True  # with a timeout of 0, wait_for would not even look
    try:
        await asyncio.wait_for(_wake.wait(), seconds)
    except TimeoutError:
        return False
    return True


def _next_pause(summary: RunSummary) -> float:
    """How long the loop waits after `summary`'s run, unless something changes
    (limits.pause_after: sooner when work waits, Picnic work not before the
    search budget lets a run search again, nothing sooner after an error)."""
    more = {name for name, result in summary.tasks.items() if result.more}
    return limits.pause_after(
        failed=summary.error is not None,
        more=bool(more - set(_PICNIC_TASKS)),
        more_picnic=summary.picnic_waiting or bool(more & set(_PICNIC_TASKS)),
    )


async def groom_forever() -> None:
    """Started from the app lifespan when the groomer is switched on."""
    await _pause(STARTUP_DELAY_S)
    while True:
        pause = limits.INTERVAL_S
        try:
            pause = _next_pause(await run_once())
        except Exception:  # run_once never raises; never let the loop die anyway
            logger.exception("groomer run crashed")
        if await _woken_within(pause):
            await _pause(DEBOUNCE_S)  # several changes in a row make one run
