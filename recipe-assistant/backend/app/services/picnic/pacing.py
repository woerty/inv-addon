"""One Picnic pacer for the whole process: the gap between Picnic requests, and
the one log of Picnic searches.

A few hundred Picnic requests in a row got the household's account locked
once. Many parts of the add-on talk to Picnic, and none may go around the
others:

- **The gap.** Every request runs inside `pacer.slot(caller)`. No two overlap,
  and a caller waits until GAP_S have passed since the end of the last request
  of any kind. The kind is the caller's text before the first dot
  ("groomer.search" -> "groomer"). A self-paced kind has a brake of its own: it
  is not spaced from itself, only from the others.
- **The order.** Slots are given in the order they were asked for, and whoever is
  next stays next while waiting out the gap. A series (the lookups of a
  reconcile, a page that asks five things) asks again for each request, and so
  goes behind whoever has asked meanwhile: nobody waits for the whole of it.
- **The searches.** Every Picnic search, by anyone, is noted here before it
  goes out (also one that then fails), with its time and caller. Notes older
  than SEARCH_WINDOW_S are dropped. The groomer's budget (groomer.limits)
  and the assistant's limits count from this one log.

The kinds:

- "assistant" makes its own slots (assistant.picnic_reads), spaced from
  everybody, itself included.
- "groomer" makes its own slots too (groomer.search), self-paced: it hands
  over the pause between the searches of a run, which is slept here.
- "page", "link" (the phone apps) and "restock" (its queue and the reconcile)
  use the shared client through PacedPicnic, which makes the slots. All are
  self-paced: a person waits for the page, ass3 waits 15 s for the link, and a
  top-up keeps the cart from everybody else; the lists they work through have
  pauses of their own.

In a slot belongs the one request and nothing else. The exceptions are an order, a
command of ass3 and a top-up of the restock, which looks once more in its slot
whether it is still wanted: PacedPicnic.one_slot (one_turn) keeps their requests
together. Never ask for a slot in a slot, and never wait in one for something that
somebody waiting for a slot may hold: restock_lock, or a database row.

Nothing here refuses or rests after errors; the callers decide that.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Any, TypeVar

from fastapi import Depends

from app.services.picnic.client import PicnicClientProtocol, get_picnic_client

C = TypeVar("C", bound=PicnicClientProtocol | None)

#: Seconds between the end of one Picnic request and the start of the next.
GAP_S = 2.5
#: Seconds a search note counts.
SEARCH_WINDOW_S = 1800


@dataclass(frozen=True)
class SearchNote:
    """One Picnic search: when (on the pacer's clock) and by whom ("assistant.search")."""

    at: float
    caller: str


class PicnicPacer:
    """The gap between Picnic requests, and the log of Picnic searches.

    `clock` only moves forward; `sleep` is asyncio.sleep when None, looked up
    at each call (tests patch it).
    """

    def __init__(self, gap_s: float = GAP_S, window_s: float = SEARCH_WINDOW_S, *,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] | None = None) -> None:
        self.gap_s, self.window_s = gap_s, window_s
        self._clock, self._sleep = clock, sleep
        #: The searches inside the window, oldest first. Never rebound, only emptied.
        self.searches: deque[SearchNote] = deque()
        #: Kind -> when (on the clock) its last paced request ended.
        self._ends: dict[str, float] = {}
        self._lock = asyncio.Lock()

    # --- The gap ---

    def slot(self, caller: str, *, self_paced: bool = False,
             pause_s: float | None = None) -> AbstractAsyncContextManager[None]:
        """Wait for the turn of `caller`, then hold it while the block makes its one request.

        Without `pause_s`: sleep only what is left of GAP_S since the last
        request (of another kind, if `self_paced`). With `pause_s` (self-paced
        callers only): sleep once, max(pause_s, what is left of the gap), also
        when that is 0. The end of the request is noted when the block is left,
        also by an exception, which goes on unchanged.
        """
        if pause_s is not None and not self_paced:
            raise ValueError("pause_s is only for a self-paced caller")
        return self._slot(caller.split(".", 1)[0], self_paced, pause_s)

    @asynccontextmanager
    async def _slot(self, kind: str, self_paced: bool, pause_s: float | None) -> AsyncIterator[None]:
        # The lock is the queue: it goes to who has waited longest, and is held
        # during the sleep, or somebody without a gap to wait for would go first.
        async with self._lock:
            last = max((end for other, end in self._ends.items()
                        if not (self_paced and other == kind)), default=None)
            wait = 0.0 if last is None else max(0.0, last + self.gap_s - self._clock())
            sleep = self._sleep or asyncio.sleep
            if pause_s is not None:
                await sleep(max(pause_s, wait))
            elif wait > 0:
                await sleep(wait)
            try:
                yield
            finally:
                self._ends[kind] = self._clock()

    # --- The searches ---

    def _drop_old(self, now: float | None) -> float:
        """Drop the notes that have left the window; `now` (the clock when None)."""
        if now is None:
            now = self._clock()
        while self.searches and now - self.searches[0].at >= self.window_s:
            self.searches.popleft()
        return now

    def _notes(self, caller_prefix: str | None) -> list[SearchNote]:
        return [note for note in self.searches
                if caller_prefix is None or note.caller.startswith(caller_prefix)]

    def note_search(self, caller: str, *, now: float | None = None) -> None:
        """One Picnic search by `caller` is being made. Call it before each, also one that fails."""
        now = self._drop_old(now)
        self.searches.append(SearchNote(now, caller))

    def search_count(self, *, caller_prefix: str | None = None, now: float | None = None) -> int:
        """Searches inside the window: all, or those whose caller starts with `caller_prefix`."""
        self._drop_old(now)
        return len(self._notes(caller_prefix))

    def search_free_in(self, budget: int, *, caller_prefix: str | None = None,
                       now: float | None = None) -> float:
        """Seconds until fewer than `budget` (at least 1) of those searches lie inside
        the window; 0 when that is so now."""
        now = self._drop_old(now)
        notes = self._notes(caller_prefix)
        if len(notes) < budget:
            return 0.0
        return notes[-budget].at + self.window_s - now

    def reset(self) -> None:
        """Forget everything, with a fresh lock (a lock must not outlive its event loop)."""
        self.searches.clear()
        self._ends.clear()
        self._lock = asyncio.Lock()


