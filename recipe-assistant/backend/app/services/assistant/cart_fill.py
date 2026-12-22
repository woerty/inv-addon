"""Filling the Picnic cart after a tap on a cart card: a job in the background.

It puts the card's lines into the cart, one after the other, each in the shared
Picnic pace (AssistantPicnic.add_product). Ordering stays with the household,
in the Picnic app. What the job keeps to:

- **It has the cart to itself**: it holds the claim (services.cart_claim) from
  the first look to the last, so the page, the apps and the restock queue say
  that the cart is being filled. When somebody else has it, the card goes back
  to `pending`, with the sentence in result["summary"], and nothing was added.
- **Nothing is added twice.** It adds what is still missing from the card, counted
  afresh when somebody else has changed the cart meanwhile (a reconcile and the
  page's single products need no claim). It never repeats an addition: when
  Picnic's answer is lost, a look into the cart says what came of it, and without
  that look the job ends there.
- **The household is not overruled.** What somebody has taken out of the cart
  since the proposal or during the job is not put back. The look at the end only
  reports.
- **A restart ends it.** The card becomes `partial` or `failed`, at the shutdown
  (stop_fills) or at the next start (end_interrupted_fills), and is never resumed.
  So does one whose job could not write its end, when somebody looks at it
  (end_orphaned_fills): no card stays `running` without a job.

The page asks for the card every two seconds, so what is done so far is written
to it after each line: {"progress": {"done", "total"}, "lines": [...]}. In the
end it is {"lines", "summary"} as on every card; a line is {key, ok, message}
with the picnic_id as its key. `reported_at` stays NULL until the next question
in the thread has told Claude.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import Update, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.assistant import AssistantProposal
from app.services import plan_ops
from app.services.assistant.picnic_reads import (
    AssistantPicnic,
    PicnicResting,
    is_available,
    is_picnic_error,
    picnic_error_text,
)
from app.services.cart_claim import CartBusy, claim_cart
from app.services.picnic.cart import _parse_cart_quantities, cart_from_raw
from app.services.picnic.client import PicnicNotConfigured, is_about_the_product, surely_refused

logger = logging.getLogger("assistant.cart_fill")

# On the card, hence German.
ALREADY_THERE = "schon im Korb"
NOT_TRIED = "nicht mehr versucht"
NOT_THERE = "nicht im Korb"
NOT_DELIVERABLE = "nicht lieferbar"
UNCLEAR = "unklar, ob es im Korb ist"
INTERRUPTED = "Unterbrochen — schau in den Korb"
CRASHED = "Unerwarteter Fehler; Einzelheiten stehen im Protokoll des Add-ons."

#: The jobs under way, by proposal id.
running_fills: dict[int, asyncio.Task[None]] = {}
#: Their threads, as soon as each job has read its card.
_threads: dict[int, int] = {}
#: The cards whose job is about to start (being_started).
_starting: set[int] = set()

#: Pauses between two tries to write the end of a card, two minutes in all.
WRITE_PAUSES_S = (1, 2, 4, 8, 15, 30, 60)
_sleep = asyncio.sleep


def start_fill(
    proposal_id: int, *, session_factory: async_sessionmaker, picnic: AssistantPicnic | None
) -> asyncio.Task[None]:
    """Fill the cart from a card that is `running`, in the background."""
    task = asyncio.create_task(
        fill_cart(proposal_id, session_factory=session_factory, picnic=picnic),
        name=f"cart_fill_{proposal_id}",
    )
    running_fills[proposal_id] = task

    def ended(_: asyncio.Task[None]) -> None:
        # A card that went back to `pending` may have been tapped again already.
        if running_fills.get(proposal_id) is task:
            del running_fills[proposal_id]
            _threads.pop(proposal_id, None)

    task.add_done_callback(ended)
    return task


def is_filling(thread_id: int) -> bool:
    """Whether a cart card of this thread is being carried out. A job that has not
    read its card yet may be of any thread."""
    return any(_threads.get(proposal_id, thread_id) == thread_id for proposal_id in running_fills)


async def stop_fills() -> None:
    """At the shutdown: cut the jobs off, and wait until their cards say so."""
    tasks = list(running_fills.values())
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@contextmanager
def being_started(proposal_id: int) -> Iterator[None]:
    """Around the commit that makes a card `running` and the start of its job: whoever
    reads the card in between does not take it for one without a job."""
    _starting.add(proposal_id)
    try:
        yield
    finally:
        _starting.discard(proposal_id)


async def end_orphaned_fills(db: AsyncSession) -> None:
    """End the cart cards that are `running` without a job: the last run of the add-on
    did not finish it, or it could not write its end. Whoever reads a conversation or
    carries out a card calls this first, with nothing pending in `db`: it commits.

    They are not resumed: the household may have ordered since.
    """
    cards = (await db.execute(
        select(AssistantProposal.id, AssistantProposal.decided_at, AssistantProposal.payload,
               AssistantProposal.result)
        .where(AssistantProposal.kind == "cart", AssistantProposal.status == "running")
    )).all()
    ended = False
    for card in cards:
        if card.id in running_fills or card.id in _starting:
            continue
        status, result = _interrupted(card.payload["lines"], card.result)
        await db.execute(_running(card.id).where(
            AssistantProposal.decided_at == card.decided_at,  # not tapped again since
        ).values(status=status, result=result))
        ended = True
    if ended:
        await db.commit()


async def end_interrupted_fills(session_factory: async_sessionmaker) -> None:
    """The same at the start of the add-on. Never raises."""
    async def end() -> None:
        async with session_factory() as db:
            await end_orphaned_fills(db)

    await written("cart cards left over from the last run could not be ended", end)


async def written(problem: str, write: Callable[[], Awaitable[None]]) -> None:
    """Do `write` until it works; after WRITE_PAUSES_S give up and log `problem`.
    Whoever reads the conversation makes up for it (end_orphaned_fills, and
    loop.recover_interrupted_turns)."""
    for pause in (*WRITE_PAUSES_S, None):
        try:
            return await write()
        except Exception:
            if pause is None:
                logger.exception(problem)
                return
            logger.warning("%s, next try in %d s", problem, pause, exc_info=True)
        await _sleep(pause)


def _running(proposal_id: int) -> Update:
    """An UPDATE of the card, if it still is `running`: one that somebody else has
    ended meanwhile stays as it is."""
    return (
        update(AssistantProposal)
        .where(AssistantProposal.id == proposal_id, AssistantProposal.status == "running")
        .execution_options(synchronize_session=False)
    )


def _interrupted(lines: list[dict], result: dict[str, Any] | None) -> tuple[str, dict[str, Any]]:
    """Status and result of a card whose job was cut off when its result was `result`.

    The line after the last one in it may just have been on its way to Picnic. No
    result at all: the job had not come to its first line."""
    known = result["lines"] if result else []
    ended = list(known)
    for line in lines[len(known):]:
        on_its_way = result is not None and len(ended) == len(known)
        ended.append(_line(line["picnic_id"], False, UNCLEAR if on_its_way else NOT_TRIED))
    status = "partial" if any(line["ok"] for line in ended) else "failed"
    return status, {"lines": ended, "summary": INTERRUPTED}


async def fill_cart(
    proposal_id: int, *, session_factory: async_sessionmaker, picnic: AssistantPicnic | None
) -> None:
    """The job of one card. Raises nothing but its own cancellation."""
    try:
        async with session_factory() as db:
            card = (await db.execute(
                select(AssistantProposal.thread_id, AssistantProposal.payload).where(
                    AssistantProposal.id == proposal_id,
                    AssistantProposal.kind == "cart",
                    AssistantProposal.status == "running",
                )
            )).one_or_none()
    except Exception:
        logger.exception("cart job of proposal %d: the card could not be read", proposal_id)
        return
    if card is None:
        logger.warning("proposal %d is no cart card that is being carried out", proposal_id)
        return
    if proposal_id in running_fills:
        _threads[proposal_id] = card.thread_id
    fill = _Fill(proposal_id, card.payload["lines"], session_factory, picnic)
    try:
        with claim_cart("fill"):
            status, result = await fill.run()
    except CartBusy as busy:
        sentence = str(busy)

        async def write() -> None:
            await _put_back(session_factory, proposal_id, card.thread_id, sentence)
    else:
        async def write() -> None:
            await fill.save(result, status=status)
    # After the claim: this may take a while when the database is away.
    await written(f"cart job of proposal {proposal_id}: its end could not be written", write)


async def _put_back(session_factory: async_sessionmaker, proposal_id: int, thread_id: int, why: str) -> None:
    """Have the card wait again, and say why; unless Claude has made a newer one for this
    thread, which would have replaced it, had it been waiting."""
    async with session_factory() as db:
        newer = await db.scalar(select(AssistantProposal.id).where(
            AssistantProposal.thread_id == thread_id, AssistantProposal.kind == "cart",
            AssistantProposal.status == "pending", AssistantProposal.id > proposal_id,
        ).limit(1))
        await db.execute(_running(proposal_id).values(
            status="pending" if newer is None else "superseded",
            result={"lines": [], "summary": why} if newer is None else None,
            decided_at=None,
        ))
        await db.commit()


def _line(key: str, ok: bool, message: str) -> dict[str, Any]:
    return {"key": key, "ok": ok, "message": message}


def _added(packs: int) -> str:
    return f"{packs} dazugelegt"


def _now_there(packs: int) -> str:
    """Not how many are missing: whoever has taken some out misses none."""
    return f"jetzt {packs} im Korb"


def _euros(cents: int) -> str:
    return f"{cents // 100},{cents % 100:02d} €"


class _Stop(Exception):
    """Picnic is to be asked nothing more; str() is why, for the card."""


class _Fill:
    def __init__(self, proposal_id: int, lines: list[dict], session_factory: async_sessionmaker,
                 picnic: AssistantPicnic | None) -> None:
        self.proposal_id, self.lines = proposal_id, lines
        self.sessions, self.picnic = session_factory, picnic
        #: Packs in the cart at the job's first look, by picnic_id.
        self.at_first: dict[str, int] = {}
        #: What came of the lines so far, in their order.
        self.results: list[dict[str, Any]] = []
        #: Packs in the cart, by picnic_id: as last read, plus what was added since.
        self.in_cart: dict[str, int] = {}
        #: The plan_ops.cart_generation() that `in_cart` belongs to.
        self.generation = 0
        #: Packs that the card wants in the cart in the end, for the lines so far.
        self.wanted: dict[str, int] = {}
        #: Lines whose addition got no answer, and how many of the last ones in a row.
        self.unanswered: set[str] = set()
        self.unanswered_in_a_row = 0
        #: Whether the lines have begun, and whether Picnic was sent an addition.
        self.begun = self.sent = False

    async def run(self) -> tuple[str, dict[str, Any]]:
        """Work through the lines; status and result for the end of the card. Raises
        CartBusy when somebody else fills the cart and nothing has been sent, else only
        its cancellation, which it writes to the card itself."""
        try:
            return self._end(await self._work())
        except asyncio.CancelledError:
            status, result = _interrupted(self.lines, self._progress() if self.begun else None)
            try:
                await self.save(result, status=status)
            except Exception:  # the next start of the add-on does it
                logger.warning("cart job of proposal %d: cut off, and the card does not say so",
                               self.proposal_id, exc_info=True)
            raise
        except CartBusy:
            raise
        except Exception:
            logger.exception("cart job of proposal %d crashed", self.proposal_id)
            return self._end(CRASHED, status="failed")
        finally:
            if self.picnic is not None:
                self.picnic.forget_cart()

    async def _work(self) -> str:
        """Fill the cart; the card's summary."""
        if self.picnic is None:
            return picnic_error_text(PicnicNotConfigured())
        try:
            await self._look()
        except _Stop as why:
            return str(why)
        self.at_first = dict(self.in_cart)
        self.begun = True
        await self._save_progress()
        try:
            for line in self.lines:
                await self._add(line)
                await self._save_progress()
        except _Stop as why:
            return f"{self._count()}. {why}"
        try:
            raw = await self.picnic.cart(None, fresh=True)
        except Exception:
            logger.warning("cart job of proposal %d: no look at the cart in the end",
                           self.proposal_id, exc_info=True)
            return f"{self._count()}. Am Ende ließ sich der Korb nicht mehr lesen."
        return self._compare(raw)

    async def _look(self, *, after_lost_answer: bool = False) -> None:
        """Read what is in the cart now; _Stop when Picnic does not say."""
        self.generation = plan_ops.cart_generation()
        try:
            raw = await (self.picnic.cart_after_lost_answer() if after_lost_answer
                         else self.picnic.cart(None, fresh=True))
        except Exception as exc:
            logger.warning("cart job of proposal %d: the cart is unreadable", self.proposal_id,
                           exc_info=True)
            raise _Stop(picnic_error_text(exc)) from exc
        self.in_cart = _parse_cart_quantities(raw)

    def _missing(self, line: dict[str, Any]) -> int:
        """How many packs of a line are still to be added."""
        picnic_id, before = line["picnic_id"], line["in_cart_before"]
        now = self.in_cart.get(picnic_id, 0)
        if before is None:  # nobody could tell; not `now`, others may have added since
            before = self.at_first.get(picnic_id, 0)
        # Fewer than before: somebody has taken some out, or ordered them.
        self.wanted[picnic_id] = min(before, now) + line["count"]
        return max(0, self.wanted[picnic_id] - now)

    async def _add(self, line: dict[str, Any]) -> None:
        """Put into the cart what is missing of one line, and note what came of it."""
        picnic_id = line["picnic_id"]
        while (missing := self._missing(line)) > 0:
            try:
                await self.picnic.add_product(picnic_id, missing, generation=self.generation)
            except plan_ops.CartChanged:
                await self._look()  # a reconcile, or somebody at the page: reckon again
                continue
            except CartBusy as busy:
                if not self.sent:
                    raise
                self._note(picnic_id, False, str(busy))
                raise _Stop(busy) from busy
            except Exception as exc:
                self.sent = True
                await self._add_failed(picnic_id, missing, exc)
            else:
                self.sent = True
                self.unanswered_in_a_row = 0
                self.generation += 1  # its own change
                self.in_cart[picnic_id] = self.wanted[picnic_id]
                self._note(picnic_id, True, _added(missing))
            return
        self._note(picnic_id, True, ALREADY_THERE)

    async def _add_failed(self, picnic_id: str, missing: int, exc: Exception) -> None:
        """Note what came of an addition that raised; _Stop when it was more than
        Picnic refusing this product."""
        if is_about_the_product(exc):
            self.unanswered_in_a_row = 0
            self.generation += 1
            self._note(picnic_id, False, picnic_error_text(exc))
            return
        why = picnic_error_text(exc) if is_picnic_error(exc) else CRASHED
        logger.warning("cart job of proposal %d: adding %s failed", self.proposal_id, picnic_id,
                       exc_info=exc)
        if isinstance(exc, PicnicResting) or surely_refused(exc):
            self._note(picnic_id, False, why)
            raise _Stop(why) from exc

        # It may be in the cart all the same. Only a look says so, never a second try.
        self.unanswered.add(picnic_id)
        self.unanswered_in_a_row += 1
        before = self.in_cart.get(picnic_id, 0)
        try:
            await self._look(after_lost_answer=True)
        except _Stop:
            self._note(picnic_id, False, UNCLEAR)
            raise _Stop(f"{why} Schau in den Korb.") from exc
        there = self.in_cart.get(picnic_id, 0)
        # Not only when all are there: somebody may have taken one out since.
        if there >= self.wanted[picnic_id] or there > before:
            self._note(picnic_id, True, _added(missing))
        else:
            self._note(picnic_id, False, f"keine Antwort von Picnic, {_now_there(there)}")
        if self.unanswered_in_a_row > 1 or not is_picnic_error(exc):
            raise _Stop(why) from exc

    def _compare(self, raw: dict) -> str:
        """Let the cart have the last word on the lines; the summary. It is only
        reported: whoever has taken something out again meant it."""
        there = _parse_cart_quantities(raw)
        items = cart_from_raw(raw).items
        undeliverable = {item.picnic_id for item in items if not is_available(item.price_cents)}
        for result in self.results:
            picnic_id = result["key"]
            count, wanted = there.get(picnic_id, 0), self.wanted[picnic_id]
            if not result["ok"]:
                if picnic_id in self.unanswered and count >= wanted:
                    result.update(ok=True, message="dazugelegt")  # later than the look after it
            elif count == 0:
                result.update(ok=False, message=NOT_THERE)
            elif picnic_id in undeliverable:
                result.update(ok=False, message=NOT_DELIVERABLE)
            elif count < wanted:
                result["message"] = _now_there(count)
        total = sum(item.total_price_cents for item in items if item.picnic_id not in undeliverable)
        return f"{self._count()} · Korb jetzt {_euros(total)}"

    def _count(self) -> str:
        return f"{sum(result['ok'] for result in self.results)} von {len(self.lines)} im Warenkorb"

    # --- The card ---

    def _note(self, picnic_id: str, ok: bool, message: str) -> None:
        self.results.append(_line(picnic_id, ok, message))

    def _progress(self) -> dict[str, Any]:
        return {
            "progress": {"done": len(self.results), "total": len(self.lines)},
            "lines": self.results,
        }

    async def _save_progress(self) -> None:
        await self.save(self._progress())

    def _end(self, summary: str, *, status: str | None = None) -> tuple[str, dict[str, Any]]:
        """Status and result of the card, with the lines nobody came to."""
        for line in self.lines[len(self.results):]:
            self._note(line["picnic_id"], False, NOT_TRIED)
        done = sum(result["ok"] for result in self.results)
        if status is None:
            status = "done" if done == len(self.results) else "partial" if done else "failed"
        logger.info("cart job of proposal %d: %s, %d of %d lines in the cart", self.proposal_id,
                    status, done, len(self.lines))
        return status, {"lines": self.results, "summary": summary}

    async def save(self, result: dict[str, Any], **values: Any) -> None:
        """Write to the card, in a transaction of its own: none is open while Picnic is asked."""
        async with self.sessions() as db:
            await db.execute(_running(self.proposal_id).values(result=result, **values))
            await db.commit()
