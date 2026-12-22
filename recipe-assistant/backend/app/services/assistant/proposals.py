"""The assistant's proposals: its only way to change anything.

A propose_* tool checks what Claude suggests line by line and stores what is
left as a card (AssistantProposal). Names, prices, units and the quantities
now come from the database, never from Claude; what does not fit is rejected
with a sentence Claude can pass on. Nothing else changes.

When a person taps the card, apply_proposal carries out its stored payload and
nothing but it. What has changed since fails its own line; the others are done.
A plan, stock or rule card is claimed, carried out and marked in ONE short
transaction, so it is done or it still waits, whatever happens in between. A
cart card is only claimed here; the cart job (cart_fill) does the rest.

Carrying out a card never asks Picnic. When a stock or rule card leaves too
little of a product, the restock queue of page and scanner fills the cart, in
the background: its barcodes are noted there after the commit. What the queue
does not get done, or never hears of because the add-on died right after the
commit, the next reconcile run makes up for (app.services.restock_schedule).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, or_, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.assistant import AssistantProposal
from app.models.inventory import InventoryItem
from app.models.meal_plan import Dish
from app.models.picnic import PicnicProduct
from app.models.tracked_product import TrackedProduct
from app.schemas.planner import EntryIn
from app.services import plan_ops
from app.services.assistant.args import (
    PlanEntryIn,
    ProposeCartArgs,
    ProposePlanArgs,
    ProposeRuleArgs,
    ProposeStockArgs,
)
from app.services.assistant.cart_fill import being_started, end_orphaned_fills
from app.services.assistant.context import ToolContext, ToolError, utc_now, whole
from app.services.assistant.limits import (
    MAX_CARD_SUMMARY,
    MAX_CARD_TITLE,
    MAX_CART_LINES,
    MAX_ENTRY_NOTE,
    MAX_ENTRY_TITLE,
    MAX_LINE_COUNT,
    MAX_PLAN_ENTRIES,
    MAX_REASON,
    MAX_STOCK_CHANGES,
    MAX_STOCK_QUANTITY,
    PLAN_DAYS_AHEAD,
    PROPOSAL_TTL,
    ROW_LOCK_WAIT_S,
)
from app.services.assistant.picnic_archive import aware
from app.services.assistant.picnic_reads import (
    get_assistant_picnic,
    is_available,
    is_picnic_error,
    picnic_error_text,
)
from app.services.groomer import runner
from app.services.inventory_ops import apply_decrement, items_for_update, log_action
from app.services.meal_plan import UnknownPerson, counted_picnic_id, resolve_persons
from app.services.picnic.cart import _parse_cart_quantities
from app.services.picnic.client import PicnicNotConfigured
from app.services.picnic.ean_links import linked_barcodes, linked_quantity, rule_for_barcode
from app.services.restock_queue import get_api_queue
from app.services.tracked_products import (
    RuleExists,
    add_rule,
    change_rule,
    is_synthetic_barcode,
    make_synthetic_barcode,
    rule_for_update,
)

logger = logging.getLogger("assistant.proposals")

_BERLIN = ZoneInfo("Europe/Berlin")

#: What Claude is told after every proposal.
HINT = "Nichts ist passiert. Die Karte zeigt den Vorschlag; erst ein Tippen führt ihn aus."
#: Portions of a plan entry, as schemas.planner.EntryIn takes them.
MIN_SERVINGS, MAX_SERVINGS = 1, 50

RULE_CHANGED = "Regel hat sich inzwischen geändert."

#: The largest number an Integer column holds.
_MAX_INT = 2**31 - 1
#: What no text may have in it: control characters except tab and line breaks,
#: and halves of surrogate pairs. Postgres refuses NUL and those halves.
_UNUSABLE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]")


class ProposalConflict(Exception):
    """The card cannot be carried out now: somebody was faster, or is just
    changing the same rows (then it still waits). The text is for the person."""


class ProposalGone(Exception):
    """The card has expired or does not exist; the text is for the person."""


def _local_day(at: datetime) -> date:
    return aware(at).astimezone(_BERLIN).date()


# --- The card ---


def card(p: AssistantProposal) -> dict:
    """What the page shows of a proposal: {id, kind, status, payload, result, button}."""
    payload = p.payload
    if p.kind == "stock":
        # A used-up row can stand below 0; the payload keeps that for the comparison.
        payload = {**payload, "changes": [
            {**change, "quantity_before": _shown(change["quantity_before"])}
            for change in payload["changes"]
        ]}
    return {
        "id": p.id, "kind": p.kind, "status": p.status, "payload": payload, "result": p.result,
        "button": _button(p),
    }


def _button(p: AssistantProposal) -> str:
    if p.kind == "rule":
        return "Regel ändern" if p.payload["before"] else "Regel anlegen"
    return {"cart": "In den Warenkorb", "plan": "In den Plan", "stock": "Bestand ändern"}[p.kind]


def _shown(quantity: int) -> int:
    return max(0, quantity)


# --- What Claude writes ---


def _short(written: str, limit: int = 60) -> str:
    """The text without what is unusable, cut to `limit`."""
    written = _UNUSABLE.sub("", written).strip()
    return written if len(written) <= limit else written[:limit - 1].rstrip() + "…"


def _text_problem(what: str, written: str, limit: int | None = None) -> str | None:
    """Why the text (`what` it is, with its article) cannot go on a card, or None."""
    if _UNUSABLE.search(written):
        return f"{what} enthält Zeichen, die sich nicht speichern lassen."
    if limit is not None and len(written) > limit:
        return f"{what} ist zu lang ({len(written)} Zeichen, höchstens {limit})."
    return None


def _reason_problem(reason: str) -> str | None:
    return _text_problem("Die Begründung", reason, MAX_REASON)


def _to_look_up(ids: Iterable[str]) -> set[str]:
    """Without those no row can have: Postgres does not even take the question."""
    return {each for each in ids if not _UNUSABLE.search(each)}


# --- Proposing ---


class _Rejected(list[dict]):
    """The lines left out, each {key, why}."""

    def add(self, key: str, why: str) -> None:
        self.append({"key": _short(key), "why": why})

    def check_rest(self, valid: list) -> None:
        """ToolError with every reason when no line is left."""
        if not valid:
            reasons = dict.fromkeys(row["why"] for row in self)  # each one once
            raise ToolError(" ".join(reasons) or "Der Vorschlag ist leer.")


async def _propose(ctx: ToolContext, kind: str, payload: dict, rejected: list[dict]) -> dict:
    """Store the card, show it, and tell Claude that nothing has happened yet."""
    p = AssistantProposal(
        thread_id=ctx.thread_id, turn_id=ctx.turn_id, tool_use_id=ctx.tool_use_id, kind=kind,
        status="pending", payload=payload, expires_at=ctx.now + PROPOSAL_TTL,
    )
    await _put_on_the_table(ctx, p)
    return {**answer_of(p), "rejected": rejected}


@whole
async def _put_on_the_table(ctx: ToolContext, p: AssistantProposal) -> None:
    ctx.db.add(p)
    await ctx.db.commit()
    ctx.emit("proposal", card(p))


def answer_of(p: AssistantProposal) -> dict:
    """What Claude is told of a card it has made; it does not see the card itself. When the
    answer was stopped before the tool could say so, this is what its call gets as result."""
    answer = {"proposal_id": p.id, "status": "wartet", "hinweis": HINT,
              "rejected": p.payload.get("rejected", [])}
    if p.kind == "cart":
        lines = p.payload["lines"]
        answer |= {
            "line_count": len(lines),
            "total_cents": p.payload["total_cents"],
            "unavailable": [{"picnic_id": line["picnic_id"], "name": line["name"]}
                            for line in lines if not line["available"]],
        }
    return answer


async def _supersede(ctx: ToolContext, kind: str, *which: ColumnElement[bool]) -> None:
    """Take waiting cards of this thread off the table; _propose commits it with the new one."""
    await ctx.db.execute(
        update(AssistantProposal)
        .where(AssistantProposal.thread_id == ctx.thread_id, AssistantProposal.kind == kind,
               AssistantProposal.status == "pending", *which)
        .values(status="superseded")
    )


def _not_in_catalog(picnic_id: str) -> str:
    return f"Das Picnic-Produkt {_short(picnic_id)} ist nicht bekannt; es muss erst gesucht werden."


def _no_item(barcode: str) -> str:
    return f"Einen Artikel mit dem Barcode {_short(barcode)} gibt es nicht."


async def propose_cart(ctx: ToolContext, args: ProposeCartArgs) -> dict:
    """Tool propose_cart: products for the Picnic cart. Replaces the thread's waiting cart card.

    The answer also has what Claude is to say of the card: line_count, total_cents
    (lines without a price do not count) and unavailable.
    """
    products = {
        product.picnic_id: product for product in await ctx.db.scalars(
            select(PicnicProduct).where(
                PicnicProduct.picnic_id.in_(_to_look_up(line.picnic_id for line in args.lines))
            )
        )
    }
    lines: dict[str, dict] = {}
    rejected = _Rejected()
    for line in args.lines:
        product, known = products.get(line.picnic_id), lines.get(line.picnic_id)
        reason = line.reason.strip()
        if product is None:
            rejected.add(line.picnic_id, _not_in_catalog(line.picnic_id))
        elif not 1 <= line.count <= MAX_LINE_COUNT:
            rejected.add(line.picnic_id, f"„{product.name}“: Die Menge muss zwischen 1 und "
                                         f"{MAX_LINE_COUNT} liegen, nicht {line.count}.")
        elif why := _reason_problem(reason):
            rejected.add(line.picnic_id, f"„{product.name}“: {why}")
        elif known is not None:
            total = known["count"] + line.count
            if total > MAX_LINE_COUNT:
                rejected.add(line.picnic_id, f"„{product.name}“: Zusammen wären es {total}; mehr als "
                                             f"{MAX_LINE_COUNT} je Produkt gehen nicht.")
                continue
            known["count"] = total
            if reason not in known["reason"]:
                known["reason"] = _short(f"{known['reason']}; {reason}", MAX_REASON)
        elif len(lines) == MAX_CART_LINES:
            rejected.add(line.picnic_id, f"„{product.name}“: Auf eine Karte passen nicht mehr als "
                                         f"{MAX_CART_LINES} Zeilen.")
        else:
            available = is_available(product.last_price_cents)
            lines[line.picnic_id] = {
                "picnic_id": line.picnic_id,
                "name": product.name,
                "unit_quantity": product.unit_quantity,
                "count": line.count,
                "price_cents": product.last_price_cents if available else None,
                "available": available,
                "in_cart_before": None,
                "reason": reason,
            }
    rejected.check_rest(list(lines.values()))

    in_cart = await _cart_now(ctx)
    if in_cart is not None:
        for picnic_id, line in lines.items():
            line["in_cart_before"] = in_cart.get(picnic_id, 0)
    await _supersede(ctx, "cart")
    return await _propose(ctx, "cart", {
        "title": _short(args.title, MAX_CARD_TITLE),
        "lines": list(lines.values()),
        "rejected": rejected,
        "total_cents": sum(line["count"] * (line["price_cents"] or 0) for line in lines.values()),
    }, rejected)


async def _cart_now(ctx: ToolContext) -> dict[str, int] | None:
    """Packs in the cart by picnic_id; None when nobody can tell, which is no reason not to propose."""
    if ctx.picnic is None:
        return None
    try:
        return _parse_cart_quantities(await ctx.picnic.cart(ctx.budget))
    except Exception as exc:
        if not isinstance(exc, ToolError) and not is_picnic_error(exc):
            logger.exception("propose_cart: reading the cart failed")
        return None


async def propose_plan_entries(ctx: ToolContext, args: ProposePlanArgs) -> dict:
    """Tool propose_plan_entries: entries for the week plan, free text or a saved dish.

    Replaces the thread's waiting plan cards that have an entry for one of the
    same meals (day and slot): that is Claude correcting itself.
    """
    dish_ids = {e.dish_id for e in args.entries if e.dish_id is not None and abs(e.dish_id) <= _MAX_INT}
    dishes = {
        dish.id: dish for dish in await ctx.db.scalars(select(Dish).where(Dish.id.in_(dish_ids)))
    }
    household = await resolve_persons(ctx.db, None)
    today = _local_day(ctx.now)
    entries: list[dict] = []
    rejected = _Rejected()
    for entry in args.entries:
        dish = dishes.get(entry.dish_id)
        title = entry.title.strip() or (dish.name if dish else "")
        planned: dict = {}
        why = _plan_problem(entry, dish, title, {person.id for person in household}, today)
        if why is None:
            persons = [
                person for person in household
                if entry.person_ids is None or person.id in entry.person_ids
            ]
            planned = {
                "day": entry.day.isoformat(),
                "slot": entry.slot,
                "dish_id": entry.dish_id,
                "dish_name": dish.name if dish else None,
                "title": title,
                "servings": entry.servings,
                "person_ids": [person.id for person in persons],
                "person_names": [person.name for person in persons],
                "note": entry.note.strip(),
            }
            if planned in entries:
                why = "Derselbe Eintrag steht schon auf der Karte."
            elif len(entries) == MAX_PLAN_ENTRIES:
                why = f"Auf eine Karte passen nicht mehr als {MAX_PLAN_ENTRIES} Einträge."
        if why is None:
            entries.append(planned)
        else:
            rejected.add(f"{entry.day} {entry.slot} {title}".strip(), why)
    rejected.check_rest(entries)

    waiting = await ctx.db.scalars(select(AssistantProposal).where(
        AssistantProposal.thread_id == ctx.thread_id, AssistantProposal.kind == "plan",
        AssistantProposal.status == "pending",
    ))
    meals = _meals(entries)
    await _supersede(ctx, "plan", AssistantProposal.id.in_(
        [p.id for p in waiting if meals & _meals(p.payload["entries"])]
    ))
    return await _propose(ctx, "plan", {
        "summary": _short(args.summary, MAX_CARD_SUMMARY), "entries": entries,
    }, rejected)


def _meals(entries: list[dict]) -> set[tuple[str, str]]:
    return {(entry["day"], entry["slot"]) for entry in entries}


def _plan_problem(entry: PlanEntryIn, dish: Dish | None, title: str, household: set[int],
                  today: date) -> str | None:
    """Why the entry cannot be planned, or None."""
    last = today + timedelta(days=PLAN_DAYS_AHEAD)
    if entry.day < today:
        return f"Der {entry.day:%d.%m.%Y} ist schon vorbei."
    if entry.day > last:
        return f"Der {entry.day:%d.%m.%Y} ist zu weit weg; planen geht bis zum {last:%d.%m.%Y}."
    if entry.dish_id is not None and dish is None:
        return f"Ein Gericht mit der Nummer {entry.dish_id} gibt es nicht."
    if dish is not None and dish.draft:  # it is deleted with the planner's proposal
        return f"Das Gericht „{dish.name}“ ist selbst noch ein offener Vorschlag im Wochenplan."
    if not title:
        return "Ohne Gericht braucht der Eintrag einen Titel."
    if problem := (_text_problem("Der Titel", entry.title.strip(), MAX_ENTRY_TITLE)
                   or _text_problem("Die Notiz", entry.note.strip(), MAX_ENTRY_NOTE)):
        return problem
    if unknown := set(entry.person_ids or ()) - household:
        return f"Eine Person mit der Nummer {min(unknown)} gibt es nicht."
    if entry.servings is not None and not MIN_SERVINGS <= entry.servings <= MAX_SERVINGS:
        return (f"Die Portionen müssen zwischen {MIN_SERVINGS} und {MAX_SERVINGS} liegen, "
                f"nicht {entry.servings}.")
    return None


async def propose_stock_change(ctx: ToolContext, args: ProposeStockArgs) -> dict:
    """Tool propose_stock_change: new quantities for inventory rows."""
    items = await _items(ctx.db, _to_look_up(change.barcode for change in args.changes))
    accepted: dict[str, tuple[_StockChange, str]] = {}
    rejected = _Rejected()
    for change in args.changes:
        item, new, reason = items.get(change.barcode), change.new_quantity, change.reason.strip()
        if item is None:
            rejected.add(change.barcode, _no_item(change.barcode))
        elif change.barcode in accepted:
            rejected.add(change.barcode, f"„{item.name}“ steht schon auf der Karte.")
        elif not 0 <= new <= MAX_STOCK_QUANTITY:
            rejected.add(change.barcode, f"„{item.name}“: Der Bestand muss zwischen 0 und "
                                         f"{MAX_STOCK_QUANTITY} liegen, nicht {new}.")
        elif new == item.quantity:
            rejected.add(change.barcode, f"„{item.name}“: Der Bestand ist schon {new}.")
        elif why := _reason_problem(reason):
            rejected.add(change.barcode, f"„{item.name}“: {why}")
        elif len(accepted) == MAX_STOCK_CHANGES:
            rejected.add(change.barcode, f"„{item.name}“: Auf eine Karte passen nicht mehr als "
                                         f"{MAX_STOCK_CHANGES} Änderungen.")
        else:
            accepted[change.barcode] = _StockChange(item, item.quantity, new), reason
    rejected.check_rest(list(accepted))

    notes: dict[str, str] = {}
    if ctx.picnic is not None:
        for low in await _low_rules(ctx.db, [change for change, _ in accepted.values()]):
            missing = low.rule.target_quantity - low.stock
            notes[low.barcode] = f"Die Nachkauf-Regel legt danach bis zu {missing} in den Warenkorb."
    return await _propose(ctx, "stock", {
        "summary": _short(args.summary, MAX_CARD_SUMMARY),
        "changes": [
            {
                "barcode": barcode,
                "name": change.item.name,
                "quantity_before": change.before,
                "new_quantity": change.after,
                "reason": reason,
                "restock_note": notes.get(barcode),
            }
            for barcode, (change, reason) in accepted.items()
        ],
    }, rejected)


async def propose_restock_rule(ctx: ToolContext, args: ProposeRuleArgs) -> dict:
    """Tool propose_restock_rule: a new restock rule, or other quantities for the one there is."""
    if ctx.picnic is None:
        raise ToolError(picnic_error_text(PicnicNotConfigured()))
    low, target = args.min_quantity, args.target_quantity
    if not (0 <= low <= target and 1 <= target <= MAX_STOCK_QUANTITY):
        raise ToolError(f"Das Ziel muss zwischen 1 und {MAX_STOCK_QUANTITY} liegen, "
                        "das Minimum zwischen 0 und dem Ziel.")
    if not args.barcode and not args.picnic_id:
        raise ToolError("Für eine Nachkauf-Regel braucht es einen Barcode oder ein Picnic-Produkt.")
    reason = args.reason.strip()
    if problem := _reason_problem(reason):
        raise ToolError(problem)
    for what, given in (("Der Barcode", args.barcode), ("Die Picnic-Nummer", args.picnic_id)):
        if given and (problem := _text_problem(what, given)):
            raise ToolError(problem)
    product = await ctx.db.get(PicnicProduct, args.picnic_id) if args.picnic_id else None
    if args.picnic_id and product is None:
        raise ToolError(_not_in_catalog(args.picnic_id))

    item, known_id = None, None
    if args.barcode:
        item = (await _items(ctx.db, {args.barcode})).get(args.barcode)
        own_rule = await ctx.db.get(TrackedProduct, args.barcode)
        known_id = own_rule.picnic_id if own_rule else await counted_picnic_id(ctx.db, args.barcode)
        if item is None and known_id is None:
            raise ToolError(_no_item(args.barcode))
        if product is None and known_id is None:
            raise ToolError(f"Zu „{item.name}“ ist kein Picnic-Produkt bekannt; "
                            "es muss erst gesucht werden.")
        if product is not None and known_id not in (None, product.picnic_id):
            raise ToolError(f"Zum Barcode {args.barcode} gehört ein anderes Picnic-Produkt "
                            f"als „{product.name}“.")
    picnic_id = product.picnic_id if product else known_id
    product = product or await ctx.db.get(PicnicProduct, picnic_id)
    barcode = args.barcode or make_synthetic_barcode(picnic_id)

    rule = await _rule_of(ctx.db, barcode, picnic_id)
    before = _levels(rule)
    if before == {"min_quantity": low, "target_quantity": target}:
        raise ToolError(f"Die Regel für „{rule.name}“ steht schon so: {_levels_text(before)}.")
    counts_name = None
    if rule is not None:
        barcode, name = rule.barcode, rule.name
    elif item is not None and known_id is not None:
        name = item.name  # as the rules page: the household's own name for it
    else:
        name = product.name if product else picnic_id  # what Picnic will bring
        # That the item is this product is only Claude's word: the person has to see both.
        counts_name = item.name if item else None
    stock = await _rule_stock(ctx.db, barcode, picnic_id)
    return await _propose(ctx, "rule", {
        "barcode": barcode,
        "picnic_id": picnic_id,
        "name": name,
        "counts_name": counts_name,
        "counts_note": f"Gezählt wird der Bestand von „{counts_name}“." if counts_name else None,
        "min_quantity": low,
        "target_quantity": target,
        "before": before,
        "reason": reason,
        "restock_note": f"Danach werden bis zu {target - stock} in den Warenkorb gelegt."
                        if stock < low else None,
    }, [])


# --- Stock and rules, as both halves need them ---


@dataclass(frozen=True)
class _StockChange:
    item: InventoryItem
    before: int
    after: int


@dataclass(frozen=True)
class _LowRule:
    """A rule that a stock card brings below its minimum, or finds there."""

    rule: TrackedProduct
    #: What it counts once the whole card is carried out.
    stock: int
    #: The last line of the card that takes something out of its product.
    barcode: str


async def _items(db: AsyncSession, barcodes: set[str]) -> dict[str, InventoryItem]:
    """The inventory rows by barcode, to look at. To change them: items_for_update."""
    return {item.barcode: item for item in await db.scalars(
        select(InventoryItem).where(InventoryItem.barcode.in_(barcodes))
    )}


async def _low_rules(db: AsyncSession, changes: list[_StockChange]) -> list[_LowRule]:
    """The rules that will fill the cart after `changes`, which may be made already or not.

    Only taking something out triggers a restock, as everywhere else.
    """
    by_rule: dict[str, tuple[TrackedProduct, list[_StockChange]]] = {}
    for change in changes:
        rule = await rule_for_barcode(db, change.item.barcode)
        if rule is not None:
            by_rule.setdefault(rule.barcode, (rule, []))[1].append(change)
    low = []
    for rule, its_changes in by_rule.values():
        taken_out = [change.item.barcode for change in its_changes if change.after < change.before]
        if not taken_out:
            continue
        # linked_quantity has the rows as they are now, and leaves out one that
        # belongs to the product only through the catalog's EAN pairing.
        counted = set(await linked_barcodes(db, rule))
        stock = await linked_quantity(db, rule) + sum(
            change.after - (change.item.quantity if change.item.barcode in counted else 0)
            for change in its_changes
        )
        if stock < rule.min_quantity:
            low.append(_LowRule(rule, stock, taken_out[-1]))
    return low


async def _rule_of(db: AsyncSession, barcode: str, picnic_id: str) -> TrackedProduct | None:
    """The rule that restocks this product already: the one on the barcode, else
    one on another barcode of it, rather a real one than a picnic: placeholder."""
    query = select(TrackedProduct).where(
        or_(TrackedProduct.barcode == barcode, TrackedProduct.picnic_id == picnic_id)
    ).order_by(TrackedProduct.created_at, TrackedProduct.barcode)
    return min(
        await db.scalars(query),
        key=lambda rule: (rule.barcode != barcode, is_synthetic_barcode(rule.barcode)),
        default=None,
    )


async def _rule_stock(db: AsyncSession, barcode: str, picnic_id: str) -> int:
    """What a rule for these two counts, whether there is one already or not."""
    return await linked_quantity(db, TrackedProduct(barcode=barcode, picnic_id=picnic_id))


def _levels(rule: TrackedProduct | None) -> dict[str, int] | None:
    return rule and {"min_quantity": rule.min_quantity, "target_quantity": rule.target_quantity}


def _levels_text(levels: dict[str, Any]) -> str:
    return f"mindestens {levels['min_quantity']}, auffüllen auf {levels['target_quantity']}"


# --- Tapping ---


async def apply_proposal(
    db: AsyncSession, proposal_id: int, *, start_cart_fill: Callable[[int], None]
) -> AssistantProposal:
    """Carry out a waiting card, exactly as it is stored.

    Raises ProposalConflict when somebody was faster, or is just changing the
    same rows (then the card still waits), and ProposalGone when it has expired.
    `result` has a line {key, ok, message} for each line of the card, in its
    order. `db` should be a session of its own: it is committed, or rolled back
    on any error. A cart card comes back `running`; `start_cart_fill` gets its
    id once that is committed.
    """
    try:
        await end_orphaned_fills(db)
        p = await _claim(db, proposal_id)
        if p.kind == "cart":
            with being_started(p.id):
                await db.commit()
                start_cart_fill(p.id)
            return p
        carry_out = {"plan": _apply_plan, "stock": _apply_stock, "rule": _apply_rule}[p.kind]
        lines, summary = await carry_out(db, p.payload)
        done = sum(line["ok"] for line in lines)
        p.status = "done" if done == len(lines) else "partial" if done else "failed"
        p.result = {"lines": lines, "summary": summary}
        await db.commit()
    except Exception as exc:
        await db.rollback()
        if isinstance(exc, DBAPIError) and _is_locked_row(exc):
            raise ProposalConflict("Daran ändert sich gerade etwas. Tipp gleich noch einmal.") from exc
        raise
    _hand_on(p)
    return p


def _hand_on(p: AssistantProposal) -> None:
    """What a card that is carried out leaves to the background."""
    parts = {"plan": "entries", "stock": "changes"}.get(p.kind)
    done = [
        part for part, line in zip(p.payload[parts] if parts else [p.payload], p.result["lines"])
        if line["ok"]
    ]
    if p.kind == "plan":
        if any(entry["dish_id"] is None for entry in done):
            runner.request_run("entry")
        return
    for part in done:
        # As everywhere else, putting something in triggers no restock.
        if p.kind == "rule" or part["new_quantity"] < part["quantity_before"]:
            get_api_queue().note(part["barcode"])


async def dismiss_proposal(db: AsyncSession, proposal_id: int) -> AssistantProposal:
    """Put a waiting card aside for good. Raises as apply_proposal; commits.

    Whether its time is over is not asked: a card nobody has marked `expired`
    yet becomes `dismissed`, without ProposalGone.
    """
    try:
        await end_orphaned_fills(db)
        p = await _decide(db, proposal_id, "dismissed")
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return p


async def expire_proposals(db: AsyncSession, thread_id: int) -> None:
    """Mark the thread's waiting cards whose time is over. `decided_at` stays empty, as
    nobody decided. Commits."""
    await db.execute(
        update(AssistantProposal)
        .where(AssistantProposal.thread_id == thread_id, AssistantProposal.status == "pending",
               AssistantProposal.expires_at <= utc_now())
        .values(status="expired")
        .execution_options(synchronize_session=False)
    )
    await db.commit()


async def _claim(db: AsyncSession, proposal_id: int) -> AssistantProposal:
    """The card, `running` in this transaction only: until the commit everybody
    else sees it `pending`, and a second tap waits for how this one ends.

    Nobody else waits long for what the transaction locks: when it cannot get a
    row itself, or the table of the rules, it fails after ROW_LOCK_WAIT_S.
    """
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(text(f"SET LOCAL lock_timeout = '{ROW_LOCK_WAIT_S}s'"))
    p = await _decide(db, proposal_id, "running")
    if p.expires_at <= p.decided_at:
        p.status, p.decided_at = "expired", None  # nobody decided
        await db.commit()
        raise _not_waiting(p)
    return p


def _is_locked_row(exc: DBAPIError) -> bool:
    """Postgres: lock_timeout, or picked as the victim of a deadlock."""
    return getattr(exc.orig, "sqlstate", None) in ("55P03", "40P01")


async def _decide(db: AsyncSession, proposal_id: int, status: str) -> AssistantProposal:
    """pending -> `status`, in one statement: of two taps only one gets the card.
    What an earlier tap has left on it (cart_fill: the cart was taken) goes."""
    decided = await db.execute(
        update(AssistantProposal)
        .where(AssistantProposal.id == proposal_id, AssistantProposal.status == "pending")
        .values(status=status, decided_at=utc_now(), result=None)
        .execution_options(synchronize_session=False)
    )
    p = await db.get(AssistantProposal, proposal_id, populate_existing=True)
    if decided.rowcount == 0:
        raise _not_waiting(p)
    return p


def _not_waiting(p: AssistantProposal | None) -> Exception:
    if p is None:
        return ProposalGone("Diese Karte gibt es nicht mehr.")
    if p.status == "expired":
        return ProposalGone("Abgelaufen — frag einfach noch einmal.")
    return ProposalConflict("Schon erledigt.")


# --- Carrying out ---


def _line(key: str, ok: bool, message: str) -> dict:
    return {"key": key, "ok": ok, "message": message}


def _coming(packs: int) -> str:
    """What the restock queue will do about it, for the end of a message. "Up to":
    what is in the cart or on its way already is not bought again. Without a Picnic
    account in the add-on nothing will happen."""
    if packs <= 0 or get_assistant_picnic() is None:
        return ""
    return f" Bis zu {packs} werden gleich in den Warenkorb gelegt."


async def _apply_plan(db: AsyncSession, payload: dict) -> tuple[list[dict], str]:
    """Add the entries; the key of a line is its place on the card."""
    today = _local_day(utc_now())
    lines = []
    for place, planned in enumerate(payload["entries"]):
        # A card may be older than a field that an update has brought.
        entry = EntryIn(**{field: planned[field] for field in EntryIn.model_fields if field in planned})
        if entry.day < today:
            lines.append(_line(str(place), False, "Der Tag ist inzwischen vorbei."))
            continue
        try:
            # What fails in plan_ops may be half done: the savepoint takes it back,
            # and the entries before it stay.
            async with db.begin_nested():
                await plan_ops.create_entry(db, entry)
        except plan_ops.NotFound:
            problem = "Das Gericht gibt es nicht mehr."
        except UnknownPerson:
            problem = "Eine der Personen gibt es nicht mehr."
        except IntegrityError:  # deleted after create_entry had looked
            problem = "Das Gericht oder eine der Personen gibt es nicht mehr."
        else:
            problem = None
        lines.append(_line(str(place), problem is None,
                           problem or f"Eingetragen für den {entry.day:%d.%m.%Y}."))
    return lines, f"{sum(line['ok'] for line in lines)} von {len(lines)} im Wochenplan."


async def _apply_stock(db: AsyncSession, payload: dict) -> tuple[list[dict], str]:
    """Set the quantities that are still what the card says."""
    barcodes = [change["barcode"] for change in payload["changes"]]
    items = {i.barcode: i for i in await items_for_update(db, InventoryItem.barcode.in_(barcodes))}
    lines: dict[str, dict] = {}
    changed: list[_StockChange] = []
    for change in payload["changes"]:
        barcode, before, new = change["barcode"], change["quantity_before"], change["new_quantity"]
        item, details = items.get(barcode), f"Assistent: {change['reason']}"
        if item is None:
            lines[barcode] = _line(barcode, False, "Den Artikel gibt es nicht mehr.")
            continue
        if item.quantity != before:
            lines[barcode] = _line(barcode, False, "Bestand hat sich inzwischen geändert "
                                                   f"(jetzt {_shown(item.quantity)}).")
            continue
        if new < before:
            await apply_decrement(db, item, new, action="remove", log_details=details)
        else:
            item.quantity = new
            await log_action(db, barcode, "update", details, name=item.name, before=before, after=new)
        changed.append(_StockChange(item, before, new))
        lines[barcode] = _line(barcode, True, f"{_shown(before)} → {new}.")

    coming = 0
    for low in await _low_rules(db, changed):
        missing = low.rule.target_quantity - low.stock
        lines[low.barcode]["message"] += _coming(missing)
        coming += missing
    return list(lines.values()), (
        f"{len(changed)} von {len(lines)} im Bestand geändert.{_coming(coming)}"
    )


async def _apply_rule(db: AsyncSession, payload: dict) -> tuple[list[dict], str]:
    """Make or change the rule, if everything about it is still what the card was made for."""
    barcode, picnic_id = payload["barcode"], payload["picnic_id"]
    levels = {name: payload[name] for name in ("min_quantity", "target_quantity")}
    refused = [_line(barcode, False, RULE_CHANGED)], RULE_CHANGED
    if payload["before"] is not None:
        rule = await rule_for_update(db, barcode)
        if rule is None or rule.picnic_id != picnic_id or _levels(rule) != payload["before"]:
            return refused
        await change_rule(db, rule, **levels)
        message = f"Regel geändert: {_levels_text(levels)}."
    else:
        rule = TrackedProduct(barcode=barcode, picnic_id=picnic_id, name=payload["name"], **levels)
        try:
            await add_rule(db, rule)
        except RuleExists:  # on this barcode or on another one of the product
            return refused
        message = f"Regel angelegt: {_levels_text(levels)}."
    stock = await linked_quantity(db, rule)
    if stock < rule.min_quantity:
        message += _coming(rule.target_quantity - stock)
    return [_line(barcode, True, message)], message
