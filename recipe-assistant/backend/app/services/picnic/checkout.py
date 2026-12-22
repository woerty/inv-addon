"""Delivery-slot selection and order placement.

The slot/checkout endpoints are missing from python-picnic-api2 v1.3.4, so
`PicnicClient` calls them as raw `_post`/`_get` requests. The full ordering flow:

    set_delivery_slot -> checkout_start -> initiate_payment -> poll status

`place_order` orchestrates the last three (the genuinely irreversible writes) so
the HTTP/UI layer only sees success or a clear `PicnicCheckoutError`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from app.schemas.picnic import (
    CheckoutRequest,
    DeliverySlot,
    DeliverySlotsResponse,
    OrderPlacedResult,
)
from app.services.picnic.cart import _parse_cart_quantities, cart_from_raw
from app.services.picnic.client import PicnicClientProtocol, surely_refused

log = logging.getLogger("picnic.checkout")

# Picnic flags some carts as needing verification (e.g. alcohol); the documented
# resolve value re-runs checkout/start with the age confirmation set.
_AGE_RESOLVE_KEY = "age_verified"

# Terminal checkout statuses. The live status shape was not pinned down (the order
# succeeds — cart clears — before our poll observes a terminal value), so accept a
# generous set of success/failure tokens, checked case-insensitively.
_DONE_STATUSES = {"FINISHED", "COMPLETED", "DONE", "SUCCESS", "PAID"}
_FAILED_STATUSES = {"FAILED", "CANCELLED", "CANCELED", "ERROR", "REJECTED", "DECLINED"}


class PicnicCheckoutError(Exception):
    """Checkout could not be completed (MOV not met, 3DS required, timeout, ...)."""


class CartChangedError(PicnicCheckoutError):
    """The cart is not the one the person confirmed; nothing was ordered."""


def _selected_slot_id(cart: dict, slots: dict) -> str | None:
    """The cart's delivery slot; when it names none, the one marked in the slot list."""
    return (cart.get("selected_slot") or {}).get("slot_id") or next(
        (s["slot_id"] for s in slots.get("delivery_slots", []) if s.get("slot_id") and s.get("selected")), None
    )


async def _check_expected(client: PicnicClientProtocol, cart: dict, expected: CheckoutRequest) -> None:
    now = cart_from_raw(cart)
    same = (
        expected.expected_items in (None, _parse_cart_quantities(cart))
        and expected.expected_count in (None, now.total_items)
        and expected.expected_total_cents in (None, now.total_price_cents)
    )
    if same and expected.expected_slot_id is not None:
        slot = _selected_slot_id(cart, {}) or _selected_slot_id({}, await client.get_delivery_slots())
        same = slot == expected.expected_slot_id
    if not same:
        raise CartChangedError("Der Korb hat sich gerade geändert. Bitte noch einmal ansehen.")


async def parse_delivery_slots(client: PicnicClientProtocol) -> DeliverySlotsResponse:
    """Fetch available delivery slots plus the cart total for MOV comparison."""
    return slots_from_raw(await client.get_delivery_slots(), await client.get_cart())


def slots_from_raw(raw: dict, cart: dict) -> DeliverySlotsResponse:
    """The same from Picnic's two answers."""
    slots = [
        DeliverySlot(
            slot_id=s["slot_id"],
            window_start=s["window_start"],
            window_end=s["window_end"],
            cut_off_time=s.get("cut_off_time"),
            is_available=s.get("is_available", True),
            selected=s.get("selected", False),
            reserved=s.get("reserved", False),
            minimum_order_value_cents=s.get("minimum_order_value"),
        )
        for s in raw.get("delivery_slots", [])
        if s.get("slot_id")
    ]
    slots.sort(key=lambda s: s.window_start)

    total = cart.get("total_price")
    if total is None:
        total = cart.get("checkout_total_price", 0)

    return DeliverySlotsResponse(
        slots=slots,
        selected_slot_id=_selected_slot_id(cart, raw),
        cart_total_price_cents=total or 0,
    )


def _resolve_key(result: dict) -> str | None:
    """Pull a resolve key out of a checkout/start response, if present.

    Picnic returns it top-level or nested under ``error`` depending on the issue
    (we never observed the exact shape live, so check both)."""
    return result.get("resolve_key") or (result.get("error") or {}).get("resolve_key")


async def place_order(
    client: PicnicClientProtocol,
    *,
    expected: CheckoutRequest | None = None,
    max_attempts: int = 20,
    interval_s: float = 1.5,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> OrderPlacedResult:
    """Place the current cart as an order: checkout -> pay -> poll until FINISHED.

    PROCESSING means that the outcome is open: the payment went out and was
    not surely refused, but no final status came back. The order may well
    exist, so don't place it again.
    """
    cart = await client.get_cart()
    if expected is not None:
        await _check_expected(client, cart, expected)
    mts = cart.get("mts", 0)

    checkout = await client.checkout_start(mts)
    if "order_id" not in checkout and _resolve_key(checkout):
        # e.g. age verification required; re-run with the confirmation set.
        checkout = await client.checkout_start(mts, resolve_key=_AGE_RESOLVE_KEY)

    order_id = checkout.get("order_id")
    if not order_id:
        message = (checkout.get("error") or {}).get("message") or "Checkout fehlgeschlagen"
        raise PicnicCheckoutError(message)

    # Verified live: without a terminal status the cart is in fact cleared and
    # the items land on the order, so reporting failure would be wrong (and
    # risk a duplicate re-order).
    outcome_open = OrderPlacedResult(
        order_id=order_id,
        status="PROCESSING",
        total_price_cents=checkout.get("total_price"),
    )

    try:
        payment = await client.initiate_payment(order_id)
    except Exception as exc:
        if surely_refused(exc):
            raise
        log.warning("order %s: no readable answer to the payment, outcome open", order_id, exc_info=True)
        return outcome_open
    if not isinstance(payment, dict):
        log.warning("order %s: the payment was answered with %.80r, outcome open", order_id, payment)
        return outcome_open
    error = payment.get("error")
    if isinstance(error, dict) and error.get("code"):
        raise PicnicCheckoutError(error.get("message") or "Checkout fehlgeschlagen")
    # On success this is "" (empty string); a real 3DS challenge carries a URL.
    if payment.get("issuer_authentication_url"):
        raise PicnicCheckoutError(
            "Diese Bestellung erfordert eine Zahlungsbestätigung (3-D Secure). "
            "Bitte in der Picnic-App abschließen."
        )

    # Status is polled by order_id (NOT the payment transaction_id, which 404s).
    for attempt in range(max_attempts):
        try:
            raw = await client.get_checkout_status(order_id)
            status = (raw.get("checkout_status") or raw.get("status") or "").upper()
        except Exception:  # noqa: BLE001 - whatever failed here, the payment went out and wasn't refused
            log.warning("order %s: status unreadable, outcome open", order_id, exc_info=True)
            return outcome_open
        if status in _DONE_STATUSES:
            return OrderPlacedResult(
                order_id=order_id,
                status="FINISHED",
                total_price_cents=checkout.get("total_price"),
            )
        if status in _FAILED_STATUSES:
            raise PicnicCheckoutError("Die Bestellung wurde von Picnic abgelehnt.")
        if attempt < max_attempts - 1:
            await sleep(interval_s)

    return outcome_open
