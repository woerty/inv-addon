"""Changing the week plan, and reading Picnic's cart and orders for its need.

Shared by the planner page (app.routers.planner) and the ass3 link, so both
apply the same rules, also for when a shopping list may go into the cart. The
caller owns the transaction: nothing here commits.
After an error it must not commit either; an entry may be half changed. Waking
the groomer is also the caller's, after its commit: the return values say when.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.meal_plan import Dish, MealPlanEntry
from app.schemas.planner import EntryIn, EntryUpdate
from app.services import meal_plan
from app.services.cart_claim import CartConflict
from app.services.groomer.entries import drop_suggestions, release_dish
from app.services.meal_plan import PlanError
from app.services.picnic.client import (
    PicnicAPIError,
    PicnicClientProtocol,
    PicnicNotConfigured,
    PicnicReauthRequired,
)
from app.services.restock import _cart_and_incoming

log = logging.getLogger("planner.ops")

#: How long cart and open orders are reused between need calculations.
LIVE_MAX_AGE = 60.0
#: How long a list counted with them may go into the cart without another look.
LIST_MAX_AGE = 120.0

#: Cart and open orders as the last need was counted with: when they were read,
#: and what was in them. None: that need, if any, no longer fits the cart.
_live: tuple[float, dict[str, int], dict[str, int]] | None = None
#: Why there is no `_live`: the cart has changed since, or (False) it was not
#: read: not since the start, or the last need had to do without.
_changed_since = False
#: Counts the forget_live_cart() calls: a read tells by it that the cart changed under it.
_live_generation = 0
#: How many changes of the cart have begun and not ended yet (changing_cart).
_changing = 0


class CartChanged(CartConflict):
    """The cart has changed since the last need was counted."""

    def __init__(self) -> None:
        super().__init__("Der Korb hat sich inzwischen geändert – bitte die Liste neu ansehen.")


class CartUnread(CartConflict):
    """Nobody knows what is in the cart: the last need was counted without it."""

    def __init__(self) -> None:
        super().__init__("Der Korb ließ sich nicht lesen – bitte die Liste neu laden.")


class NotFound(LookupError):
    """What a request refers to is not there: an "entry" or a "dish"."""

    def __init__(self, what: str) -> None:
        super().__init__(what)
        self.what = what


# --- Entries ---


async def create_entry(db: AsyncSession, body: EntryIn) -> MealPlanEntry:
    """Add an entry at the end of its cell. Without a dish it is one for the groomer."""
    dish = None
    if body.dish_id is not None:
        dish = await db.get(Dish, body.dish_id)
        if dish is None:
            raise NotFound("dish")
    persons = await meal_plan.resolve_persons(db, body.person_ids)
    entry = MealPlanEntry(
        dish_id=dish.id if dish else None,
        title=(body.title or "").strip() or (dish.name if dish else ""),
        note=body.note.strip(),
        servings=body.servings,
    )
    entry.persons = persons
    db.add(entry)
    await meal_plan.place_entry(db, entry, body.day, body.slot)
    await db.flush()
    return entry


async def update_entry(db: AsyncSession, entry: MealPlanEntry, body: EntryUpdate) -> bool:
    """Change the fields sent; True when that reopened the entry for the groomer.

    Only a new title does, on an entry without a dish or with one the groomer
    gave it: that dish was for the old title and is taken back. A dish a person
    chose stays. The title the entry already has is not a new one: the apps
    send it along with every change.
    """
    sent = body.model_fields_set
    reopened = False
    if "title" in sent:
        title = (body.title or "").strip()
        if not title:
            raise PlanError("Der Titel darf nicht leer sein.")
        if title != entry.title and (entry.dish_id is None or await release_dish(db, entry)):
            # A new question for the groomer; what it found or suggested for the old one is void.
            entry.groomed_at = None
            reopened = True
            await drop_suggestions(db, entry.id)
        entry.title = title
    if "note" in sent:
        entry.note = (body.note or "").strip()
    if "servings" in sent:
        entry.servings = body.servings
    if "person_ids" in sent:
        entry.persons = await meal_plan.resolve_persons(db, body.person_ids)
    if sent & {"day", "slot", "index"}:
        day, slot = body.day or entry.day, body.slot or entry.slot
        moved = (day, slot) != (entry.day, entry.slot)
        if moved or body.index is not None:
            await meal_plan.place_entry(db, entry, day, slot, body.index)
    await db.flush()
    return reopened


async def copy_entry(
    db: AsyncSession, source: MealPlanEntry, day: date, slot: str
) -> MealPlanEntry:
    """Add a copy at the end of the cell. What the groomer has looked at, it
    need not look at again: only a copy with neither dish nor groomed_at is
    one for it."""
    entry = MealPlanEntry(
        dish_id=source.dish_id,
        title=source.title,
        note=source.note,
        servings=source.servings,
        proposed=source.proposed,
        groomed_at=source.groomed_at,
    )
    entry.persons = list(source.persons)
    db.add(entry)
    await meal_plan.place_entry(db, entry, day, slot)
    await db.flush()
    return entry


async def delete_entry(db: AsyncSession, entry: MealPlanEntry) -> None:
    await drop_suggestions(db, entry.id)
    await db.delete(entry)
    await meal_plan.cleanup_drafts(db)
    await db.flush()


async def set_proposals(
    db: AsyncSession, start: date, end: date, ids: list[int] | None, *, accept: bool
) -> int:
    """Accept or discard the proposals from `start` to `end`; returns how many.

    `ids` picks some of them: None means all, an empty list none.
    """
    entries = [e for e in await meal_plan.load_range(db, start, end) if e.proposed]
    if ids is not None:
        wanted = set(ids)
        entries = [e for e in entries if e.id in wanted]
    for entry in entries:
        if accept:
            entry.proposed = False
            if entry.dish is not None:
                entry.dish.draft = False  # the dish is the household's now
        else:
            await db.delete(entry)
    if not accept:
        await meal_plan.cleanup_drafts(db)
    await db.flush()
    return len(entries)


# --- Cart and open orders ---


def _live_age() -> float:
    assert _live is not None
    return time.monotonic() - _live[0]


def live_cart_fresh() -> bool:
    """Whether cart_and_orders, given `enabled` and a client, answers from the
    cache, without asking Picnic."""
    return _live is not None and _live_age() < LIVE_MAX_AGE


def forget_live_cart() -> None:
    """Drop the cached cart, after something changed it (and between tests).
    A read under way won't be cached either. Nor does the assistant go on with
    a cart it read before (see cart_generation)."""
    global _live, _changed_since, _live_generation
    if _live is not None:
        _live, _changed_since = None, True
    _live_generation += 1


@contextmanager
def changing_cart() -> Iterator[None]:
    """Around each request that changes the cart; around every line of a list, not once
    around the list. After an error too: Picnic may have done it all the same. Nor
    is a need counted meanwhile with the cart from before: its read waits its turn."""
    global _changing, _live, _changed_since
    _changing += 1
    if _live is not None:  # no other generation: nothing has changed yet
        _live, _changed_since = None, True
    try:
        yield
    finally:
        _changing -= 1
        forget_live_cart()


def cart_is_changing() -> bool:
    """Whether a change is on its way to Picnic, or waits for its turn: nobody knows
    when it happens, so what was read before may be out of date already."""
    return _changing > 0


def cart_generation() -> int:
    """Another number after every change of the cart that the add-on knows of. What
    was read under an earlier one may be out of date. One still on its way shows only
    in cart_is_changing."""
    return _live_generation


def cart_not_read() -> None:
    """A need goes out that was counted without the cart: no list may go into
    the cart until one has been counted with it."""
    global _live, _changed_since
    _live, _changed_since = None, False


def _without_cart(reason: str) -> tuple[dict[str, int], dict[str, int], str]:
    cart_not_read()
    return {}, {}, reason


async def cart_and_orders(
    db: AsyncSession, client: PicnicClientProtocol | None, *, enabled: bool, fresh: bool = False
) -> tuple[dict[str, int], dict[str, int], str | None]:
    """Cart and incoming quantities by picnic_id, plus why they are missing.

    A failure is not an error for the caller: the need is still worth showing,
    only without what is already ordered. `enabled`: Picnic is set up at all;
    `client` None: it is, but nobody is logged in. `fresh`: ask Picnic also
    when the last answer is young enough.

    When the cart changes during the read, the answer may be from before that.
    """
    global _live, _changed_since
    if not enabled:
        return _without_cart("Picnic ist nicht eingerichtet.")
    if client is None:
        return _without_cart("Picnic-Anmeldung fehlt oder ist abgelaufen.")
    if _live is not None and live_cart_fresh() and not fresh:
        return _live[1], _live[2], None
    generation = _live_generation
    try:
        cart, incoming = await _cart_and_incoming(db, client)
    except (PicnicNotConfigured, PicnicReauthRequired):
        return _without_cart("Picnic-Anmeldung fehlt oder ist abgelaufen.")
    except PicnicAPIError as exc:
        return _without_cart(f"Picnic hat die Anfrage abgelehnt: {exc.message or exc.code}")
    except Exception:  # noqa: BLE001 - any Picnic failure degrades, never breaks, the need
        log.exception("reading cart and orders for the planner failed")
        return _without_cart("Korb und offene Bestellungen konnten nicht gelesen werden.")
    if generation == _live_generation:
        _live = (time.monotonic(), cart, incoming)
    else:  # also when a later read has the change: this answer goes out without it
        _live, _changed_since = None, True
    return cart, incoming, None


def list_is_old() -> bool:
    """Whether the need was counted so long ago that recheck_old_cart asks Picnic."""
    return _live is not None and _live_age() > LIST_MAX_AGE


async def recheck_old_cart(db: AsyncSession, client: PicnicClientProtocol | None) -> None:
    """Before a fill: when the need was counted more than LIST_MAX_AGE ago,
    read cart and orders once more. The household may have used Picnic's own
    app since, and only if nothing is different does the list still hold.

    The verdict is require_known_cart()'s.
    """
    if not list_is_old():
        return
    counted_with = _live[1:]
    cart, incoming, problem = await cart_and_orders(db, client, enabled=True)
    if problem is None and (cart, incoming) != counted_with:
        forget_live_cart()


def require_known_cart() -> None:
    """Raise unless the last need was counted with the cart as it is now.

    A list from before the last change would buy again what is in the cart
    already, and so would one counted without the cart. The list doesn't say
    which need it comes from, so the last one stands for it: whoever fills the
    cart reads the need right before.

    Goes with cart_claim.claim_cart and recheck_old_cart, after both and with
    nothing awaited between here and the start of the fill.
    """
    if _live is None:
        raise CartChanged if _changed_since else CartUnread
    if cart_is_changing():
        raise CartChanged  # the list doesn't know of that yet
    if _live_age() > LIST_MAX_AGE:
        raise CartChanged  # for all anyone knows: nobody has looked
