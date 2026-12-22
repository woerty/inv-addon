"""Link to ass3, a personal agent server: the add-on calls out, never in.

Long-polls ass3 for commands, runs only the whitelist below and posts each
result; pushes its state (inventory and places, restock rules, Picnic cart and
open orders, cat feedings, the next days' meals) as a snapshot. Nothing in the
add-on listens for ass3.

What a compromised ass3 can change is what the whitelist changes: it can
change the inventory, its places, the restock rules and the week plan as it
likes, fill and empty the Picnic cart, and add and delete lines of the cats'
feeding log. A rule fills the cart as well, up to its target (99 at most over
the link). No command edits a saved dish or its Picnic products, but the plan
commands reach them: an accepted proposal makes its draft a saved dish, a draft
goes with its last entry, a new title takes back the dish the groomer gave the
old one, and for a title without a dish the groomer makes and links one, within
its own limits. It can choose a delivery window, but no command orders or signs in
to Picnic: what is in the cart, the household sees before it orders.

Spec: ass3 repo, docs/superpowers/specs/2026-10-05-inventory-link-design.md.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from functools import partial
from typing import Annotated, Any, Literal, Self, TypeVar

import httpx
from pydantic import Field, StringConstraints, ValidationError, model_validator
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.database import async_session, is_deadlock
from app.models.cat import CatFeeding, CatFood
from app.models.inventory import InventoryItem, StorageLocation
from app.models.meal_plan import Dish, MealPlanEntry
from app.models.picnic import PicnicProduct
from app.models.tracked_product import TrackedProduct
from app.schemas.picnic import PicnicSearchResult, RecentOrdersResponse
from app.schemas.planner import EntryIn, EntryUpdate, NeedsResponse
from app.services import ass3_essen, ass3_pflege, ass3_picnic, ass3_vorrat, meal_plan, plan_ops, restock
from app.services.ass3_essen import berlin_today
from app.services.ass3_pflege import CatFoodDeleteArgs, CatFoodPutArgs, GroomActionArgs, GroomLogArgs
from app.services.ass3_picnic import (
    CartClearArgs,
    CartRead,
    CartSetArgs,
    ImportCommitArgs,
    ImportGetArgs,
    SlotSetArgs,
    SlotsRead,
    cart_payload,  # noqa: F401 - the tests take it from here
)
from app.services.ass3_vorrat import (
    ItemArgs,
    ItemCreateArgs,
    ItemDeleteArgs,
    ItemUpdateArgs,
    LocationDeleteArgs,
    LocationPutArgs,
    Lookup,
    RuleDeleteArgs,
    RulePutArgs,
    ScanInArgs,
    ScanOutArgs,
)
from app.services.barcode import lookup_barcode
from app.services.cart_claim import CartBusy, CartClaim, claim_cart, is_filled_or_ordered
from app.services.cat_log import FeedingInFuture, record_feeding
from app.services.groomer import runner
from app.services.groomer.acts import open_count
from app.services.link_base import Args, CommandError, Count, Day, EmptyArgs, IdArgs, Ident, RowId
from app.services.link_snapshot import (
    build_history,  # noqa: F401 - the tests take it from here
    build_snapshot,
    cat_feed_since,
    feeding_row,
    orders_payload,
)
from app.services.meal_plan import PlanError, UnknownPerson
from app.services.picnic import searches
from app.services.picnic.client import (
    PicnicAPIError,
    PicnicClientProtocol,
    PicnicNotConfigured,
    PicnicReauthRequired,
    is_block,
    surely_refused,
)
from app.services.picnic.ean_links import has_gtin, rule_for_barcode
from app.services.picnic.import_flow import already_imported
from app.services.picnic.orders import parse_recent_orders
from app.services.picnic.pacing import (
    NoSlot,
    PacedPicnic,
    SlotWait,
    one_turn,
    picnic_for,
    while_wanted,
)
from app.services.restock_queue import RestockQueue
from app.services.tracked_products import resolve_known, resolve_picnic

log = logging.getLogger("ass3_link")

PREFIX = "/api/inventory-link"
POLL_WAIT_S = 50
POLL_TIMEOUT_S = 65
# An empty poll that came back this fast means ass3 didn't hold it open;
# don't spin.
MIN_EMPTY_POLL_S = 2
REQUEST_TIMEOUT_S = 15
FINGERPRINT_EVERY_S = 15
INVENTORY_PUSH_MAX_AGE_S = 5 * 60
PICNIC_PUSH_EVERY_S = 30 * 60
# Picnic blocks accounts on bursts. Live cart/order fetches for a snapshot
# are at least this far apart, whatever asks for them (refresh, cart
# commands), and Picnic commands are capped per window, so a looping or
# compromised ass3 can't make the add-on hammer Picnic. Reading the need has a
# cap of its own: the apps do it right before a cart job, which may take all
# of the commands' window.
PICNIC_FETCH_MIN_GAP_S = 60
PICNIC_COMMANDS_PER_WINDOW = 40
NEED_READS_PER_WINDOW = 10
PICNIC_COMMAND_WINDOW_S = 10 * 60
# How long the commands of one poll wait for their turn at Picnic, all together
# (picnic.pacing). ass3 gives up after 15 s, and the ones behind may need no Picnic.
SLOT_WAIT_S = 8
# A command that asks Picnic is answered after this long at the latest, all its waiting
# included (Deadline). ass3 waits 20 s for these.
PICNIC_LIMIT_S = 16.0
# Shown in the apps, hence German.
NEEDS_RATE_LIMITED = "Gerade zu viele Picnic-Abfragen — Korb und Bestellungen sind nicht abgezogen."
NEEDS_NO_TURN = "Picnic ist gerade beschäftigt — Korb und Bestellungen sind nicht abgezogen."
SEARCH_LIMIT = 8

T = TypeVar("T")


def is_enabled(settings: Settings) -> bool:
    return bool(settings.ass3_url.strip() and settings.ass3_token.strip())


def backoff_delay(failures: int) -> float:
    """Wait after the n-th failure in a row: 5 s, doubling, at most 60 s."""
    return float(min(5 * 2 ** min(max(failures - 1, 0), 4), 60))


# ── Commands ──────────────────────────────────────────────────────────────

Slot = Literal["frueh", "mittag", "abend"]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)]
Servings = Annotated[int, Field(ge=1, le=50)]
PersonIds = Annotated[list[RowId], Field(max_length=10)]


class CartArgs(Args):
    """Of the apps from before cart_set: so many more or less, whatever is in there."""

    picnic_id: Ident
    count: Count


class SearchArgs(Args):
    q: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class RefreshArgs(Args):
    pass


class CatFeedArgs(Args):
    food_id: RowId
    amount: Annotated[float, Field(gt=0, le=100000)]
    # With offset; omitted = now.
    fed_at: Annotated[str, StringConstraints(max_length=40)] | None = None


class CatUnfeedArgs(Args):
    id: RowId


class PlanWeekArgs(Args):
    start: Day
    days: Annotated[int, Field(ge=1, le=ass3_essen.MAX_DAYS)]


class EntryAddArgs(Args):
    day: Day
    slot: Slot
    dish_id: RowId | None = None
    # Required without a dish; with one it defaults to the dish's name.
    title: Title | None = None
    # None = everybody in the household.
    person_ids: PersonIds | None = None
    note: Note = ""
    # None = one per person eating.
    servings: Servings | None = None

    @model_validator(mode="after")
    def _dish_or_title(self) -> EntryAddArgs:
        if self.dish_id is None and self.title is None:
            raise ValueError("neither a dish nor a title")
        return self


class EntryUpdateArgs(Args):
    """Only the fields sent change. A null means something for servings (one
    per person) and person_ids (everybody); the others can't be emptied by it."""

    id: RowId
    day: Day | None = None
    slot: Slot | None = None
    title: Title | None = None
    note: Note | None = None
    servings: Servings | None = None
    person_ids: PersonIds | None = None

    @model_validator(mode="after")
    def _no_null_where_it_means_nothing(self) -> EntryUpdateArgs:
        for name in ("day", "slot", "title", "note"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} can't be null")
        return self


