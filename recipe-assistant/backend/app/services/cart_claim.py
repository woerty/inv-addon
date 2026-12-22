"""Who has the Picnic cart to themselves right now: one fill, one top-up or one checkout.

A fill puts a whole list into the cart, line by line, over seconds or minutes:
the ass3 link's cart job, "In den Picnic-Korb" on the planner page, the
assistant's cart cards, and whoever else works through a list. Two at the same
time would buy the same need twice, and a checkout in between would order half
of it and leave the rest to a new cart. So each of them claims the cart first
and releases it at the end, however that end comes about:

    with claim_cart("fill"):  # CartBusy: somebody else has it
        ...

A fill in a background task keeps its claim until the task is done (one that is
cancelled before its first step never gets to a `finally`):

    claim = claim_cart("fill")
    task = asyncio.create_task(...)
    task.add_done_callback(lambda _: claim.release())

Nobody waits for a claim: whoever comes second is told to try again. Asking and
claiming is one step without an await, so nobody slips in between.

The claim does not say that the list is still right: another fill may have been
through just before. A fill asks that as well, once it has the claim: see
plan_ops.recheck_old_cart and plan_ops.require_known_cart.

Changes of a single product (the cart page, the link's cart commands, the
reconcile's top-ups) need no claim, but the link's keep off a cart that is being
filled or ordered (is_filled_or_ordered). The top-ups after a scan-out take one
each, because they can wait: see app.services.restock_queue. So does the link's
cart_clear, which is about the whole cart. A claim is kept in memory, like the work
it stands for: a restart ends both.
"""

from __future__ import annotations

from typing import Literal, Self

Use = Literal["fill", "top_up", "checkout"]


class CartConflict(Exception):
    """The cart can't be filled or ordered just now. str() is the sentence for
    the page, which gets it as a 409 (app.main)."""


class CartBusy(CartConflict):
    """Somebody else is filling the cart or ordering it; nothing was sent."""


#: For the page, the apps and the assistant's cards.
BEING_FILLED = "Gerade wird der Korb gefüllt – gleich noch einmal."
_BUSY: dict[Use, str] = {
    "fill": BEING_FILLED,
    "top_up": BEING_FILLED,
    "checkout": "Gerade wird bestellt – gleich noch einmal.",
}


class CartClaim:
    def __init__(self, use: Use) -> None:
        self.use = use

    def release(self) -> None:
        """Let go of the cart; harmless when that has happened already."""
        global _held
        if _held is self:
            _held = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.release()


_held: CartClaim | None = None


def claim_cart(use: Use) -> CartClaim:
    """Take the cart for `use`; CartBusy when it is taken."""
    global _held
    if _held is not None:
        raise CartBusy(_BUSY[_held.use])
    _held = CartClaim(use)
    return _held


def is_filled_or_ordered() -> bool:
    """Whether somebody works through a list or orders just now. A top-up of one product is
    neither: whoever wants to change another waits for restock.restock_lock."""
    return _held is not None and _held.use != "top_up"
