"""The assistant's way to Picnic, and its four reading tools: the cart, the
orders, the archive of deliveries, the search.

A few hundred Picnic requests in a row got the household's account locked
once. So everything the assistant asks Picnic goes through AssistantPicnic,
which

- answers from its cache while that is fresh (CART_TTL_S, ORDERS_TTL_S,
  SEARCH_TTL_S); a completed delivery comes from the archive for good
  (picnic_archive),
- leaves Picnic alone for PICNIC_REST_S after a failed read (PicnicResting),
  unless Picnic only refused one delivery. Only the assistant rests, the
  groomer has its own rule,
- counts against the budget of the answer, and stops searching at
  MAX_OWN_SEARCHES_PER_WINDOW searches of its own or
  MAX_ALL_SEARCHES_PER_WINDOW by anyone inside the pacer's window,
- makes each request in a slot of the shared pacer (services.picnic.pacing).

It only reads; add_product is for the cart job (cart_fill), after a person tapped
the card.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterable, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from python_picnic_api2 import exceptions as library
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.picnic import PicnicDelivery, PicnicDeliveryLine
from app.services import plan_ops
from app.services.assistant.args import HistoryArgs, NoArgs, SearchArgs
from app.services.assistant.context import ToolContext, ToolError, TurnBudget
from app.services.assistant.limits import (
    CART_LOCK_WAIT_S,
    CART_TTL_S,
    HISTORY_FETCH_PER_TURN,
    MAX_ALL_SEARCHES_PER_WINDOW,
    MAX_OWN_SEARCHES_PER_WINDOW,
    ORDERS_TTL_S,
    PICNIC_DEAD_S,
    PICNIC_REST_S,
    PICNIC_TIMEOUT_S,
    SEARCH_TTL_S,
)
from app.services.assistant.picnic_archive import (
    DeliveryLine,
    add_to_catalog,
    archive_delivery,
    aware,
    delivery_id_of,
    delivery_lines,
    delivery_total_cents,
    is_completed,
    places_by_picnic_id,
    save,
)
from app.services.cart_claim import BEING_FILLED, CartBusy
from app.services.groomer.runner import picnic_client
from app.services.picnic.cart import _parse_cart_quantities, cart_from_raw, selected_slot_window
from app.services.picnic.catalog import search_products
from app.services.picnic.client import (
    PicnicAPIError,
    PicnicClientProtocol,
    PicnicNotConfigured,
    PicnicReauthRequired,
    is_about_the_product,
)
from app.services.picnic.import_flow import _parse_delivery_time
from app.services.picnic.orders import _is_pending, delivery_times
from app.services.picnic.pacing import PicnicPacer, pacer
from app.services.restock import _incoming, restock_lock

logger = logging.getLogger("assistant.picnic")

#: What Picnic gives as the price of a product it cannot deliver.
UNAVAILABLE_PRICE_CENTS = 99999

_BERLIN = ZoneInfo("Europe/Berlin")


def is_available(price_cents: int | None) -> bool:
    """Whether Picnic can deliver a product, going by its price; without a price it can."""
    return price_cents is None or price_cents < UNAVAILABLE_PRICE_CENTS


# --- Resting after a failure ---


class PicnicResting(Exception):
    """The assistant leaves Picnic alone for now, because a request failed a moment ago."""

    def __init__(self, seconds_left: float) -> None:
        super().__init__(f"resting for another {seconds_left:.0f} s")
        self.seconds_left = seconds_left


#: Until when (on _clock) the assistant asks Picnic nothing.
_rest_until = 0.0
_clock = time.monotonic


def rest() -> None:
    """Leave Picnic alone for PICNIC_REST_S from now."""
    global _rest_until
    _rest_until = _clock() + PICNIC_REST_S


def resting_for() -> float:
    """Seconds the rest still lasts; 0 when there is none."""
    return max(0.0, _rest_until - _clock())


def forget_rest() -> None:
    """End the rest: somebody has signed in again (and before every test)."""
    global _rest_until
    _rest_until = 0.0


def _refuse_while_resting() -> None:
    if (seconds := resting_for()) > 0:
        raise PicnicResting(seconds)


# --- Errors ---


def _minutes(seconds: float) -> int:
    return math.ceil(seconds / 60)


def picnic_error_text(exc: Exception) -> str:
    """One German sentence for whatever went wrong with Picnic."""
    if isinstance(exc, PicnicNotConfigured):
        return "Picnic ist im Add-on nicht eingerichtet."
    if isinstance(exc, PicnicReauthRequired):
        return "Picnic verlangt eine neue Anmeldung. Bitte auf der Picnic-Seite anmelden."
    if isinstance(exc, PicnicResting):
        return (f"Picnic macht gerade Pause (noch {_minutes(exc.seconds_left)} min), "
                "weil eben etwas schiefging.")
    if isinstance(exc, PicnicAPIError):
        return f"Picnic hat abgelehnt: {exc.message or exc.code}"
    if isinstance(exc, CartBusy):
        return str(exc)
    return "Picnic hat nicht geantwortet."


def is_picnic_error(exc: Exception) -> bool:
    """Whether Picnic or the way to it failed, and not the add-on's own code.
    OSError: no connection, or no answer in time."""
    return isinstance(exc, (
        PicnicNotConfigured, PicnicReauthRequired, PicnicResting, PicnicAPIError, CartBusy, OSError,
        library.PicnicAPIError, library.PicnicAuthError, library.PicnicParseError,
    ))


@contextmanager
def _as_tool_error() -> Iterator[None]:
    """Around calls of AssistantPicnic only: any other error is not Picnic's."""
    try:
        yield
    except ToolError:
        raise
    except Exception as exc:
        raise ToolError(picnic_error_text(exc)) from exc


