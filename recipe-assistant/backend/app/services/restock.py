"""Auto-restock service: keeps tracked products topped up in the Picnic cart.

Two ways in:
- app.services.restock_queue tops up the rule of one barcode, with `shortage`
  and `add_missing`: in the background, after something was taken out, a backup
  was read in or a rule was made or changed.
- reconcile_all re-checks every rule (periodically, and on demand), which
  catches what a decrement never triggers: rules whose product is scanned
  under another EAN than the rule's, adds Picnic refused, rules created or
  linked while already below their minimum.

A rule's stock is the sum over every inventory row of its Picnic product
(see app.services.picnic.ean_links), not just the row of the rule's barcode.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from rapidfuzz import fuzz
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.inventory import InventoryItem
from app.models.log import InventoryLog
from app.models.picnic import PicnicDeliveryImport
from app.models.tracked_product import TrackedProduct
from app.services.picnic.cart import _parse_cart_quantities
from app.services.picnic.client import PicnicClientProtocol, is_about_the_product
from app.services.picnic.ean_links import (
    link_ean,
    linked_quantity,
    rule_for_barcode,
    stored_picnic_id,
    unresolved_inventory,
)
from app.services.picnic.import_flow import _flatten_delivery_items, _parse_delivery_time
from app.services.picnic.matching import normalize_name
from app.services.picnic.pacing import one_turn

log = logging.getLogger("restock")

# Reading the cart and adding the deficit must not interleave between a
# decrement and a reconcile run, or both add the same deficit. One uvicorn
# worker, so process-local locks are enough. Whoever has it waits for slots of
# the Picnic pacer, so nobody may wait for it in a slot; the locks in the
# database are taken after both, see ean_links.pair_ean.
restock_lock = asyncio.Lock()
# One reconcile at a time (scheduler vs. "Jetzt prüfen"): two would ask Picnic
# about the same EANs, and a burst of lookups gets the account blocked. The
# links need no lock from here: whoever writes one, takes its row with
# ean_links.link_for_update.
reconcile_lock = asyncio.Lock()

# A delivered order stays "on its way" until it is booked into the
# inventory. Deliveries are scanned in shortly after arrival rather than
# imported, so an import record can't be the signal; a day is.
JUST_DELIVERED = timedelta(hours=24)

# A still-unlinked inventory row whose name scores this high against a rule
# probably is that product; topping the rule up without it would overshoot.
# Real pairs scored 92-100 on live data, unrelated products <= 54.
LIKELY_SAME_PRODUCT = 85


@dataclass(frozen=True)
class RestockResult:
    barcode: str
    added_quantity: int


@dataclass
class ReconcileSummary:
    checked: int = 0
    resolved: int = 0
    added: list[tuple[str, int]] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    #: Rules left alone this run because a row that looks like their product
    #: is not linked yet.
    skipped: list[str] = field(default_factory=list)


async def _incoming(db: AsyncSession, client: PicnicClientProtocol) -> dict[str, int]:
    """Quantities on their way home, by picnic_id: open deliveries plus those
    delivered within JUST_DELIVERED and not imported. Raises if any of them
    can't be read -- an undercount here means a duplicate order."""
    imported = set((await db.execute(select(PicnicDeliveryImport.delivery_id))).scalars())
    cutoff = datetime.now(UTC) - JUST_DELIVERED
    incoming: dict[str, int] = defaultdict(int)
    for summary in await client.get_deliveries():
        status = (summary.get("status") or "").upper()
        delivery_id = summary.get("delivery_id") or summary.get("id")
        if status == "CANCELLED" or not delivery_id:
            continue
        if status == "COMPLETED":
            delivered_at = _parse_delivery_time(summary)
            if delivered_at is not None and delivered_at.tzinfo is None:
                delivered_at = delivered_at.replace(tzinfo=UTC)
            if delivery_id in imported or delivered_at is None or delivered_at < cutoff:
                continue
        detail = await client.get_delivery(delivery_id)
        for item in _flatten_delivery_items(detail):
            incoming[item["picnic_id"]] += item["quantity"]
    return dict(incoming)


async def _cart_and_incoming(
    db: AsyncSession, client: PicnicClientProtocol
) -> tuple[dict[str, int], dict[str, int]]:
    """Quantities already in the cart and already on the way, by picnic_id."""
    cart = _parse_cart_quantities(await client.get_cart())
    return cart, await _incoming(db, client)


async def _add_to_cart(client: PicnicClientProtocol, picnic_id: str, count: int) -> None:
    """Add to the cart; nobody may reckon with the cart they read before."""
    from app.services import plan_ops  # it imports this module

    with plan_ops.changing_cart():
        await client.add_product(picnic_id, count=count)