class EntryCopyArgs(Args):
    id: RowId
    day: Day
    slot: Slot


class _RangeArgs(Args):
    """From `start` to `end`, both included."""

    start: Day
    end: Day

    @model_validator(mode="after")
    def _range(self) -> Self:
        if not 0 <= (self.end - self.start).days < ass3_essen.MAX_DAYS:
            raise ValueError("the end is before the start, or too far from it")
        return self


class ProposalsArgs(_RangeArgs):
    # Which of the proposals in the range: None = all, an empty list = none.
    ids: Annotated[list[RowId], Field(max_length=50)] | None = None


class NeedsArgs(_RangeArgs):
    include_proposed: bool = False


class CartLineArgs(Args):
    picnic_id: Ident
    count: Count


class NeedsToCartArgs(Args):
    items: Annotated[
        list[CartLineArgs], Field(min_length=1, max_length=ass3_essen.CART_JOB_MAX_LINES)
    ]


#: Commands that change the Picnic cart; the mirror is pushed after them, cart and orders too.
CART_WRITES = frozenset({"cart_set", "cart_clear", "cart_add", "cart_remove", "slot_set"})
#: Commands that change the week plan; the mirror is pushed after them.
PLAN_WRITES = frozenset({"plan_entry_add", "plan_entry_update", "plan_entry_copy",
                         "plan_entry_delete", "plan_proposals_accept", "plan_proposals_discard"})
#: The same for items, places and rules, for the groomer's list and the cats' foods.
#: Scanning is not among them, see _scan_in.
STOCK_WRITES = frozenset({"item_update", "item_delete", "item_create",
                          "location_put", "location_delete", "rule_put", "rule_delete", "import_commit",
                          "groom_log_action", "cat_food_put", "cat_food_delete"})


def _expires_at(value: Any) -> datetime:
    if not isinstance(value, str):
        raise CommandError("bad_args")
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        raise CommandError("bad_args") from None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


# ── Failures and logging ──────────────────────────────────────────────────

class Unauthorized(Exception):
    """ass3 refused the token (401, or 403 as its token endpoints answer)."""

    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status


def _describe(exc: Exception) -> str:
    if isinstance(exc, Unauthorized):
        return f"ass3 rejected the token ({exc.status}) - check the ass3_token add-on option"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"ass3 answered HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.TimeoutException):
        return "ass3 timed out"
    if isinstance(exc, httpx.TransportError):
        return f"ass3 unreachable ({type(exc).__name__})"
    return f"{type(exc).__name__}: {exc}"


class _Failures:
    """Failures in a row of one loop. Logs a failure only when it differs
    from the previous one, so a long outage is one line, not one per retry."""

    def __init__(self, what: str) -> None:
        self.what = what
        self.count = 0
        self._last: str | None = None

    def failed(self, exc: Exception) -> float:
        self.count += 1
        message = _describe(exc)
        if message != self._last:
            self._last = message
            known = isinstance(exc, (Unauthorized, httpx.HTTPError))
            level = logging.ERROR if isinstance(exc, Unauthorized) else logging.WARNING
            log.log(level, "%s failed: %s; retrying with backoff", self.what, message, exc_info=not known)
        return backoff_delay(self.count)

    def succeeded(self) -> None:
        if self.count:
            log.info("%s works again after %d failed attempts", self.what, self.count)
        self.count = 0
        self._last = None


# ── The time for Picnic ───────────────────────────────────────────────────

class Deadline:
    """The time one command has for Picnic, from its start: waiting for the cart and for
    its turn counts as well. When it is up, ass3 gets its answer, and what has not gone out
    by then never does, however long the command goes on behind."""

    def __init__(self, seconds: float, wait: SlotWait) -> None:
        #: How long it waits for its turns. Its own: by the time a command that goes on
        #: behind gets there, the link's `_wait` belongs to another.
        self.wait = wait
        #: Whether anything was asked, and whether a change was among it.
        self.asked = self.changing = False
        self._clock = asyncio.get_running_loop().time
        self._ends = self._clock() + seconds
        self._ass3_waits = wait.still_wanted
        wait.still_wanted = lambda: self.left > 0 and self._ass3_waits()

    @property
    def left(self) -> float:
        return self._ends - self._clock()

    def start(self) -> None:
        """Right before the first request of a turn. Ends the command when it is too late."""
        if self.left <= 0:
            raise CommandError("picnic_timeout")
        if not self._ass3_waits():
            raise CommandError("expired")
        self.asked = True

    def start_change(self) -> None:
        """The same right before a change: from here on it may have happened, whatever is
        heard of it."""
        self.start()
        self.changing = True

    @asynccontextmanager
    async def holding(self, lock: asyncio.Lock) -> AsyncIterator[None]:
        """`lock`, if it is to be had in time."""
        try:
            async with asyncio.timeout(max(0.0, self.left)):
                await lock.acquire()
        except TimeoutError:
            raise CommandError("picnic_timeout") from None
        try:
            yield
        finally:
            lock.release()


#: The Picnic work of one command.
PicnicWork = Callable[[Deadline, PicnicClientProtocol], Coroutine[Any, Any, T]]


def _log_late(work: asyncio.Task[Any]) -> None:
    """How it ended, after ass3 was told that it took too long."""
    if work.cancelled():
        return
    if (exc := work.exception()) is None:
        log.info("%s: Picnic has answered after all", work.get_name())
    elif isinstance(exc, CommandError):
        log.info("%s: ended late with %s", work.get_name(), exc.reason)
    else:
        log.error("%s: crashed late", work.get_name(), exc_info=exc)


# ── The link ──────────────────────────────────────────────────────────────

def _scanned_in(lines: list[dict[str, Any]]) -> dict[str, int]:
    return {line["picnic_id"]: line["scanned_in"] for line in lines}


