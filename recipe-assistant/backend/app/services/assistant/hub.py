"""The answers under way: their tasks, and their events for the pages that follow them.

In memory, for the one worker the app runs with. A page that comes back after the
phone was locked gets what it missed; what the hub has forgotten is in the database.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Coroutine
from dataclasses import dataclass, field
from typing import Any

from app.services.assistant.limits import HUB_KEEP_S

logger = logging.getLogger("assistant.hub")

#: The events that end a turn; nothing comes after them.
FINAL = ("done", "error")
#: For whatever nobody foresaw.
UNEXPECTED = "Unerwarteter Fehler; Einzelheiten stehen im Protokoll des Add-ons."


@dataclass
class _Turn:
    thread_id: int | None = None
    task: asyncio.Task | None = None
    stopping: bool = False
    #: (type, data); the id of an event is its place, counted from 1.
    events: list[tuple[str, dict]] = field(default_factory=list)
    over: bool = False
    #: Set and replaced with each event.
    news: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()


class TurnHub:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        """Forget everything (tests: turn ids start anew in each)."""
        self._turns: dict[int, _Turn] = {}
        #: Held by whoever looks at what is running and acts on it before that can
        #: change: asks a question, taps a card, deletes a thread, ends the turns nobody
        #: answers. Never for long: nothing is asked of Claude or Picnic meanwhile.
        self.deciding = asyncio.Lock()
        #: The add-on is being stopped, and the answers with it.
        self.closing = False

    # --- Events ---

    def emit(self, turn_id: int, type: str, data: dict) -> int:
        """Tell the pages; returns the id of the event. After `done` or `error` nobody
        listens any more, and what comes then is dropped."""
        turn = self._turns.setdefault(turn_id, _Turn())
        if turn.over:
            return len(turn.events)
        turn.events.append((type, data))
        if type in FINAL:
            turn.over = True
            asyncio.get_running_loop().call_later(HUB_KEEP_S, self._forget, turn_id, turn)
        turn.news.set()
        turn.news = asyncio.Event()
        return len(turn.events)

    async def subscribe(
        self, turn_id: int, after: int, *, idle_s: float | None = None
    ) -> AsyncIterator[tuple[int, str, dict] | None]:
        """The events (id, type, data) after the id `after`, those to come included, up to
        `done` or `error`; all of them after an id the turn has not come to. None each time
        nothing has happened for `idle_s`. Nothing for a turn the hub does not know (any more)."""
        turn = self._turns.get(turn_id)
        if turn is None:
            return
        seen = after if 0 <= after <= len(turn.events) else 0
        while True:
            news = turn.news  # before looking, so that nothing slips through in between
            while seen < len(turn.events):
                type, data = turn.events[seen]
                seen += 1
                yield seen, type, data
            if turn.over:
                return
            try:
                async with asyncio.timeout(idle_s):
                    await news.wait()
            except TimeoutError:
                yield None

    def knows(self, turn_id: int) -> bool:
        return turn_id in self._turns

    def _forget(self, turn_id: int, turn: _Turn) -> None:
        if self._turns.get(turn_id) is turn:
            del self._turns[turn_id]

    # --- Tasks ---

    def start(self, turn_id: int, thread_id: int, coro: Coroutine[Any, Any, None]) -> None:
        """Run the answer in the background."""
        turn = self._turns.get(turn_id)
        if turn is None or turn.over:  # SQLite gives the id of a deleted turn again
            turn = self._turns[turn_id] = _Turn()
        turn.thread_id = thread_id
        # Eager: a task cancelled before its first step would never get to its tidying up.
        turn.task = asyncio.Task(coro, loop=asyncio.get_running_loop(), eager_start=True,
                                 name=f"assistant turn {turn_id}")
        turn.task.add_done_callback(lambda task: self._ended(turn_id, turn, task))

    def _ended(self, turn_id: int, turn: _Turn, task: asyncio.Task) -> None:
        if not task.cancelled() and (exc := task.exception()) is not None:
            logger.error("assistant turn %d broke down", turn_id, exc_info=exc)
        if not turn.over:
            self.emit(turn_id, "error",
                      {"message": UNEXPECTED, "status": "failed", "cost_usd_micros": 0})

    def stop(self, turn_id: int) -> bool:
        """Cancel the answer; False when it is not running. It still tidies up (see wait),
        which a second call leaves alone."""
        turn = self._turns.get(turn_id)
        if turn is None or not turn.running:
            return False
        if not turn.stopping:
            turn.stopping = True
            turn.task.cancel()
        return True

    async def wait(self, turn_id: int) -> None:
        """Until the answer has ended and tidied up. Never raises what ended it."""
        turn = self._turns.get(turn_id)
        if turn is not None and turn.task is not None:
            await asyncio.wait([turn.task])

    def running_in_thread(self, thread_id: int) -> int | None:
        """The id of the turn that is running in this thread."""
        return next((turn_id for turn_id, turn in self._turns.items()
                     if turn.running and turn.thread_id == thread_id), None)

    def running_turns(self) -> list[int]:
        return [turn_id for turn_id, turn in self._turns.items() if turn.running]

    def running_count(self) -> int:
        return len(self.running_turns())

    async def close(self) -> None:
        """At the shutdown: end the answers under way, and wait until the database says so."""
        self.closing = True
        running = self.running_turns()
        for turn_id in running:
            self.stop(turn_id)
        for turn_id in running:
            await self.wait(turn_id)


hub = TurnHub()