def _log_restock(db: AsyncSession, rule: TrackedProduct, current: int, delta: int) -> None:
    # Logged under the rule's barcode: the dashboard prices restocks by
    # joining log.barcode to TrackedProduct.barcode.
    # quantity_after is the stock at the time; a restock doesn't change it.
    db.add(
        InventoryLog(
            barcode=rule.barcode,
            action="restock_auto",
            details=f"qty→{current}, cart delta={delta}",
            name=rule.name,
            quantity_after=current,
        )
    )


async def shortage(db: AsyncSession, barcode: str) -> tuple[TrackedProduct, int] | None:
    """The rule of `barcode` and its stock, when that is below the rule's minimum.
    Both as they are by now, whatever the session knows from before; plain reads."""
    rule = await rule_for_barcode(db, barcode)
    if rule is not None:
        rule = await db.get(TrackedProduct, rule.barcode, populate_existing=True)
    if rule is None:
        return None
    # A pack counts by its own barcode as well: its link may not be stored yet.
    own = await db.scalar(select(InventoryItem.quantity).where(InventoryItem.barcode == barcode)) or 0
    current = own + await linked_quantity(db, rule, exclude_barcode=barcode)
    return (rule, current) if current < rule.min_quantity else None


class CartUnreadable(Exception):
    """The cart or what's on its way can't be read, so nothing was added."""


class _AtPicnic:
    """What the household has at Picnic already: the cart and what is on its way."""

    def __init__(self) -> None:
        self._cart: dict[str, int] = {}
        self._incoming: dict[str, int] = {}
        #: plan_ops.cart_generation() of this cart: with another one, somebody has changed it.
        self._generation = -1

    async def read(self, db: AsyncSession, client: PicnicClientProtocol) -> None:
        from app.services import plan_ops  # it imports this module

        generation = plan_ops.cart_generation()
        self._cart, self._incoming = await _cart_and_incoming(db, client)
        self._generation = generation

    async def read_if_changed(self, db: AsyncSession, client: PicnicClientProtocol) -> None:
        """The deliveries as well: an order takes from the one to the other."""
        from app.services import plan_ops

        if self._generation != plan_ops.cart_generation():
            try:
                await self.read(db, client)
            except Exception as exc:
                raise CartUnreadable("cart or deliveries unreadable") from exc

    def missing(self, rule: TrackedProduct, current: int) -> int:
        """Packs to buy for `rule` with `current` in stock; 0 or less: none."""
        there = self._cart.get(rule.picnic_id, 0) + self._incoming.get(rule.picnic_id, 0)
        return rule.target_quantity - current - there

    async def add(self, client: PicnicClientProtocol, picnic_id: str, count: int) -> None:
        try:
            await _add_to_cart(client, picnic_id, count)
            self._cart[picnic_id] = self._cart.get(picnic_id, 0) + count
        finally:
            self._generation += 1  # that was this add, which is counted


async def _buy_missing(
    db: AsyncSession, barcode: str, client: PicnicClientProtocol, there: _AtPicnic
) -> tuple[TrackedProduct, int, int] | None:
    """Add what the rule of `barcode` is short of: the rule, its stock and how much
    was bought, or None when nothing is missing any more.

    That is reckoned once there is a slot for the add. It may take minutes to get
    one, and what somebody has deleted, lowered, scanned in or put into the cart
    meanwhile must not be bought. The caller has reckoned before as well: a slot in
    which nothing is asked would hold up everybody else for nothing.

    Raises CartUnreadable, or what the add raised.
    """
    async with one_turn(client, "top_up") as picnic:
        await there.read_if_changed(db, picnic)
        short = await shortage(db, barcode)
        if short is None or (delta := there.missing(*short)) <= 0:
            return None
        rule, current = short
        await there.add(picnic, rule.picnic_id, delta)
    return rule, current, delta


async def add_missing(
    db: AsyncSession, barcode: str, client: PicnicClientProtocol | None
) -> RestockResult | None:
    """Top up the rule of `barcode`, if its stock is short.

    Raises CartUnreadable, or what the add raised; is_about_the_product says
    whether the next rule may be tried. Awaits nothing before restock_lock.
    """
    if client is None:
        log.warning("Cannot restock %s: no client", barcode)
        return None

    async with restock_lock:
        there = _AtPicnic()
        try:
            await there.read(db, client)
        except Exception as exc:
            raise CartUnreadable("cart or deliveries unreadable") from exc
        short = await shortage(db, barcode)
        if short is None or there.missing(*short) <= 0:
            log.info("Restock skip %s: enough at home, in the cart or on order", barcode)
            return None
        bought = await _buy_missing(db, barcode, client, there)
        if bought is None:
            log.info("Restock skip %s: not missing any more", barcode)
            return None

    rule, current, delta = bought
    _log_restock(db, rule, current, delta)
    log.info("Restock %s: added %d to Picnic cart (%d in stock)", barcode, delta, current)
    return RestockResult(barcode=barcode, added_quantity=delta)