class Ass3Link:
    def __init__(
        self,
        settings: Settings,
        *,
        session_factory: Callable[[], AsyncSession] = async_session,
        picnic_factory: Callable[[], PicnicClientProtocol] = partial(picnic_for, "link"),
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        today: Callable[[], date] = berlin_today,
        lookup: Lookup = lookup_barcode,
    ) -> None:
        self._sessions = session_factory
        self._picnic_factory = picnic_factory
        self._picnic_enabled = bool(settings.picnic_email and settings.picnic_password)
        self._groomer_enabled = settings.groomer_enabled
        self._clock = clock
        self._today = today
        self._lookup = lookup
        self._http = httpx.AsyncClient(
            base_url=settings.ass3_url.strip().rstrip("/"),
            headers={"Authorization": f"Bearer {settings.ass3_token.strip()}"},
            transport=transport,
        )
        # For Picnic, of the command under way (they run one after the other) or the last one.
        self._wait = SlotWait(SLOT_WAIT_S)
        self._push_lock = asyncio.Lock()
        self._reading_picnic = False  # for a snapshot
        # Cart/orders read from Picnic but not delivered to ass3 yet; they
        # ride along with the next snapshot instead of being fetched again.
        self._pending_picnic: dict[str, Any] = {}
        self._last_picnic_fetch: float | None = None
        # The plan_ops.cart_generation() of the cart the apps have, or get with the next
        # snapshot: see _cart_outdated. None: they are to get one soon in any case.
        self._cart_seen: int | None = None
        # What cart, slots and orders were last, when they were asked for, and at which
        # plan_ops.cart_generation(): see _known.
        self._kept: dict[str, tuple[float, int, Any]] = {}
        # Deliveries that have come, the newest last, and when they were asked for.
        self._deliveries: dict[str, tuple[float, dict[str, Any]]] = {}
        # Packs of each product scanned in when a delivery was last shown to somebody.
        self._scanned_shown: dict[str, dict[str, int]] = {}
        # How often Picnic has blocked a cart job. It is left alone then, for half
        # an hour: whoever has waited or read meanwhile must not end that.
        self._blocks = 0
        # When each request of the last PICNIC_COMMAND_WINDOW_S was admitted.
        self._picnic_commands: deque[float] = deque()
        self._need_reads: deque[float] = deque()
        # Picnic work of commands, also of those that were answered without waiting for it.
        self._at_picnic: set[asyncio.Task[Any]] = set()
        # The running cart job or the last one; its task is done once the
        # push after it is, too.
        self._cart_job: ass3_essen.CartJob | None = None
        self._cart_task: asyncio.Task[None] | None = None
        self._restock = RestockQueue(
            session_factory=session_factory,
            picnic_factory=picnic_factory,
            refused=self._restock_refused,
            after_adding=self._push_restocked_cart,
        )
        self._poll_failures = _Failures("command poll")
        self._snapshot_failures = _Failures("snapshot push")
        self._commands: dict[str, tuple[type[Args], Callable[[Any], Awaitable[dict[str, Any]]]]] = {
            "scan_in": (ScanInArgs, self._scan_in),
            "scan_out": (ScanOutArgs, self._scan_out),
            "item_get": (ItemArgs, self._item_get),
            "item_update": (ItemUpdateArgs, partial(self._change_stock, ass3_vorrat.item_update)),
            "item_delete": (ItemDeleteArgs, self._item_delete),
            "item_create": (ItemCreateArgs, self._item_create),
            "location_put": (LocationPutArgs, partial(self._change_stock, ass3_vorrat.location_put)),
            "location_delete": (LocationDeleteArgs, partial(self._change_stock, ass3_vorrat.location_delete)),
            "rule_put": (RulePutArgs, self._rule_put),
            "rule_delete": (RuleDeleteArgs, partial(self._change_stock, ass3_vorrat.rule_delete)),
            "cart_get": (EmptyArgs, self._cart_get),
            "cart_set": (CartSetArgs, self._cart_set),
            "cart_clear": (CartClearArgs, self._cart_clear),
            "cart_add": (CartArgs, partial(self._cart, add=True)),
            "cart_remove": (CartArgs, partial(self._cart, add=False)),
            "picnic_search": (SearchArgs, self._search),
            "slots_get": (EmptyArgs, self._slots_get),
            "slot_set": (SlotSetArgs, self._slot_set),
            "orders_get": (EmptyArgs, self._orders_get),
            "import_get": (ImportGetArgs, self._import_get),
            "import_commit": (ImportCommitArgs, self._import_commit),
            "refresh": (RefreshArgs, self._refresh),
            "cat_feed": (CatFeedArgs, self._cat_feed),
            "cat_unfeed": (CatUnfeedArgs, self._cat_unfeed),
            "plan_week": (PlanWeekArgs, self._plan_week),
            "dishes_list": (EmptyArgs, self._dishes_list),
            "dish_get": (IdArgs, self._dish_get),
            "plan_entry_add": (EntryAddArgs, self._plan_entry_add),
            "plan_entry_update": (EntryUpdateArgs, self._plan_entry_update),
            "plan_entry_copy": (EntryCopyArgs, self._plan_entry_copy),
            "plan_entry_delete": (IdArgs, self._plan_entry_delete),
            "plan_proposals_accept": (ProposalsArgs, partial(self._plan_proposals, accept=True)),
            "plan_proposals_discard": (ProposalsArgs, partial(self._plan_proposals, accept=False)),
            "needs_get": (NeedsArgs, self._needs_get),
            "needs_to_cart": (NeedsToCartArgs, self._needs_to_cart),
            "cart_job_get": (EmptyArgs, self._cart_job_get),
            "groom_log_get": (GroomLogArgs, partial(self._read, ass3_pflege.groom_log_get)),
            "groom_log_action": (GroomActionArgs, partial(self._change_stock, ass3_pflege.groom_log_action)),
            "groom_run": (EmptyArgs, ass3_pflege.groom_run),
            "cat_food_put": (CatFoodPutArgs, partial(self._change_stock, ass3_pflege.cat_food_put)),
            "cat_food_delete": (CatFoodDeleteArgs, partial(self._change_stock, ass3_pflege.cat_food_delete)),
        }

    async def aclose(self) -> None:
        running = [*self._at_picnic, *([self._cart_task] if self._cart_task is not None else [])]
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        await self._restock.aclose()
        await self._http.aclose()

    async def run(self) -> None:
        try:
            await asyncio.gather(self._poll_loop(), self._snapshot_loop())
        finally:
            await self.aclose()

    async def _request(self, method: str, path: str, *, timeout: float = REQUEST_TIMEOUT_S, **kwargs: Any) -> httpx.Response:
        response = await self._http.request(method, PREFIX + path, timeout=timeout, **kwargs)
        if response.status_code in (401, 403):
            raise Unauthorized(response.status_code)
        response.raise_for_status()
        return response

    # ── Commands ──

    async def _poll_loop(self) -> None:
        while True:
            started = self._clock()
            try:
                count = await self.poll_once()
            except Exception as exc:
                await asyncio.sleep(self._poll_failures.failed(exc))
                continue
            self._poll_failures.succeeded()
            rest = MIN_EMPTY_POLL_S - (self._clock() - started)
            if count == 0 and rest > 0:
                await asyncio.sleep(rest)

    async def poll_once(self) -> int:
        """One long-poll: run what came in, in order, and post each result.
        Returns how many commands came.

        A failed result post raises and drops the rest of the batch: better
        unexecuted (ass3 reports "no answer") than executed unreported."""
        response = await self._request(
            "GET", "/commands", params={"wait": POLL_WAIT_S}, timeout=POLL_TIMEOUT_S
        )
        commands = response.json().get("commands") or []
        cart_changed = fed = planned = stocked = False
        self._wait = SlotWait(SLOT_WAIT_S)
        for command in commands:
            result = await self.execute(command, wait_s=self._wait.left)
            if result is None:
                continue
            await self._request("POST", "/results", json=result)
            if result["ok"] and command.get("action") in CART_WRITES:
                cart_changed = True
            if result["ok"] and command.get("action") in ("cat_feed", "cat_unfeed"):
                fed = True
            if result["ok"] and command.get("action") in PLAN_WRITES:
                planned = True
            if result["ok"] and command.get("action") in STOCK_WRITES:
                stocked = True
        if cart_changed or fed or planned or stocked:
            # The next poll waits for this, and with it the next commands.
            wait = Deadline(PICNIC_LIMIT_S, SlotWait(self._wait.left)).wait
            await self._push_quietly(picnic=cart_changed, wait=wait)
        return len(commands)

    async def execute(self, command: Any, *, wait_s: float | None = None) -> dict[str, Any] | None:
        """Run one command; the result to post, or None if it has no id.

        `expired` says that it was not carried out: ass3 had given up on it, or
        would have before its turn at Picnic (`wait_s`, by default SLOT_WAIT_S).
        The need and the snapshot do without that turn: they have something to
        say without the cart, and change nothing.
        """
        cmd_id = command.get("id") if isinstance(command, dict) else None
        if not isinstance(cmd_id, str) or not cmd_id:
            log.warning("command without id ignored: %r", command)
            return None
        action = command.get("action")
        args: Any = command.get("args") or {}
        wait = self._wait = SlotWait(SLOT_WAIT_S if wait_s is None else wait_s)
        try:
            expires_at = _expires_at(command.get("expires_at"))
            wait.still_wanted = lambda: datetime.now(UTC) <= expires_at
            if not wait.still_wanted():
                raise CommandError("expired")
            if not isinstance(action, str) or action not in self._commands:
                raise CommandError("unknown_action")
            model, run = self._commands[action]
            try:
                parsed = model.model_validate(args)
            except ValidationError:
                raise CommandError("bad_args") from None
            data = await run(parsed)
        except CommandError as e:
            result: dict[str, Any] = {"id": cmd_id, "ok": False, "error": e.reason}
        except Exception:
            log.exception("command %s %s crashed", action, cmd_id)
            result = {"id": cmd_id, "ok": False, "error": "internal_error"}
        else:
            result = {"id": cmd_id, "ok": True, "data": data}
        log.info(
            "command %s %s %s: %s", cmd_id, action, args, "ok" if result["ok"] else result["error"]
        )
        return result

    def _picnic(self, wait: SlotWait | None) -> PicnicClientProtocol:
        """The client; with `wait` its calls raise NoSlot when that is over."""
        client = self._picnic_factory()
        return client.within(wait) if wait is not None and isinstance(client, PacedPicnic) else client

    def _picnic_or_none(self) -> PicnicClientProtocol | None:
        """The client for the command under way."""
        try:
            return self._picnic(self._wait)
        except Exception:
            return None

    # Neither of the two pushes a snapshot: the fingerprint sees the change
    # within FINGERPRINT_EVERY_S, and ass3 takes the answer into its mirror.

    async def _scan_in(self, args: ScanInArgs) -> dict[str, Any]:
        answer = await ass3_vorrat.book_once(
            self._sessions, args.op, "scan_in",
            lambda db: ass3_vorrat.scan_in(db, args, self._lookup),
            barcode=args.barcode,
        )
        if answer["created"] and not answer["replayed"]:
            runner.request_run("barcode")
        return answer

    async def _scan_out(self, args: ScanOutArgs) -> dict[str, Any]:
        """Answers as soon as it is booked; the restock check comes after, as
        reading the cart may take longer than ass3 waits."""
        answer = await ass3_vorrat.book_once(
            self._sessions, args.op, "scan_out", lambda db: ass3_vorrat.scan_out(db, args),
            barcode=args.barcode,
        )
        if answer["removed"] and not answer["replayed"]:
            self._restock_later(args.barcode)
        return answer

    async def _item_get(self, args: ItemArgs) -> dict[str, Any]:
        async with self._sessions() as db:
            return await ass3_vorrat.item_get(db, args.barcode)

    async def _read(
        self, read: Callable[[AsyncSession, Any], Awaitable[dict[str, Any]]], args: Args
    ) -> dict[str, Any]:
        async with self._sessions() as db:
            return await read(db, args)

    async def _change_stock(
        self, change: Callable[[AsyncSession, Any], Awaitable[dict[str, Any]]], args: Args
    ) -> dict[str, Any]:
        """One change of an item, a place or a rule, of the groomer's list or a food; a
        refused one is dropped whole.
        Tried once more after a deadlock: not everybody who changes items and
        places locks them in the same order (the backup import, for one)."""
        for last_try in (False, True):
            try:
                async with self._sessions() as db:
                    answer = await change(db, args)
                    await db.commit()
                    return answer
            except DBAPIError as exc:
                if last_try or not is_deadlock(exc):
                    raise
        raise AssertionError("unreachable")

    async def _item_delete(self, args: ItemDeleteArgs) -> dict[str, Any]:
        answer = await self._change_stock(ass3_vorrat.item_delete, args)
        self._restock_later(args.barcode)  # gone is short as well, if there is a rule
        return answer

    async def _item_create(self, args: ItemCreateArgs) -> dict[str, Any]:
        answer = await ass3_vorrat.book_once(
            self._sessions, args.op, "item_create", lambda db: ass3_vorrat.item_create(db, args),
            name=args.name,
        )
        if not answer["replayed"]:
            runner.request_run("custom")
        return answer

    async def _rule_put(self, args: RulePutArgs) -> dict[str, Any]:
        """Make a rule or change one; the stock is checked against it after the
        answer. Picnic is asked before anything is changed or locked."""
        if args.target_quantity < args.min_quantity:
            raise CommandError("target_below_min")
        if not self._picnic_enabled:
            raise CommandError("picnic_not_configured")
        async with self._sessions() as db:
            product = (
                await self._picnic_product(db, args.barcode)
                if await ass3_vorrat.wants_new_rule(db, args)
                else None
            )
        if product is not None:
            answer = await self._change_stock(partial(ass3_vorrat.rule_add, product=product), args)
        else:
            answer = await self._change_stock(ass3_vorrat.rule_change, args)
        self._restock_later(args.barcode)
        return answer

    async def _picnic_product(self, db: AsyncSession, barcode: str) -> PicnicProduct:
        """What Picnic sells under a barcode that is to get a rule, asked live
        only when nobody knows it yet. Remembered also when no rule comes of it:
        who is told that the product has one has to find it under this barcode."""
        product = await resolve_known(db, barcode)
        await db.commit()
        if await rule_for_barcode(db, barcode) is not None:  # on another pack of the product
            raise CommandError("changed_meanwhile")
        if product is None and has_gtin(barcode):
            product = await self._ask_picnic(partial(self._look_up, barcode))
        if product is None:
            raise CommandError("picnic_product_not_found")
        return product

    async def _look_up(
        self, barcode: str, _deadline: Deadline, client: PicnicClientProtocol
    ) -> PicnicProduct | None:
        # In a session of its own: this may outlast the command.
        async with self._sessions() as db:
            product, _ = await resolve_picnic(db, client, barcode)
            await db.commit()
        return product

    def _restock_later(self, barcode: str) -> None:
        """After the commit of whatever may have left `barcode` short."""
        self._restock.note(barcode)

    async def restock_idle(self) -> None:
        """Until no restock check is due or under way any more (for tests)."""
        await self._restock.idle()

    async def picnic_idle(self) -> None:
        """Until no command is at Picnic any more, answered or not (for tests)."""
        while self._at_picnic:
            await asyncio.wait(self._at_picnic)

    def _restock_refused(self) -> str | None:
        """Take a Picnic slot for one top-up, or say why there is none."""
        try:
            self._take_picnic_slots(1)
        except CommandError as exc:
            return exc.reason
        return None

    async def _push_restocked_cart(self) -> None:
        await self._push_quietly(picnic=True)

    async def _cat_feed(self, args: CatFeedArgs) -> dict[str, Any]:
        """One line in the feeding log, as the terminal writes it."""
        fed_at = None
        if args.fed_at is not None:
            try:
                fed_at = datetime.fromisoformat(args.fed_at)
                if fed_at.tzinfo is None:
                    raise CommandError("bad_args")
                fed_at = fed_at.astimezone(UTC)
            except (ValueError, OverflowError):  # the latter at either end of the calendar
                raise CommandError("bad_args") from None
        async with self._sessions() as db:
            food = await db.get(CatFood, args.food_id)
            if food is None:
                raise CommandError("not_found")
            try:
                feeding = await record_feeding(db, food, args.amount, fed_at)
            except FeedingInFuture:
                raise CommandError("in_future") from None
            return feeding_row(feeding)

    async def _cat_unfeed(self, args: CatUnfeedArgs) -> dict[str, Any]:
        async with self._sessions() as db:
            feeding = await db.get(CatFeeding, args.id)
            if feeding is None:
                raise CommandError("not_found")
            await db.delete(feeding)
            await db.commit()
        return {"id": args.id}

    async def _plan_week(self, args: PlanWeekArgs) -> dict[str, Any]:
        async with self._sessions() as db:
            return await ass3_essen.plan_week(
                db, args.start, args.days, today=self._today(), groomer_enabled=self._groomer_enabled
            )

    async def _dishes_list(self, _args: EmptyArgs) -> dict[str, Any]:
        async with self._sessions() as db:
            return await ass3_essen.dishes_list(db)

    async def _dish_get(self, args: IdArgs) -> dict[str, Any]:
        async with self._sessions() as db:
            dish = await db.get(Dish, args.id)
            if dish is None:
                raise CommandError("not_found")
            return await ass3_essen.dish_payload(db, dish)

    @asynccontextmanager
    async def _plan_session(self) -> AsyncIterator[AsyncSession]:
        """A session for one change of the plan. When the plan refuses it, the
        command ends with the matching reason and the session is dropped
        uncommitted: an entry in it may be half changed."""
        try:
            async with self._sessions() as db:
                yield db
        except plan_ops.NotFound as exc:
            raise CommandError("dish_not_found" if exc.what == "dish" else "not_found") from None
        except UnknownPerson:
            raise CommandError("unknown_person") from None
        except PlanError:
            raise CommandError("bad_args") from None

    async def _plan_entry(self, db: AsyncSession, entry_id: int) -> MealPlanEntry:
        """The entry as stored, with its dish and persons, whatever `db` still holds of it."""
        entry = await db.get(MealPlanEntry, entry_id, populate_existing=True)
        if entry is None:
            raise plan_ops.NotFound("entry")
        return entry

    async def _commit_entry(self, db: AsyncSession, entry: MealPlanEntry, *, wake: bool) -> dict[str, Any]:
        """Commit, then wake the groomer if there is something for it; the entry
        as the answer. That is ready before the commit: nothing that fails
        after it may make a stored change look like a refused one."""
        answer = ass3_essen.entry_payload(
            await self._plan_entry(db, entry.id),
            today=self._today(),
            groomer_enabled=self._groomer_enabled,
        )
        await db.commit()
        if wake:
            runner.request_run("ass3")
        return answer

    async def _plan_entry_add(self, args: EntryAddArgs) -> dict[str, Any]:
        async with self._plan_session() as db:
            entry = await plan_ops.create_entry(db, EntryIn(**args.model_dump()))
            return await self._commit_entry(db, entry, wake=entry.dish_id is None)

    async def _plan_entry_update(self, args: EntryUpdateArgs) -> dict[str, Any]:
        # Only what was sent, and never an index: a moved entry goes to the end of its cell.
        changes = EntryUpdate(**args.model_dump(include=args.model_fields_set - {"id"}))
        async with self._plan_session() as db:
            entry = await self._plan_entry(db, args.id)
            reopened = await plan_ops.update_entry(db, entry, changes)
            return await self._commit_entry(db, entry, wake=reopened)

    async def _plan_entry_copy(self, args: EntryCopyArgs) -> dict[str, Any]:
        async with self._plan_session() as db:
            source = await self._plan_entry(db, args.id)
            entry = await plan_ops.copy_entry(db, source, args.day, args.slot)
            return await self._commit_entry(
                db, entry, wake=entry.dish_id is None and entry.groomed_at is None
            )

    async def _plan_entry_delete(self, args: IdArgs) -> dict[str, Any]:
        async with self._plan_session() as db:
            await plan_ops.delete_entry(db, await self._plan_entry(db, args.id))
            await db.commit()
        return {"id": args.id}

    async def _plan_proposals(self, args: ProposalsArgs, *, accept: bool) -> dict[str, Any]:
        async with self._plan_session() as db:
            changed = await plan_ops.set_proposals(db, args.start, args.end, args.ids, accept=accept)
            await db.commit()
        if accept and changed:
            runner.request_run("ass3")
        return {"accepted" if accept else "discarded": changed}

    async def _needs_get(self, args: NeedsArgs) -> dict[str, Any]:
        """The shopping need as the planner page shows it. Without Picnic it
        still answers, and says why cart and orders are not taken off."""
        # Before the cart is read. The apps put in what is still missing unless a job
        # is running, so "done" next to a cart from before its end would buy twice.
        cart_job = self._cart_job_payload()
        async with self._sessions() as db:
            cart, incoming, problem = await self._cart_and_orders(db)
            needs = await meal_plan.compute_needs(
                db, args.start, args.end,
                include_proposed=args.include_proposed, cart=cart, incoming=incoming,
            )
        answer = NeedsResponse(
            start=args.start,
            end=args.end,
            items=needs.items,
            unlinked=needs.unlinked,
            entries=needs.entries,
            entries_without_dish=needs.entries_without_dish,
            picnic_live=problem is None,
            picnic_error=problem,
        )
        return answer.model_dump(mode="json") | {
            "groomer_enabled": self._groomer_enabled,
            "cart_job": cart_job,
        }

    async def _needs_to_cart(self, args: NeedsToCartArgs) -> dict[str, Any]:
        """Start putting the lines into the cart and answer at once; how it
        goes on is asked for with cart_job_get. Ordering stays with the household.

        `busy` while somebody else fills or orders the cart. The lines come
        from a need read before: `changed_meanwhile` when the cart has changed
        since, `cart_unknown` when that need was counted without the cart."""
        if not self._picnic_enabled:
            raise CommandError("picnic_not_configured")
        # A job's push outlasts its claim on the cart.
        if self._cart_task is not None and not self._cart_task.done():
            raise CommandError("busy")
        try:
            claim = claim_cart("fill")
        except CartBusy:
            raise CommandError("busy") from None
        try:
            async with self._sessions() as db:
                rows = await db.execute(
                    select(PicnicProduct.picnic_id, PicnicProduct.name)
                    .where(PicnicProduct.picnic_id.in_({line.picnic_id for line in args.items}))
                )
                names = {picnic_id: name for picnic_id, name in rows.all()}
                if plan_ops.list_is_old():
                    try:
                        async with self._need_read(self._picnic_or_none()) as picnic:
                            await plan_ops.recheck_old_cart(db, picnic)
                    except NoSlot:
                        raise CommandError("expired") from None
            # Nothing is awaited from here to the start, so what is checked still holds then.
            if not self._wait.still_wanted():  # the cart was read, but that took its time
                raise CommandError("expired")
            try:
                plan_ops.require_known_cart()
            except plan_ops.CartChanged:
                raise CommandError("changed_meanwhile") from None
            except plan_ops.CartUnread:
                raise CommandError("cart_unknown") from None
            admitted_at = self._take_picnic_slots(len(args.items))
            lines = [(i.picnic_id, i.count, names.get(i.picnic_id, i.picnic_id)) for i in args.items]
            job = ass3_essen.CartJob(id=secrets.token_hex(4), total=len(lines), started_at=datetime.now(UTC))
            task = asyncio.create_task(
                self._work_cart_job(job, lines, claim, admitted_at), name="ass3_cart_job"
            )
        except BaseException:
            claim.release()
            raise
        task.add_done_callback(lambda _: claim.release())
        self._cart_job, self._cart_task = job, task
        return {"job": self._cart_job_payload()}

    async def _work_cart_job(
        self,
        job: ass3_essen.CartJob,
        lines: list[tuple[str, int, str]],
        claim: CartClaim,
        admitted_at: float,
    ) -> None:
        await ass3_essen.run_cart_job(
            job, lines, picnic_factory=self._picnic_factory, pause_s=ass3_essen.CART_JOB_PAUSE_S
        )
        claim.release()  # the push needs no claim, and may take a while
        self._give_picnic_slots_back(job.total - job.done, admitted_at)
        # After a block leave Picnic alone: the next regular read brings the cart.
        blocked = job.reason == ass3_essen.BLOCKED
        if blocked:
            self._last_picnic_fetch = self._clock()
            self._blocks += 1
            self._cart_seen = plan_ops.cart_generation()
        await self._push_quietly(picnic=not blocked)

    async def _cart_job_get(self, _args: EmptyArgs) -> dict[str, Any]:
        return {"job": self._cart_job_payload()}

    def _cart_job_payload(self) -> dict[str, Any] | None:
        return self._cart_job.payload() if self._cart_job is not None else None

    async def _cart_and_orders(self, db: AsyncSession) -> tuple[dict[str, int], dict[str, int], str | None]:
        """plan_ops.cart_and_orders within the need reads' window: asking
        Picnic takes a slot, the cache doesn't. A full window or no turn at
        Picnic is one more reason to do without, never an error."""
        client = self._picnic_or_none()
        if not self._picnic_enabled or plan_ops.live_cart_fresh():
            return await plan_ops.cart_and_orders(db, client, enabled=self._picnic_enabled)
        try:
            async with self._need_read(client) as picnic:
                return await plan_ops.cart_and_orders(db, picnic, enabled=True)
        except NoSlot:
            problem = NEEDS_NO_TURN
        except CommandError:  # rate_limited
            problem = NEEDS_RATE_LIMITED
        plan_ops.cart_not_read()
        return {}, {}, problem

    @asynccontextmanager
    async def _need_read(self, client: PicnicClientProtocol | None) -> AsyncIterator[PicnicClientProtocol | None]:
        """One turn at Picnic for reading cart and orders, within the need reads' window."""
        admitted_at = self._admit(self._need_reads, NEED_READS_PER_WINDOW, 1)
        try:
            async with one_turn(client, "needs") as picnic:
                yield picnic
        except NoSlot:
            self._need_reads.remove(admitted_at)
            raise

    def _take_picnic_slots(self, n: int) -> float:
        """Admit n Picnic requests, or refuse them all; when they were admitted."""
        if not self._picnic_enabled:
            raise CommandError("picnic_not_configured")
        return self._admit(self._picnic_commands, PICNIC_COMMANDS_PER_WINDOW, n)

    def _give_picnic_slots_back(self, n: int, admitted_at: float) -> None:
        """Requests admitted then that were never sent."""
        for _ in range(min(n, self._picnic_commands.count(admitted_at))):
            self._picnic_commands.remove(admitted_at)

    def _admit(self, window: deque[float], limit: int, n: int) -> float:
        now = self._clock()
        while window and now - window[0] >= PICNIC_COMMAND_WINDOW_S:
            window.popleft()
        if len(window) + n > limit:
            raise CommandError("rate_limited")
        window.extend([now] * n)
        return now

    async def _ask_picnic(self, work: PicnicWork[T], *, places: int = 1) -> T:
        """The Picnic work of a command: its places in the commands' window, and in time.
        `work` makes its requests with the client it is given, several in one one_turn."""
        return await self._bounded(
            lambda deadline: self._with_picnic(deadline, partial(work, deadline), places=places)
        )

    async def _bounded(self, work: Callable[[Deadline], Coroutine[Any, Any, T]]) -> T:
        """Do `work`, but answer after PICNIC_LIMIT_S at the latest: `outcome_unknown` when a
        change is out, `picnic_timeout` when none is, and none will be any more.

        A request that is out can't be called back, so `work` goes on by itself, with its
        turn and what else it holds; what comes of it only goes into the log."""
        deadline = Deadline(PICNIC_LIMIT_S, self._wait)
        task = asyncio.create_task(work(deadline), name="ass3_picnic")
        self._at_picnic.add(task)
        task.add_done_callback(self._at_picnic.discard)
        # Begun after the deadline, so it is over later: what it answers, still holds then.
        done, _ = await asyncio.wait([task], timeout=PICNIC_LIMIT_S)
        if not done:
            task.add_done_callback(_log_late)
            raise CommandError("outcome_unknown" if deadline.changing else "picnic_timeout")
        return task.result()

    async def _with_picnic(
        self, deadline: Deadline, call: Callable[[PicnicClientProtocol], Awaitable[T]], *, places: int
    ) -> T:
        """Run the Picnic call of a command, if one more is admitted; its failure ends
        the command with a short reason."""
        admitted_at = self._take_picnic_slots(places)
        try:
            return await call(self._picnic(deadline.wait))
        except CommandError:
            if not deadline.asked:
                self._give_picnic_slots_back(places, admitted_at)
            raise
        except NoSlot:
            if not deadline.asked:
                self._give_picnic_slots_back(places, admitted_at)
            raise CommandError("expired") from None
        except PicnicNotConfigured:
            raise CommandError("picnic_not_configured") from None
        except PicnicReauthRequired:
            raise CommandError("picnic_login_required") from None
        except Exception as e:
            self._rest_after_block(e)
            if isinstance(e, PicnicAPIError) and surely_refused(e):
                raise CommandError(f"picnic_rejected: {e.message or e.code}"[:120]) from None
            # Also a 5xx in JSON: Picnic may have done it all the same.
            log.warning("Picnic call for ass3 failed", exc_info=True)
            raise CommandError("picnic_error") from None

    def _rest_after_block(self, exc: Exception) -> None:
        """After a block no cart is read for the apps for a minute, however outdated theirs is."""
        if is_block(exc):
            self._last_picnic_fetch = self._clock()

    async def _cart_get(self, _args: EmptyArgs) -> dict[str, Any]:
        """The cart, for a minute the one read last, as long as nobody has changed it."""
        if not self._picnic_enabled:
            raise CommandError("picnic_not_configured")
        read = self._known("cart", ass3_picnic.CART_MAX_AGE_S) or await self._ask_picnic(self._read_cart)
        return {"cart": read.cart, "read_at": read.read_at}

    def _known(self, what: str, max_age_s: float) -> Any:
        """What Picnic said last about `what`, or None when it may be different by now: too
        old, or somebody has changed or is changing the cart. An order changes them all."""
        asked_at, generation, answer = self._kept.get(what, (0.0, 0, None))
        if (
            answer is None
            or self._clock() - asked_at >= max_age_s
            or generation != plan_ops.cart_generation()
            or plan_ops.cart_is_changing()
            or is_filled_or_ordered()
        ):
            return None
        return answer

    async def _read_cart(self, deadline: Deadline, client: PicnicClientProtocol) -> CartRead:
        async with one_turn(client, "cart_get") as picnic:
            return await self._look(deadline, picnic)

    async def _look(self, deadline: Deadline, picnic: PicnicClientProtocol) -> CartRead:
        """The cart as Picnic has it, in a turn. cart_get answers with it from now on, also
        when it comes too late for the command that asked."""
        deadline.start()
        asked_at = self._clock()
        read = await ass3_picnic.read_cart(picnic)
        self._kept["cart"] = asked_at, read.generation, read
        return read

    async def _cart_set(self, args: CartSetArgs) -> dict[str, Any]:
        """So many of one product. Sent twice it buys once: then it is that already."""
        cart, changed = await self._ask_picnic(partial(self._make_cart, "cart_set", args))
        return {"cart": cart, "changed": changed}

    async def _cart_clear(self, args: CartClearArgs) -> dict[str, Any]:
        """Take everything out, if it is what the app has seen. It claims the cart, so no
        list is put in at the same time and no half of it ordered."""
        async def work(deadline: Deadline, client: PicnicClientProtocol) -> dict[str, Any]:
            try:
                claim = claim_cart("fill")
            except CartBusy:
                raise CommandError("busy") from None
            with claim:
                cart, _ = await self._make_cart("cart_clear", args, deadline, client, claimed=True)
            return cart

        return {"cart": await self._ask_picnic(work)}

    async def _make_cart(
        self,
        what: str,
        args: CartSetArgs | CartClearArgs,
        deadline: Deadline,
        client: PicnicClientProtocol,
        *,
        claimed: bool = False,
    ) -> tuple[dict[str, Any], bool]:
        """Bring the cart to what the app wants: read it, compare, change it and read it
        back, all in one turn and with the restock kept out. The cart, and whether it was
        changed; `changed_meanwhile` when it is neither as wanted nor as the app has seen it."""
        if not claimed:
            self._keep_off_a_taken_cart()  # at once, not only after the wait
        # First the lock, then the turn: whoever has the lock waits for turns.
        async with deadline.holding(restock.restock_lock), one_turn(client, what) as picnic:
            now = await self._look(deadline, picnic)
            there = ass3_picnic.cart_counts(now.cart)
            if not (as_seen := args.fits(there)):
                # Perhaps changed where the add-on doesn't see it, in Picnic's own app for
                # one: what anybody here has read before may be just as old.
                plan_ops.forget_live_cart()
            change = args.change(there)
            if change is None or not as_seen:
                self._pending_picnic["cart"] = now.cart
            if change is None:
                return now.cart, False
            if not as_seen:
                raise CommandError("changed_meanwhile")
            return await self._change_cart(deadline, picnic, change, claimed=claimed), True

    async def _cart(self, args: CartArgs, *, add: bool) -> dict[str, Any]:
        def change(picnic: PicnicClientProtocol) -> Awaitable[Any]:
            return (picnic.add_product if add else picnic.remove_product)(args.picnic_id, count=args.count)

        async def work(deadline: Deadline, client: PicnicClientProtocol) -> dict[str, Any]:
            self._keep_off_a_taken_cart()
            async with one_turn(client, "cart_add" if add else "cart_remove") as picnic:
                return await self._change_cart(deadline, picnic, change)

        return await self._ask_picnic(work)

    def _keep_off_a_taken_cart(self) -> None:
        if is_filled_or_ordered():
            raise CommandError("busy")

    async def _change_cart(
        self,
        deadline: Deadline,
        picnic: PicnicClientProtocol,
        change: ass3_picnic.Change,
        *,
        claimed: bool = False,
    ) -> dict[str, Any]:
        """Send one change, and read the cart back. In one turn: behind everybody who asks
        meanwhile, the read-back would nearly always come too late."""
        if not claimed:
            self._keep_off_a_taken_cart()  # somebody may have taken it during the wait
        outdated = self._cart_outdated
        deadline.start_change()
        with plan_ops.changing_cart():
            await change(picnic)
        try:
            now = await ass3_picnic.read_cart(picnic)
        except Exception as exc:
            log.warning("the cart after a change for ass3 is unreadable", exc_info=True)
            self._rest_after_block(exc)  # the snapshot loop reads it, but then not at once
            # Not a plain failure: a retry would change the cart twice.
            raise CommandError("cart_changed_but_unreadable") from None
        self._push_changed(now, outdated=outdated)
        return now.cart

    def _push_changed(self, now: CartRead, *, outdated: bool) -> None:
        """The cart after a change of ours goes to the apps with the next snapshot.
        `outdated`: theirs was before it, so somebody else has changed it as well, perhaps
        by an order; then the snapshot loop still reads everything."""
        self._pending_picnic["cart"] = now.cart
        if not outdated:
            self._cart_seen = now.generation

    async def _slots_get(self, _args: EmptyArgs) -> dict[str, Any]:
        async def work(deadline: Deadline, client: PicnicClientProtocol) -> SlotsRead:
            async with one_turn(client, "slots_get") as picnic:
                return await self._look_at_slots(deadline, picnic)

        if not self._picnic_enabled:
            raise CommandError("picnic_not_configured")
        read = self._known("slots", ass3_picnic.SLOTS_MAX_AGE_S) or await self._ask_picnic(work)
        return read.payload

    async def _look_at_slots(self, deadline: Deadline, picnic: PicnicClientProtocol) -> SlotsRead:
        deadline.start()
        asked_at = self._clock()
        read = await ass3_picnic.read_slots(picnic)
        self._kept["slots"] = asked_at, read.cart.generation, read
        return read

    async def _slot_set(self, args: SlotSetArgs) -> dict[str, Any]:
        """Choose a delivery window. Ordering stays with the household."""
        async def work(deadline: Deadline, client: PicnicClientProtocol) -> dict[str, Any]:
            self._keep_off_a_taken_cart()
            async with deadline.holding(restock.restock_lock), one_turn(client, "slot_set") as picnic:
                there = await self._look_at_slots(deadline, picnic)
                if there.chosen == args.slot_id:
                    return there.payload
                if there.chosen != args.seen or not there.is_free(args.slot_id):
                    plan_ops.forget_live_cart()  # what the app reloads must not be as old as what it had
                    raise CommandError("changed_meanwhile" if there.chosen != args.seen else "slot_gone")
                self._keep_off_a_taken_cart()
                outdated = self._cart_outdated
                deadline.start_change()
                with plan_ops.changing_cart():  # Picnic answers with a cart of its own making
                    await picnic.set_delivery_slot(args.slot_id)
                try:
                    now = await ass3_picnic.read_slots(picnic)
                except Exception as exc:
                    log.warning("the slots after a choice for ass3 are unreadable", exc_info=True)
                    self._rest_after_block(exc)
                    raise CommandError("outcome_unknown") from None
                self._push_changed(now.cart, outdated=outdated)
                if now.chosen != args.slot_id:
                    raise CommandError("slot_not_taken")
                return now.payload

        return await self._ask_picnic(work, places=2)

    async def _orders_get(self, _args: EmptyArgs) -> dict[str, Any]:
        """Running orders and the last that came; whether they are booked in is looked up
        each time, that is not Picnic's to say."""
        async def work(deadline: Deadline, client: PicnicClientProtocol) -> RecentOrdersResponse:
            async with one_turn(client, "orders_get") as picnic:
                deadline.start()
                asked_at, generation = self._clock(), plan_ops.cart_generation()
                parsed = await parse_recent_orders(
                    while_wanted(picnic, deadline.wait), ass3_picnic.RECENT_DELIVERIES, keep_unread=True
                )
            self._kept["orders"] = asked_at, generation, parsed
            return parsed

        if not self._picnic_enabled:
            raise CommandError("picnic_not_configured")
        parsed = self._known("orders", ass3_picnic.ORDERS_MAX_AGE_S) or await self._ask_picnic(work)
        async with self._sessions() as db:
            return await ass3_picnic.orders_payload_full(db, parsed)

    async def _import_get(self, args: ImportGetArgs) -> dict[str, Any]:
        """What is in a delivery that has come, and where it may go."""
        detail = await self._delivery(args.delivery_id)
        async with self._sessions() as db:
            answer = await ass3_picnic.import_payload(db, args.delivery_id, detail)
        self._scanned_shown.pop(args.delivery_id, None)
        self._scanned_shown[args.delivery_id] = _scanned_in(answer["lines"])
        while len(self._scanned_shown) > ass3_picnic.DETAILS_KEEP:
            del self._scanned_shown[next(iter(self._scanned_shown))]
        return answer

    async def _import_commit(self, args: ImportCommitArgs) -> dict[str, Any]:
        """Book a delivery in, once: a second time it is already_imported."""
        detail = await self._delivery(args.delivery_id)
        shown = self._scanned_shown.get(args.delivery_id)
        if shown is not None:
            # Somebody scanned packs of it in since: what was proposed is too much now.
            async with self._sessions() as db:
                lines = await ass3_picnic.import_lines(db, detail)
            if _scanned_in(lines) != shown:
                raise CommandError("changed_meanwhile")
        answer = await self._change_stock(partial(ass3_picnic.book_delivery, detail=detail), args)
        self._deliveries.pop(args.delivery_id, None)
        self._scanned_shown.pop(args.delivery_id, None)
        plan_ops.forget_live_cart()  # its packs are here now, not on their way
        if answer["booked"]:
            runner.request_run("import")
        return answer

    async def _delivery(self, delivery_id: str) -> dict[str, Any]:
        """A delivery that has come and is not booked in, kept for DETAIL_MAX_AGE_S."""
        async def work(deadline: Deadline, client: PicnicClientProtocol) -> dict[str, Any]:
            async with one_turn(client, "import_get") as picnic:
                deadline.start()
                return await picnic.get_delivery(delivery_id)

        if not self._picnic_enabled:
            raise CommandError("picnic_not_configured")
        async with self._sessions() as db:
            if await already_imported(db, delivery_id):
                raise CommandError("already_imported")
        asked_at, detail = self._deliveries.get(delivery_id, (0.0, None))
        if detail is not None and self._clock() - asked_at < ass3_picnic.DETAIL_MAX_AGE_S:
            return detail
        asked_at, detail = self._clock(), await self._ask_picnic(work)
        orders = self._known("orders", ass3_picnic.ORDERS_MAX_AGE_S)
        listed = next((o.status for o in orders.orders if o.delivery_id == delivery_id), None) if orders else None
        if not ass3_picnic.has_come(detail, listed):
            raise CommandError("delivery_not_delivered")
        self._deliveries.pop(delivery_id, None)
        self._deliveries[delivery_id] = asked_at, detail
        while len(self._deliveries) > ass3_picnic.DETAILS_KEEP:
            del self._deliveries[next(iter(self._deliveries))]
        return detail

    async def _search(self, args: SearchArgs) -> dict[str, Any]:
        if not self._picnic_enabled:
            raise CommandError("picnic_not_configured")

        async def work(_deadline: Deadline, client: PicnicClientProtocol) -> list[PicnicSearchResult]:
            async with self._sessions() as db:
                return await searches.search(db, client, args.q)

        hits = searches.kept_hits(args.q)
        if hits is None:
            hits = await self._ask_picnic(work)
        return ass3_picnic.search_payload(hits[:SEARCH_LIMIT])

    async def _refresh(self, _args: RefreshArgs) -> dict[str, Any]:
        try:
            await self.push_snapshot(picnic=True, wait=Deadline(PICNIC_LIMIT_S, self._wait).wait)
        except Exception as exc:
            log.warning("refresh: snapshot push failed: %s", _describe(exc))
            raise CommandError("snapshot_failed") from None
        return {}

    # ── Snapshots ──

    def _picnic_fetch_due(self, gap_s: float) -> bool:
        return self._last_picnic_fetch is None or self._clock() - self._last_picnic_fetch >= gap_s

    @property
    def _cart_outdated(self) -> bool:
        """Whether somebody has changed the cart since the one the apps have was read: the
        page, a card, the planner, the restock or a command whose answer got lost. The next
        live read is then due as soon as PICNIC_FETCH_MIN_GAP_S allows, not only in half an hour."""
        return self._cart_seen != plan_ops.cart_generation()

    def _picnic_push_due(self) -> bool:
        """Whether the snapshot loop should read cart and orders."""
        gap_s = PICNIC_FETCH_MIN_GAP_S if self._cart_outdated else PICNIC_PUSH_EVERY_S
        return self._picnic_enabled and self._picnic_fetch_due(gap_s)

    async def _refresh_picnic(self, wait: SlotWait | None) -> None:
        """Cart and orders for the next snapshot."""
        blocks = self._blocks
        self._reading_picnic = True
        try:
            self._pending_picnic.update(await self._fetch_picnic(wait))
        except NoSlot:
            self._read_again_soon(blocks)
        finally:
            self._reading_picnic = False

    def _read_again_soon(self, blocks: int) -> None:
        """The snapshot loop is to make up for a read, unless Picnic has blocked a cart
        job since there were `blocks`."""
        if self._blocks == blocks:
            self._cart_seen = None

    async def _fetch_picnic(self, wait: SlotWait | None) -> dict[str, Any]:
        """Cart and open orders, live: with `wait` in one turn, or NoSlot, else one
        after the other, as nobody waits for them."""
        client = self._picnic(wait)
        if wait is None:
            return await self._read_picnic(client)
        async with one_turn(client, "snapshot") as picnic:
            if not self._picnic_fetch_due(PICNIC_FETCH_MIN_GAP_S):
                return {}  # Picnic has blocked a cart job during the wait
            return await self._read_picnic(while_wanted(picnic, wait))

    async def _read_picnic(self, client: PicnicClientProtocol) -> dict[str, Any]:
        """Empty when Picnic isn't logged in or the cart is unreadable (then
        orders aren't tried either). Without the cart when somebody has changed it
        since: a command has read it back and may have pushed it already, and
        nothing older may follow. Without the orders when nobody waits any more."""
        blocks = self._blocks
        self._last_picnic_fetch = self._clock()
        try:
            async with one_turn(client, "get_cart") as picnic:
                # As of its turn: what somebody changes during the wait is in the cart.
                # Also when the read fails, it is not repeated before the next regular
                # one: Picnic may be blocking.
                self._cart_seen = plan_ops.cart_generation()
                read = await ass3_picnic.read_cart(picnic)
        except NoSlot:
            raise
        except (PicnicNotConfigured, PicnicReauthRequired):
            return {}
        except Exception:
            log.warning("Picnic cart for the ass3 snapshot unreadable", exc_info=True)
            return {}
        state: dict[str, Any] = {}
        try:
            state["orders"] = await orders_payload(client)
        except NoSlot:
            self._read_again_soon(blocks)
        except Exception:
            log.warning("Picnic orders for the ass3 snapshot unreadable", exc_info=True)
        if plan_ops.cart_generation() == read.generation:
            state["cart"] = read.cart
        else:
            self._read_again_soon(blocks)
        return state

    async def push_snapshot(self, *, picnic: bool = False, wait: SlotWait | None = None) -> None:
        """Push what build_snapshot has; with picnic=True also cart and open
        orders read live, unless the last live read is under a minute old or
        still going on: its own push brings them. `wait`: for their slots."""
        # Not in the lock: the read may wait long for its slots, and the push after a
        # command, which holds up the next ones, would wait for it.
        if (picnic and self._picnic_enabled and not self._reading_picnic
                and self._picnic_fetch_due(PICNIC_FETCH_MIN_GAP_S)):
            await self._refresh_picnic(wait)
        async with self._push_lock:
            async with self._sessions() as db:
                payload = await build_snapshot(
                    db, today=self._today(), groomer_enabled=self._groomer_enabled
                )
            sent = dict(self._pending_picnic)
            payload.update(sent)
            await self._request("POST", "/snapshot", json=payload)
            for key, value in sent.items():
                # A cart command may have replaced it while this was in flight.
                if self._pending_picnic.get(key) is value:
                    del self._pending_picnic[key]

    async def _push_quietly(self, *, picnic: bool, wait: SlotWait | None = None) -> None:
        """Push after a command or a cart job: a failure is logged, never raised; what
        wasn't delivered goes with the snapshot loop's next push."""
        try:
            await self.push_snapshot(picnic=picnic, wait=wait)
        except Exception as exc:
            self._snapshot_failures.failed(exc)
        else:
            self._snapshot_failures.succeeded()

    async def _fingerprint(self) -> tuple[Any, ...]:
        """Changes whenever the inventory, its places, the rules, the cat feedings,
        the cat foods, the next days' meals or what the groomer asks do, and at midnight."""
        since = cat_feed_since()
        async with self._sessions() as db:
            row = (
                await db.execute(
                    select(
                        func.count(InventoryItem.id),
                        func.max(InventoryItem.updated_date),
                        func.sum(InventoryItem.quantity),
                        select(func.count()).select_from(TrackedProduct).scalar_subquery(),
                        select(func.max(TrackedProduct.updated_at)).scalar_subquery(),
                        # Feedings: a new one raises count and id, an undone one lowers the count.
                        select(func.count()).select_from(CatFeeding).where(CatFeeding.fed_at >= since).scalar_subquery(),
                        select(func.max(CatFeeding.id)).scalar_subquery(),
                    )
                )
            ).one()
            # The page removes or adds a place without touching a row of the inventory.
            places = (
                await db.execute(select(StorageLocation.id, StorageLocation.name).order_by(StorageLocation.id))
            ).all()
            foods = (await db.execute(select(CatFood.id, CatFood.name, CatFood.unit, CatFood.amounts).order_by(CatFood.id))).all()
            meals = await ass3_essen.meals_fingerprint(
                db, self._today(), groomer_enabled=self._groomer_enabled
            )
            asked = await open_count(db)
        return (*row, tuple(tuple(p) for p in places), tuple(tuple(f) for f in foods), meals, asked)

    async def _snapshot_loop(self) -> None:
        last_fingerprint: tuple[Any, ...] | None = None
        last_push: float | None = None
        while True:
            try:
                fingerprint = await self._fingerprint()
                picnic_due = self._picnic_push_due()
                if (
                    fingerprint != last_fingerprint
                    or last_push is None
                    or self._clock() - last_push >= INVENTORY_PUSH_MAX_AGE_S
                    or picnic_due
                    or self._pending_picnic
                ):
                    await self.push_snapshot(picnic=picnic_due)
                    last_fingerprint, last_push = fingerprint, self._clock()
            except Exception as exc:
                await asyncio.sleep(self._snapshot_failures.failed(exc))
                continue
            self._snapshot_failures.succeeded()
            await asyncio.sleep(FINGERPRINT_EVERY_S)


def ensure_log_output() -> None:
    """The add-on configures no handler for app loggers (only uvicorn's), so
    give this one its own; every command then shows in the add-on log. Needed
    with the link off, too: the page's restock queue logs below this logger."""
    if not log.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.INFO)
        log.propagate = False


def start_ass3_link(settings: Settings) -> asyncio.Task[None] | None:
    """Start the link as a background task, or None when it is off."""
    if not is_enabled(settings):
        return None
    log.info("link to %s on", settings.ass3_url.strip())
    return asyncio.create_task(Ass3Link(settings).run(), name="ass3_link")