def _require(raw: Any, keys: set[str], code: str) -> dict:
    """`raw`, if it is what was asked for. The library ignores the HTTP status, so
    a refusal without an error code would read as an empty cart or delivery."""
    if isinstance(raw, dict) and keys & raw.keys():
        return raw
    message = raw.get("message") if isinstance(raw, dict) else None
    raise PicnicAPIError(code, str(message or ""))


#: What says that Picnic does not have the one thing asked for …
_NOT_THERE = re.compile(
    r"not.?found|not.?available|no.?longer.?available|(?<!\d)404(?!\d)"
    r"|nicht.?(mehr.?)?(gefunden|verfügbar|vorhanden)",
    re.IGNORECASE,
)
#: … and what says, even then, that it is about the account, the pace or Picnic itself.
_BLOCK_CODE = re.compile(r"(?<!\d)(401|403|429|5\d\d)(?!\d)")
_BLOCK_WORDS = re.compile(r"auth|forbidden|blocked|too.?many|rate.?limit|throttl|service|server",
                          re.IGNORECASE)


def _not_set_up(exc: Exception) -> bool:
    return isinstance(exc, PicnicNotConfigured)


def _not_set_up_or_this_product(exc: Exception) -> bool:
    return _not_set_up(exc) or is_about_the_product(exc)


def _only_this_one(exc: Exception) -> bool:
    """Picnic does not have this delivery and would answer about another. An answer that
    does not say so may be anything, a 429 with an empty body too: it counts as an outage."""
    if not isinstance(exc, PicnicAPIError):
        return False
    said = f"{exc.code} {exc.message}"
    return bool(_NOT_THERE.search(said)) and not (
        _BLOCK_CODE.search(exc.code) or _BLOCK_WORDS.search(said)
    )


# --- The way to Picnic ---