def _likeness(name: str, rule_name: str) -> float:
    return fuzz.token_set_ratio(normalize_name(name), normalize_name(rule_name))


async def _link_inventory(
    db: AsyncSession,
    client: PicnicClientProtocol,
    rule_names: list[str],
    *,
    lookup_limit: int,
    lookup_delay_s: float,
) -> int:
    """Link unlinked inventory EANs; returns how many map to a Picnic product.

    A GTIN lookup costs Picnic requests and a few hundred in a row got the
    account briefly blocked (2026-10-03), so live lookups are spaced, capped
    per run and stop at the first failure. Rows whose name resembles a
    tracked product go first. Each link is committed on its own, so a later
    failure in the run doesn't lose it.
    """
    def best_likeness(name: str) -> float:
        return max((_likeness(name, rule_name) for rule_name in rule_names), default=0.0)

    pending = sorted(await unresolved_inventory(db), key=lambda row: -best_likeness(row[1]))
    linked = lookups = 0
    lookups_stopped = False
    for ean, _name in pending:
        known, _ = await stored_picnic_id(db, ean)
        if not known:
            if lookups_stopped or lookups >= lookup_limit:
                continue  # catalog-known rows further down cost nothing
            lookups += 1
        try:
            picnic_id = await link_ean(db, client, ean)
        except Exception:
            log.warning("GTIN lookup for %s failed, no more lookups this run", ean, exc_info=True)
            await db.rollback()  # storing the answer may be what failed; the links before are committed
            lookups_stopped = True
            continue
        await db.commit()
        if picnic_id is not None:
            linked += 1
        if not known and lookup_delay_s:
            await asyncio.sleep(lookup_delay_s)
    return linked


def _likely_unlinked(rule_name: str, unlinked: list[tuple[str, str]]) -> bool:
    return any(_likeness(name, rule_name) >= LIKELY_SAME_PRODUCT for _ean, name in unlinked)


async def reconcile_all(
    db: AsyncSession,
    client: PicnicClientProtocol,
    *,
    lookup_limit: int = 100,
    lookup_delay_s: float = 1.0,
) -> ReconcileSummary:
    """Link unlinked inventory EANs, then top up every rule below its minimum.

    Commits each new EAN link and each top-up as it goes: no change may wait
    in an open transaction for the next request's turn at Picnic. Raises if the
    cart or the deliveries can't be read -- nothing is added blind. A refused
    add is reported in `failed` and not logged as a restock; a rule with a
    likely-unlinked row is `skipped`. When Picnic can't be reached any more,
    blocks or wants a login, the rules after that one are not tried: those
    below their minimum are `failed` as well.
    """
    async with reconcile_lock:
        summary = ReconcileSummary()
        rules = (await db.execute(
            select(TrackedProduct.barcode, TrackedProduct.name).order_by(TrackedProduct.created_at)
        )).all()
        summary.checked = len(rules)
        if not rules:
            return summary  # nothing to restock, don't spend lookups
        summary.resolved = await _link_inventory(
            db, client, [name for _, name in rules], lookup_limit=lookup_limit, lookup_delay_s=lookup_delay_s
        )

        unlinked = await unresolved_inventory(db)
        async with restock_lock:
            there = _AtPicnic()
            await there.read(db, client)
            gone = False
            for barcode, _ in rules:
                short = await shortage(db, barcode)
                if short is None:
                    continue
                name = short[0].name
                if _likely_unlinked(name, unlinked):
                    summary.skipped.append(name)
                    continue
                if there.missing(*short) <= 0:
                    continue
                if gone:
                    summary.failed.append(name)
                    continue
                try:
                    bought = await _buy_missing(db, barcode, client, there)
                except Exception as exc:
                    log.exception("Reconcile: failed to top up %s", barcode)
                    summary.failed.append(name)
                    # After no answer or a block don't keep knocking: that prolongs
                    # the block, and each try may hold the lock for half a minute.
                    gone = not is_about_the_product(exc)
                    continue
                if bought is None:
                    continue
                rule, current, delta = bought
                _log_restock(db, rule, current, delta)
                await db.commit()  # the next one waits for its turn at Picnic
                summary.added.append((rule.name, delta))

    log.info(
        "Reconcile: %d rules, %d EANs linked, added %s, failed %s, skipped %s",
        summary.checked, summary.resolved, summary.added, summary.failed, summary.skipped,
    )
    return summary
