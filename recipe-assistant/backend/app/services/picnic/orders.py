from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime

from app.schemas.picnic import (
    PendingOrder,
    PendingOrderItem,
    PendingOrdersResponse,
    RecentOrdersResponse,
)
from app.services.picnic.client import PicnicClientProtocol
from app.services.picnic.import_flow import (
    _delivery_total_cents,
    _flatten_delivery_items,
    _parse_delivery_time,
)
from app.services.picnic.pacing import NoSlot

log = logging.getLogger(__name__)

_COMPLETED_STATUSES = {"COMPLETED", "CANCELLED"}


def _parse_delivery_end(detail: dict) -> datetime | None:
    """End of the delivery window; same sources as _parse_delivery_time."""
    end = (detail.get("delivery_time") or {}).get("end") or (detail.get("slot") or {}).get("window_end")
    return _parse_iso(end)


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _field(key: str, sub: str, summary: dict, detail: dict) -> datetime | None:
    """summary[key][sub] or detail[key][sub]; the summary carries slot/eta2 for every delivery."""
    for source in (summary, detail):
        value = (source.get(key) or {}).get(sub)
        if value:
            return _parse_iso(value)
    return None


def delivery_times(summary: dict, detail: dict) -> dict[str, datetime | None]:
    """The time fields of a PendingOrder: the booked window, Picnic's live
    arrival estimate, and when the driver came (completed deliveries only)."""
    completed = (summary.get("status") or "").upper() == "COMPLETED"
    return {
        "slot_start": _field("slot", "window_start", summary, detail),
        "slot_end": _field("slot", "window_end", summary, detail),
        "eta_start": _field("eta2", "start", summary, detail),
        "eta_end": _field("eta2", "end", summary, detail),
        "delivered_at": _field("delivery_time", "start", summary, detail) if completed else None,
    }


def _slot_sort_key(summary: dict) -> str:
    return (summary.get("slot") or {}).get("window_start") or summary.get("creation_time") or ""


def _is_pending(summary: dict) -> bool:
    return summary.get("status", "").upper() not in _COMPLETED_STATUSES


async def parse_pending_orders(
    client: PicnicClientProtocol,
) -> PendingOrdersResponse:
    """Fetch all non-completed deliveries and build a quantity map."""
    summaries = await client.get_deliveries()
    orders = await _build_orders(client, [s for s in summaries if _is_pending(s)])

    quantity_map: dict[str, int] = defaultdict(int)
    for order in orders:
        for item in order.items:
            quantity_map[item.picnic_id] += item.quantity
    return PendingOrdersResponse(orders=orders, quantity_map=dict(quantity_map))


async def parse_recent_orders(
    client: PicnicClientProtocol,
    completed: int = 2,
    *,
    keep_unread: bool = False,
) -> RecentOrdersResponse:
    """Upcoming deliveries (soonest first), then the newest `completed` delivered ones.

    Cancelled deliveries are left out. One get_delivery call per order returned.
    An order Picnic gives no details of is left out as well, or with `keep_unread`
    returned with `details_read` False.
    """
    summaries = await client.get_deliveries()
    pending = sorted((s for s in summaries if _is_pending(s)), key=_slot_sort_key)
    delivered = sorted(
        (s for s in summaries if s.get("status", "").upper() == "COMPLETED"),
        key=_slot_sort_key,
        reverse=True,
    )[:completed]
    return RecentOrdersResponse(
        orders=await _build_orders(client, pending + delivered, keep_unread=keep_unread)
    )


async def _build_orders(
    client: PicnicClientProtocol, summaries: list[dict], *, keep_unread: bool = False
) -> list[PendingOrder]:
    orders: list[PendingOrder] = []
    for summary in summaries:
        # Picnic's /deliveries/summary returns "delivery_id" (fall back to "id"
        # in case the shape ever changes). Skip rather than crash the whole batch.
        delivery_id = summary.get("delivery_id") or summary.get("id")
        if not delivery_id:
            log.warning("Delivery summary without id, skipping: %s", summary)
            continue
        try:
            detail = await client.get_delivery(delivery_id)
        except NoSlot:
            raise  # nobody waits for the rest either, and half of the orders is no answer
        except Exception:
            log.warning("Failed to fetch delivery %s, skipping", delivery_id)
            if keep_unread:
                orders.append(PendingOrder(
                    delivery_id=delivery_id, status=summary.get("status", "UNKNOWN"), total_items=0,
                    items=[], details_read=False, **delivery_times(summary, {}),
                ))
            continue

        flat_items = _flatten_delivery_items(detail)
        # Picnic returns one order line per unit for some products, so the same
        # picnic_id can appear on several lines. Merge by picnic_id and sum the
        # quantities so the UI shows "2x …" instead of two "1x …" rows.
        merged: dict[str, PendingOrderItem] = {}
        for fi in flat_items:
            pid = fi["picnic_id"]
            existing = merged.get(pid)
            if existing is None:
                merged[pid] = PendingOrderItem(
                    picnic_id=pid,
                    name=fi["name"],
                    quantity=fi["quantity"],
                    image_id=fi.get("image_id"),
                    price_cents=fi.get("price_cents"),
                    promo_price_cents=fi.get("promo_price_cents"),
                    promo_text=fi.get("promo_text"),
                )
            else:
                existing.quantity += fi["quantity"]
                # Keep the promo if any merged line carries one.
                if existing.promo_price_cents is None:
                    existing.promo_price_cents = fi.get("promo_price_cents")
                if not existing.promo_text:
                    existing.promo_text = fi.get("promo_text")
        items = list(merged.values())

        # Prefer Picnic's authoritative per-order totals (they include
        # order-level discounts); fall back to summing line prices.
        total_price_cents = _delivery_total_cents(detail)
        if total_price_cents is None:
            priced = [(i.price_cents, i.quantity) for i in items if i.price_cents is not None]
            total_price_cents = sum(p * q for p, q in priced) if priced else None

        orders.append(
            PendingOrder(
                delivery_id=delivery_id,
                status=summary.get("status", "UNKNOWN"),
                delivery_time=_parse_delivery_time(detail),
                delivery_time_end=_parse_delivery_end(detail),
                total_items=sum(i.quantity for i in items),
                total_price_cents=total_price_cents,
                items=items,
                **delivery_times(summary, detail),
            )
        )
    return orders