class AssistantPicnic:
    """Everything the assistant may ask Picnic (see the top of this file).

    The reads raise PicnicResting, ToolError (a limit is reached) or what the
    client raised; picnic_error_text has the sentence. `budget` None is the
    cart job, which has no answer to count for. What they return is shared
    with later callers: read it, do not change it.
    """

    def __init__(self, client: PicnicClientProtocol, *, pacer: PicnicPacer = pacer,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._client, self._pacer, self._clock = client, pacer, clock
        #: When the cart last came from Picnic.
        self.cart_read_at: datetime | None = None
        #: (kind, which one) -> (until when on the clock, the answer).
        self._cache: dict[tuple[str, str], tuple[float, Any]] = {}
        #: Reads under way, by the same key; set when the read has ended.
        self._reading: dict[tuple[str, str], asyncio.Event] = {}
        #: Requests on their way and slots kept for them, held until they are done.
        self._tasks: set[asyncio.Task] = set()

    async def cart(self, budget: TurnBudget | None, *, fresh: bool = False) -> dict:
        """The raw cart; `fresh` asks Picnic in any case, and so does everybody
        after a change of the cart, whoever made it."""
        async def get_cart() -> dict:
            raw = _require(await self._client.get_cart(), {"items", "delivery_slots"}, "NO_CART")
            self.cart_read_at = datetime.now(UTC)
            return raw

        key = ("cart", str(plan_ops.cart_generation()))
        return await self._read(budget, key, CART_TTL_S, get_cart, fresh=fresh)

    async def cart_after_lost_answer(self) -> dict:
        """The raw cart, right after an addition whose answer was lost: nothing else
        says whether it arrived. So the rest which that began does not count here, and
        is over when Picnic answers. For the cart job only."""
        forget_rest()
        try:
            return await self.cart(None, fresh=True)
        except Exception:
            rest()  # also when Picnic was not even asked in time
            raise

    async def deliveries(self, budget: TurnBudget | None) -> list[dict]:
        """The overview of all deliveries: status and times, no lines."""
        return await self._read(budget, ("deliveries", ""), ORDERS_TTL_S,
                                lambda: self._client.get_deliveries())

    async def delivery(self, budget: TurnBudget | None, delivery_id: str) -> dict:
        """One delivery with its lines. That Picnic does not have just this one is no
        reason to rest."""
        async def get_delivery() -> dict:
            return _require(await self._client.get_delivery(delivery_id), {"orders"}, "NO_DELIVERY")

        return await self._read(budget, ("delivery", delivery_id), ORDERS_TTL_S, get_delivery,
                                no_rest_after=lambda exc: _not_set_up(exc) or _only_this_one(exc))

    async def search(self, budget: TurnBudget | None, query: str) -> list[dict]:
        """Raw search hits, as catalog.search_products reads them."""
        return await self._read(budget, ("search", query.casefold()), SEARCH_TTL_S,
                                lambda: self._client.search(query))

    async def quantities(self, budget: TurnBudget | None,
                         db: AsyncSession) -> tuple[dict[str, int], dict[str, int]]:
        """Packs in the cart and packs on their way home, by picnic_id. What is
        on its way is decided where the restock decides it (restock._incoming)."""
        cart = _parse_cart_quantities(await self.cart(budget))
        return cart, await _incoming(db, _DeliveriesAdapter(self, budget))

    def cached_orders(self) -> list[dict]:
        """The open deliveries as get_orders shows them, without `place` and
        `is_today`, as far as they are in the cache. Never asks Picnic."""
        orders = []
        for summary in self._kept(("deliveries", "")) or []:
            detail = self._kept(("delivery", delivery_id_of(summary) or ""))
            if _is_pending(summary) and detail is not None:
                orders.append(_open_order(summary, detail))
        return orders

    async def add_product(self, picnic_id: str, count: int, *, generation: int | None = None) -> None:
        """Put `count` more of a product into the cart. For the cart job only.

        Holds restock_lock until the request has ended, so the restock never
        tops up beside it, but not during the pause before. With nothing sent it
        raises CartBusy when the lock is not free in time, and
        plan_ops.CartChanged when the cart is no longer that of `generation`
        (plan_ops.cart_generation). A product Picnic refuses is no reason to
        rest. After a lost answer nobody knows whether the product is in the
        cart: see cart_after_lost_answer.
        """
        async def add() -> None:
            with plan_ops.changing_cart():
                await self._client.add_product(picnic_id, count)

        async with AsyncExitStack() as held:
            await self._slot_and_restock_lock(held)
            if generation is not None and generation != plan_ops.cart_generation():
                raise plan_ops.CartChanged
            await self._send(held, "assistant.cart_add", add,
                             no_rest_after=_not_set_up_or_this_product)

    async def _slot_and_restock_lock(self, held: AsyncExitStack) -> None:
        """Have `held` hold a slot and restock_lock.

        The slot comes first, unlike everywhere else: the pause before it would
        hold up the restock. But nobody waits for the lock in the slot, because
        whoever has it is waiting for one, for the next request of its round. When
        the lock is taken, the slot goes back until it is free.
        """
        try:
            async with asyncio.timeout(CART_LOCK_WAIT_S):
                while True:
                    _refuse_while_resting()
                    await held.enter_async_context(self._pacer.slot("assistant.cart_add"))
                    _refuse_while_resting()
                    if await _take_restock_lock():
                        held.callback(restock_lock.release)
                        return
                    await held.pop_all().aclose()
                    async with restock_lock:
                        pass
        except TimeoutError:
            _refuse_while_resting()  # then that is why nobody got a turn
            raise CartBusy(BEING_FILLED) from None

    def use(self, client: PicnicClientProtocol) -> None:
        """Go on with a new client: somebody has signed in again, so what the old
        one left behind (its answers, the rest after its failure) is over."""
        self._client = client
        self._cache = {}
        forget_rest()

    def forget_cart(self) -> None:
        """The cart has changed: neither the assistant nor the planner may reckon with
        what they read before."""
        plan_ops.forget_live_cart()

    def _kept(self, key: tuple[str, str]) -> Any | None:
        until, answer = self._cache.get(key, (0.0, None))
        return answer if self._clock() < until else None

    def _keep(self, key: tuple[str, str], ttl_s: float, answer: Any) -> None:
        now = self._clock()
        self._cache = {k: kept for k, kept in self._cache.items() if now < kept[0]}
        self._cache[key] = (now + ttl_s, answer)

    def _check_searches(self) -> None:
        """Refuse a search beyond the limits inside the pacer's window."""
        wait = self._pacer.search_free_in(MAX_OWN_SEARCHES_PER_WINDOW, caller_prefix="assistant")
        if wait > 0:
            raise ToolError(f"Suchbudget aufgebraucht; in {_minutes(wait)} min wieder.")
        wait = self._pacer.search_free_in(MAX_ALL_SEARCHES_PER_WINDOW)
        if wait > 0:
            raise ToolError(f"Picnic hatte gerade viele Suchen; in {_minutes(wait)} min wieder.")

    async def _read(self, budget: TurnBudget | None, key: tuple[str, str], ttl_s: float,
                    read: Callable[[], Awaitable[Any]], *, fresh: bool = False,
                    no_rest_after: Callable[[Exception], bool] = _not_set_up) -> Any:
        """The answer from the cache, or from Picnic: one request in its slot.

        The same read by two callers at once is one request: the second waits
        for the first and finds its answer in the cache.
        """
        caller = f"assistant.{key[0]}"
        async with AsyncExitStack() as held:
            async with _in_time():
                while True:
                    if not fresh and (kept := self._kept(key)) is not None:
                        return kept
                    _refuse_while_resting()
                    if (other := self._reading.get(key)) is None:
                        break
                    await other.wait()
                self._reading[key] = asyncio.Event()
                held.callback(lambda: self._reading.pop(key).set())
                if key[0] == "search":
                    self._check_searches()
                if budget is not None:
                    budget.take("search" if key[0] == "search" else "picnic")
                if key[0] == "search":
                    self._pacer.note_search(caller)  # before it goes out: a failed search counts too
                await held.enter_async_context(self._pacer.slot(caller))
                _refuse_while_resting()  # another request may have failed during the wait
            return await self._send(held, caller, read, keep=(key, ttl_s), no_rest_after=no_rest_after)

    async def _send(self, held: AsyncExitStack, caller: str, send: Callable[[], Awaitable[Any]], *,
                    no_rest_after: Callable[[Exception], bool],
                    keep: tuple[tuple[str, str], float] | None = None) -> Any:
        """Make the request, keep its answer, and rest after a failure.

        The client works in a thread and may be signing in again by itself, so
        a request that is out is never cut off. When nobody waits for it any
        more (the answer was stopped, or PICNIC_TIMEOUT_S are over), it goes on
        alone and takes `held` (its slot, and restock_lock for an addition)
        with it: nobody starts a request beside it, and the next one keeps its
        distance.
        """
        client = self._client

        async def request() -> Any:
            try:
                answer = await send()
            except Exception as exc:
                if no_rest_after(exc) or client is not self._client:  # or signed in again meanwhile
                    logger.info("%s failed: %r", caller, exc)
                else:
                    logger.warning("%s failed, the assistant leaves Picnic alone for %d s",
                                   caller, PICNIC_REST_S, exc_info=True)
                    rest()
                raise
            if keep is not None and client is self._client:
                self._keep(*keep, answer)
            return answer

        sent = self._start(request())
        try:
            async with asyncio.timeout(PICNIC_TIMEOUT_S):
                return await asyncio.shield(sent)
        except (asyncio.CancelledError, TimeoutError) as exc:
            if not sent.done():
                if isinstance(exc, TimeoutError) and client is self._client:
                    logger.warning("%s: no answer in %d s, the assistant leaves Picnic alone for %d s",
                                   caller, PICNIC_TIMEOUT_S, PICNIC_REST_S)
                    rest()
                self._start(self._give_back_after(held.pop_all(), sent, caller))
            raise

    async def _give_back_after(self, held: AsyncExitStack, sent: asyncio.Task, caller: str) -> None:
        async with held:
            await asyncio.wait([sent], timeout=PICNIC_DEAD_S)
            if not sent.done():
                logger.warning("%s: taken for dead, Picnic is free for others again", caller)

    def _start(self, work: Coroutine[Any, Any, Any]) -> asyncio.Task:
        """Run `work` as a task of its own. Its error is logged where it happens, so
        nobody has to be there to take it."""
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(lambda done: done.cancelled() or done.exception())
        return task


@asynccontextmanager
async def _in_time() -> AsyncIterator[None]:
    """Around the wait for a slot: it ends after PICNIC_TIMEOUT_S, because a request
    that gets no answer keeps its slot for longer."""
    try:
        async with asyncio.timeout(PICNIC_TIMEOUT_S):
            yield
    except TimeoutError:
        _refuse_while_resting()
        raise


async def _take_restock_lock() -> bool:
    """Take restock_lock if that needs no waiting."""
    try:
        async with asyncio.timeout(0):
            await restock_lock.acquire()
    except TimeoutError:
        return False
    return True


class _DeliveriesAdapter:
    """AssistantPicnic in the shape restock._incoming reads deliveries from."""

    def __init__(self, picnic: AssistantPicnic, budget: TurnBudget | None) -> None:
        self._picnic, self._budget = picnic, budget

    async def get_deliveries(self) -> list[dict]:
        return await self._picnic.deliveries(self._budget)

    async def get_delivery(self, delivery_id: str) -> dict:
        return await self._picnic.delivery(self._budget, delivery_id)


class _SearchAdapter:
    """AssistantPicnic in the shape catalog.search_products searches with."""

    def __init__(self, picnic: AssistantPicnic, budget: TurnBudget) -> None:
        self._picnic, self._budget = picnic, budget

    async def search(self, query: str) -> list[dict]:
        with _as_tool_error():
            return await self._picnic.search(self._budget, query)


_assistant_picnic: AssistantPicnic | None = None


def get_assistant_picnic() -> AssistantPicnic | None:
    """The assistant's Picnic (FastAPI dependency), None without an account in the
    add-on options. There is one, also for answers under way. The shared client is
    new only after a finished sign-in; then that one goes on with it."""
    global _assistant_picnic
    try:
        client = picnic_client()
    except PicnicNotConfigured:
        return None
    if _assistant_picnic is None:
        _assistant_picnic = AssistantPicnic(client)
    elif _assistant_picnic._client is not client:
        _assistant_picnic.use(client)
    return _assistant_picnic


# --- What the tools show ---


def _local(value: datetime | None) -> str | None:
    """Local time with its offset, to the minute: 2026-12-21T19:00+01:00."""
    return aware(value).astimezone(_BERLIN).isoformat(timespec="minutes") if value else None


def _starts_at(summary: dict) -> datetime | None:
    """Start of the booked window, else when the driver came."""
    start = delivery_times(summary, {})["slot_start"] or _parse_delivery_time(summary)
    return aware(start) if start else None


def _by_start(summary: dict) -> datetime:
    return _starts_at(summary) or datetime.min.replace(tzinfo=UTC)


def _item(line: Any) -> dict:
    """A line of the cart, an order or the archive, or a search hit, without its quantity.
    The price of something unavailable is no price, so it is left out."""
    available = is_available(line.price_cents)
    return {
        "picnic_id": line.picnic_id,
        "name": line.name,
        "unit_quantity": line.unit_quantity,
        "price_cents": line.price_cents if available else None,
        "available": available,
    }


def _order(summary: dict, times: dict[str, datetime | None], total_cents: int | None,
           lines: Iterable[DeliveryLine] | Iterable[PicnicDeliveryLine]) -> dict:
    items = [{**_item(line), "quantity": line.quantity} for line in lines]
    return {
        "delivery_id": delivery_id_of(summary),
        "status": summary.get("status"),
        **{name: _local(value) for name, value in times.items()},
        "total_items": sum(item["quantity"] for item in items),
        "total_price_cents": total_cents,
        "items": items,
    }


def _open_order(summary: dict, detail: dict) -> dict:
    lines = delivery_lines(detail)
    return _order(summary, delivery_times(summary, detail), delivery_total_cents(detail, lines), lines)


def _archived_order(summary: dict, kept: PicnicDelivery) -> dict:
    times = delivery_times(summary, {})
    times["delivered_at"] = times["delivered_at"] or kept.delivered_at
    return _order(summary, times, kept.total_price_cents, kept.lines)


async def _keep_completed(db: AsyncSession, summary: dict, detail: dict) -> dict:
    """The order of a completed delivery just read, archived for good.

    The overview can be ahead of the detail. One that does not say COMPLETED
    yet does for this answer, but is not archived. Committed right away: the
    next request may fail or the answer be stopped.
    """
    if not is_completed(detail):
        await save(db, lambda: add_to_catalog(db, delivery_lines(detail)))
        return _open_order(summary, detail)
    return _archived_order(summary, await save(db, lambda: archive_delivery(db, detail)))


# --- The tools ---


def _picnic(ctx: ToolContext) -> AssistantPicnic:
    if ctx.picnic is None:
        raise ToolError(picnic_error_text(PicnicNotConfigured()))
    return ctx.picnic


async def get_cart(ctx: ToolContext, args: NoArgs) -> dict:
    """Tool get_cart: {items, total_items, total_price_cents, slot_start, slot_end, fetched_at}.

    The total leaves out what is not available, and discounts Picnic gives at the end.
    """
    picnic = _picnic(ctx)
    with _as_tool_error():
        raw = await picnic.cart(ctx.budget)
    cart = cart_from_raw(raw)
    await save(ctx.db, lambda: add_to_catalog(ctx.db, cart.items, prices_are_current=True))
    start, end = selected_slot_window(raw) or (None, None)
    return {
        "items": [{**_item(item), "quantity": item.quantity} for item in cart.items],
        "total_items": cart.total_items,
        "total_price_cents": sum(
            item.total_price_cents for item in cart.items if is_available(item.price_cents)
        ),
        "slot_start": _local(datetime.fromisoformat(start)) if start else None,
        "slot_end": _local(datetime.fromisoformat(end)) if end else None,
        "fetched_at": _local(picnic.cart_read_at),
    }


async def get_orders(ctx: ToolContext, args: NoArgs) -> dict:
    """Tool get_orders: the open deliveries and those of today, soonest first."""
    picnic = _picnic(ctx)
    today = aware(ctx.now).astimezone(_BERLIN).date()
    with _as_tool_error():
        overview = await picnic.deliveries(ctx.budget)
    orders = []
    for summary in sorted(overview, key=_by_start):
        delivery_id, start = delivery_id_of(summary), _starts_at(summary)
        is_today = start is not None and start.astimezone(_BERLIN).date() == today
        if not delivery_id or not (_is_pending(summary) or is_completed(summary) and is_today):
            continue
        if is_completed(summary) and (kept := await ctx.db.get(PicnicDelivery, delivery_id)) is not None:
            order = _archived_order(summary, kept)
        else:
            with _as_tool_error():
                detail = await picnic.delivery(ctx.budget, delivery_id)
            if is_completed(summary):
                order = await _keep_completed(ctx.db, summary, detail)
            else:
                await save(ctx.db, lambda: add_to_catalog(ctx.db, delivery_lines(detail)))
                order = _open_order(summary, detail)
        orders.append({"is_today": is_today, **order})

    items = [item for order in orders for item in order["items"]]
    places = await places_by_picnic_id(ctx.db, (item["picnic_id"] for item in items))
    for item in items:
        item["place"] = places.get(item["picnic_id"])
    return {"orders": orders}


async def get_delivery_history(ctx: ToolContext, args: HistoryArgs) -> dict:
    """Tool get_delivery_history: the newest `count` completed deliveries, from the archive.

    Those missing there are fetched, at most HISTORY_FETCH_PER_TURN per answer.
    `note` names those that could not be read and says how many are left,
    `completed_total` how many completed deliveries Picnic lists in all. An
    error only when there is nothing to tell but failures.
    """
    picnic = _picnic(ctx)
    with _as_tool_error():
        overview = await picnic.deliveries(ctx.budget)
    completed = {delivery_id_of(s): s for s in sorted(overview, key=_by_start, reverse=True)
                 if is_completed(s) and delivery_id_of(s)}
    wanted = list(completed)[:args.count]
    rows = await ctx.db.scalars(select(PicnicDelivery).where(PicnicDelivery.delivery_id.in_(wanted)))
    orders = {kept.delivery_id: _archived_order(completed[kept.delivery_id], kept) for kept in rows}

    left = [delivery_id for delivery_id in wanted if delivery_id not in orders]  # newest first
    failures = []
    while left and ctx.budget.history_fetches < HISTORY_FETCH_PER_TURN:
        summary = completed[left[0]]
        ctx.budget.history_fetches += 1
        try:
            detail = await picnic.delivery(ctx.budget, left[0])
        except (ToolError, PicnicResting) as exc:  # not asked at all
            failures.append(str(exc) if isinstance(exc, ToolError) else picnic_error_text(exc))
            break
        except Exception as exc:
            failures.append(f"Lieferung {_named(summary)} nicht lesbar "
                            f"({picnic_error_text(exc).removesuffix('.')}).")
            del left[0]
            if not _only_this_one(exc):
                break
        else:
            orders[left.pop(0)] = await _keep_completed(ctx.db, summary, detail)
    if failures and not orders:
        raise ToolError(" ".join(failures))

    for order in orders.values():
        for item in order["items"]:
            del item["available"]  # it was then; whether it is now, only a search can say
    return {
        "deliveries": [orders[delivery_id] for delivery_id in wanted if delivery_id in orders],
        "completed_total": len(completed),
        "note": " ".join(failures + _left_over(len(left))),
    }


def _named(summary: dict) -> str:
    start = _starts_at(summary)
    return f"vom {start.astimezone(_BERLIN):%d.%m.%Y}" if start else str(delivery_id_of(summary))


def _left_over(count: int) -> list[str]:
    if not count:
        return []
    deliveries = "ältere Lieferung" if count == 1 else "ältere Lieferungen"
    when = f"in {_minutes(resting_for())} min " if resting_for() > 0 else ""
    return [f"Noch {count} {deliveries} nicht im Archiv; frag {when}noch einmal, um sie zu holen."]


async def search_picnic(ctx: ToolContext, args: SearchArgs) -> dict:
    """Tool search_picnic: {results: [picnic_id, name, unit_quantity, price_cents, available]}."""
    adapter = _SearchAdapter(_picnic(ctx), ctx.budget)
    hits = await save(
        ctx.db, lambda: search_products(ctx.db, adapter, args.query, limit=args.limit)
    )
    return {"results": [_item(hit) for hit in hits]}