#: The pacer of the process.
pacer = PicnicPacer()


# --- The shared client in slots ---


class NoSlot(Exception):
    """There was no slot in time, or the request was no longer wanted once there was
    one. It was not sent."""


class SlotWait:
    """How long the requests of one errand wait for their slots, all together, for an
    errand that somebody else gives up on (see PacedPicnic.within)."""

    def __init__(self, seconds: float, *, still_wanted: Callable[[], bool] = lambda: True) -> None:
        """`still_wanted` is asked once there is a slot, right before the request."""
        self.left = seconds
        self.still_wanted = still_wanted

    @asynccontextmanager
    async def limited(self, slot: AbstractAsyncContextManager[None]) -> AsyncIterator[None]:
        """`slot`, or NoSlot."""
        clock = asyncio.get_running_loop().time
        async with AsyncExitStack() as held:
            asked = clock()
            try:
                async with asyncio.timeout(max(0.0, self.left)):
                    await held.enter_async_context(slot)
            except TimeoutError:
                raise NoSlot("no slot in time") from None
            finally:
                self.left -= clock() - asked
            if not self.still_wanted():
                raise NoSlot("no longer wanted")
            yield


class PacedPicnic:
    """The shared Picnic client as one self-paced kind of caller: each call runs
    in a slot of the pacer, and a search is noted. Everything else is the client's."""

    def __init__(self, client: PicnicClientProtocol, caller: str, wait: SlotWait | None = None) -> None:
        self._client, self._caller, self._wait = client, caller, wait

    def within(self, wait: SlotWait) -> PacedPicnic:
        """The same for one errand: its calls raise NoSlot when `wait` is over."""
        return PacedPicnic(self._client, self._caller, wait)

    @asynccontextmanager
    async def one_slot(self, name: str) -> AsyncIterator[PicnicClientProtocol]:
        """The client for requests that belong together, all in one slot. Everybody else
        waits until the end, so only where others in between would do harm: an order
        would stand between its start and the payment for long, ass3 would give up on
        a command between its change of the cart and the look at it, and the restock
        would buy for a cart that has changed since it read it."""
        async with self._slot(name):
            yield self._client

    def _slot(self, name: str) -> AbstractAsyncContextManager[None]:
        slot = pacer.slot(f"{self._caller}.{name}", self_paced=True)
        return slot if self._wait is None else self._wait.limited(slot)

    def __getattr__(self, name: str) -> Any:
        method = getattr(self._client, name)

        async def request(*args: Any, **kwargs: Any) -> Any:
            async with self._slot(name):
                if name == "search":
                    pacer.note_search(f"{self._caller}.search")
                return await method(*args, **kwargs)

        return request


@asynccontextmanager
async def one_turn(client: C, what: str) -> AsyncIterator[C | PicnicClientProtocol]:
    """`client` for requests that belong together, all in one slot. In it nothing may
    wait for a database row that somebody could have locked: plain reads only."""
    if isinstance(client, PacedPicnic):
        async with client.one_slot(what) as picnic:
            yield picnic
    else:  # of a test, or None
        yield client


class _WhileWanted:
    def __init__(self, client: PicnicClientProtocol, wait: SlotWait) -> None:
        self._client, self._wait = client, wait

    def __getattr__(self, name: str) -> Any:
        method = getattr(self._client, name)

        async def request(*args: Any, **kwargs: Any) -> Any:
            if not self._wait.still_wanted():
                raise NoSlot("no longer wanted")
            return await method(*args, **kwargs)

        return request


def while_wanted(client: PicnicClientProtocol, wait: SlotWait) -> PicnicClientProtocol:
    """`client` for a series of reads in one slot: when Picnic hangs and nobody waits for
    the series any more, NoSlot instead of its next request."""
    return _WhileWanted(client, wait)


def picnic_for(caller: str) -> PacedPicnic:
    """The shared client for `caller`; see the kinds at the top."""
    return PacedPicnic(get_picnic_client(), caller)


def page_picnic(client: PicnicClientProtocol = Depends(get_picnic_client)) -> PacedPicnic:
    """FastAPI dependency: the shared client for the page. Tests override get_picnic_client."""
    return PacedPicnic(client, "page")
