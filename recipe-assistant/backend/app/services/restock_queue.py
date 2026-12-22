"""Restock checks that nobody waits for.

What takes something out of the inventory, sets a rule or reads a backup in
commits and answers first, and notes the barcodes here. Once nothing has been
noted for RESTOCK_SETTLE_S, a background task checks the noted ones, so a row of
scans makes one Picnic round per product. It keeps out of the way of whoever
has the cart already: a fill, a checkout or a reconcile. Kept in memory: what a
restart or a failure loses, the next reconcile catches up on
(app.services.restock_schedule).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import async_session
from app.services import restock
from app.services.cart_claim import CartBusy, claim_cart
from app.services.picnic.client import (
    PicnicClientProtocol,
    PicnicNotConfigured,
    is_about_the_product,
)
from app.services.picnic.pacing import picnic_for

# Below the link's logger, so it shows in the add-on log as well.
log = logging.getLogger("ass3_link.restock")

RESTOCK_SETTLE_S = 5.0
#: After each product it was asked about: Picnic blocks accounts on bursts.
RESTOCK_PAUSE_S = 2.5
#: While somebody else has the cart, a top-up is tried again this often, ten
#: minutes altogether. The longest fill takes a few.
RESTOCK_BUSY_PAUSE_S = 10.0
RESTOCK_BUSY_TRIES = 60


class _NotNow(Exception):
    """No top-up is possible for now, whatever the product; str() is why."""


class RestockQueue:
    def __init__(
        self,
        *,
        session_factory: Callable[[], AsyncSession],
        picnic_factory: Callable[[], PicnicClientProtocol],
        refused: Callable[[], str | None] = lambda: None,
        after_adding: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """`refused` is asked before each Picnic round and says why there may be
        none; `after_adding` is awaited once the queue is empty, when the cart
        has got something. It must not raise."""
        self._sessions = session_factory
        self._picnic_factory = picnic_factory
        self._refused = refused
        self._after_adding = after_adding
        self._due: dict[str, None] = {}  # a set that keeps its order
        self._noted_at = 0.0
        self._asked_at = 0.0  # Picnic
        self._task: asyncio.Task[None] | None = None

    def note(self, barcode: str) -> None:
        """Have the rule of `barcode` checked soon. Call it after the commit:
        the check reads the stock afresh."""
        self._due[barcode] = None
        self._noted_at = time.monotonic()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._work(), name="restock_queue")

    async def idle(self) -> None:
        """Until nothing is due or under way any more."""
        while self._task is not None and not self._task.done():
            await asyncio.wait([self._task])

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _work(self) -> None:
        added = False
        # Nothing is awaited between the last look at _due and the end, so
        # whatever is noted later finds the task done and starts a new one.
        while self._due:
            await self._settled()
            for barcode in list(self._due):
                await asyncio.sleep(self._asked_at + RESTOCK_PAUSE_S - time.monotonic())
                self._due.pop(barcode, None)
                try:
                    added = await self._check(barcode) or added
                except _NotNow as why:
                    log.info("restock left to the next reconcile: %s", why, exc_info=why.__cause__)
                    self._due.clear()
                    break
                except Exception:
                    log.exception("restock check for %s failed", barcode)
            if added and not self._due:
                added = False
                if self._after_adding is not None:
                    await self._after_adding()

    async def _settled(self) -> None:
        while (rest := self._noted_at + RESTOCK_SETTLE_S - time.monotonic()) > 0:
            await asyncio.sleep(rest)

    async def _check(self, barcode: str) -> bool:
        """Top up the rule of `barcode` if its stock is short; whether the cart
        got something. Waits while somebody else has the cart."""
        for _ in range(RESTOCK_BUSY_TRIES):
            try:
                return await self._top_up(barcode)
            except CartBusy:
                await asyncio.sleep(RESTOCK_BUSY_PAUSE_S)
        raise _NotNow("busy: somebody else has had the cart all along")

    async def _top_up(self, barcode: str) -> bool:
        async with self._sessions() as db:
            if await restock.shortage(db, barcode) is None:
                return False
            # Nothing is awaited from here until add_missing has the lock. Waiting
            # for it would keep a checkout out for a whole reconcile, and buy what
            # is scanned in meanwhile as well.
            if restock.restock_lock.locked():
                raise CartBusy("a reconcile or an add is under way")
            # Claimed, not only asked: no fill and no checkout may start halfway through.
            with claim_cart("top_up"):
                if reason := self._refused():
                    raise _NotNow(reason)
                try:
                    picnic = self._picnic_factory()
                except Exception:
                    raise _NotNow("picnic_not_configured") from None
                try:
                    result = await restock.add_missing(db, barcode, picnic)
                except Exception as exc:
                    if is_about_the_product(exc):
                        raise
                    raise _NotNow(f"Picnic can't be asked just now ({exc})") from exc
                finally:
                    self._asked_at = time.monotonic()
            await db.commit()
        return result is not None


def configured_picnic() -> PicnicClientProtocol:
    """The Picnic client, or PicnicNotConfigured without credentials: the
    client itself would only say so when it is asked for something."""
    settings = get_settings()
    if not (settings.picnic_email and settings.picnic_password):
        raise PicnicNotConfigured("PICNIC_MAIL / PICNIC_PASSWORD not set")
    return picnic_for("restock")


#: The queue of the add-on's own API, which the page and the scanner use. The
#: ass3 link has one of its own: its Picnic requests are capped.
_api_queue = RestockQueue(session_factory=async_session, picnic_factory=configured_picnic)


def get_api_queue() -> RestockQueue:
    """FastAPI dependency. Tests override it, for their database."""
    return _api_queue
