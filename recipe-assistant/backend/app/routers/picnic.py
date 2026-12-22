"""HTTP façade for the Picnic grocery integration.

All business logic lives in app.services.picnic.*. This module's jobs are:
  - Validate requests (via Pydantic schemas)
  - Own the database transaction boundary (commit after each mutating call;
    services only flush)
  - Map service exceptions to HTTP status codes:
      PicnicNotConfigured      -> 503 {"error": "picnic_not_configured"}
      PicnicReauthRequired     -> 503 {"error": "picnic_reauth_required"}
      PicnicLoginNotInProgress -> 409 {"error": "no_login_in_progress"}
      PicnicLoginInvalidCode   -> 400 {"error": "invalid_2fa_code"}
      ValueError               -> 409 (already imported / missing target barcode)
      CartBusy                 -> 409 with its German sentence (app.main)
      a cart change without an answer, or without a look at the cart after it
                               -> 502 with a German sentence that says so
      other unexpected         -> 500 (logged via log.exception, handled by FastAPI)

Tests swap the Picnic client by overriding the get_picnic_client dependency:
    app.dependency_overrides[get_picnic_client] = lambda: FakePicnicClient()
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.models.picnic import PicnicProduct
from app.schemas.picnic import (
    BundleTier,
    CartModifyRequest,
    CartResponse,
    CheckoutRequest,
    DeliverySlotsResponse,
    ImportCommitRequest,
    ImportCommitResponse,
    ImportFetchResponse,
    OffersResponse,
    PendingOrdersResponse,
    RecentOrdersResponse,
    PicnicLoginSendCodeRequest,
    PicnicLoginSendCodeResponse,
    PicnicLoginStartResponse,
    PicnicLoginVerifyRequest,
    PicnicLoginVerifyResponse,
    PicnicProductCacheEntry,
    PicnicSearchResponse,
    PicnicStatusResponse,
    OrderPlacedResult,
    ProductDetailResponse,
    SetSlotRequest,
    StockRequest,
)
from app.services import plan_ops
from app.services.cart_claim import claim_cart
from app.services.groomer import runner
from app.services.meal_plan import stock_by_picnic_id
from app.services.picnic import searches
from app.services.picnic.bundles import parse_bundles
from app.services.picnic.cart import (
    _parse_cart_quantities,
    parse_cart_response,
)
from app.services.picnic.catalog import get_product
from app.services.picnic.checkout import (
    CartChangedError,
    PicnicCheckoutError,
    parse_delivery_slots,
    place_order,
)
from app.services.picnic.offers import get_offers
from app.services.picnic.orders import parse_pending_orders, parse_recent_orders
from app.services.picnic.client import (
    PicnicClientProtocol,
    PicnicNotConfigured,
    PicnicReauthRequired,
    surely_refused,
)
from app.services.picnic.import_flow import (
    commit_import_decisions,
    fetch_import_candidates,
)
from app.services.picnic.login import (
    PicnicLoginInvalidCode,
    PicnicLoginNotInProgress,
    PicnicLoginSession,
    get_login_session,
)
from app.services.picnic.pacing import PacedPicnic, page_picnic

log = logging.getLogger("picnic.router")

router = APIRouter()

TOO_MANY_SEARCHES = "Zu viele Suchen bei Picnic in kurzer Zeit. Bitte in einer Minute noch einmal."
CHANGE_IS_OPEN = (
    "Picnic hat nicht richtig geantwortet. Vielleicht ist es trotzdem angekommen – bitte im Korb nachsehen."
)
CHANGED_BUT_UNREAD = "Die Änderung ist angekommen, aber der Korb ließ sich danach nicht lesen. Bitte neu laden."


def _feature_enabled() -> bool:
    s = get_settings()
    return bool(s.picnic_email and s.picnic_password)


def _require_enabled():
    if not _feature_enabled():
        raise HTTPException(
            status_code=503,
            detail={"error": "picnic_not_configured"},
        )


@router.get("/status", response_model=PicnicStatusResponse)
async def status(client: PicnicClientProtocol = Depends(page_picnic)):
    if not _feature_enabled():
        return PicnicStatusResponse(enabled=False, needs_login=False, account=None)
    try:
        user = await client.get_user()
        return PicnicStatusResponse(
            enabled=True,
            needs_login=False,
            account={
                "first_name": user.get("firstname"),
                "last_name": user.get("lastname"),
                "email": user.get("contact_email"),
            },
        )
    except PicnicNotConfigured:
        return PicnicStatusResponse(enabled=False, needs_login=False, account=None)
    except PicnicReauthRequired:
        # Feature is configured but the cached token is gone and 2FA is required.
        # Frontend renders a login screen instead of the normal Picnic UI.
        return PicnicStatusResponse(enabled=False, needs_login=True, account=None)
    except Exception as e:
        # Broad catch so any upstream surprise becomes a clean 503, but log
        # with traceback so programming bugs aren't silently disguised as
        # auth failures.
        log.exception("picnic /status probe failed unexpectedly")
        raise HTTPException(status_code=503, detail={"error": "picnic_auth_failed", "detail": str(e)})


@router.post("/login/start", response_model=PicnicLoginStartResponse)
async def login_start(
    session: PicnicLoginSession = Depends(get_login_session),
):
    _require_enabled()
    try:
        result = await session.start()
        return PicnicLoginStartResponse(status=result)
    except PicnicNotConfigured:
        raise HTTPException(status_code=503, detail={"error": "picnic_not_configured"})
    except Exception as e:
        log.exception("picnic login start failed")
        raise HTTPException(
            status_code=503,
            detail={"error": "picnic_login_failed", "detail": str(e)},
        )


@router.post("/login/send-code", response_model=PicnicLoginSendCodeResponse)
async def login_send_code(
    req: PicnicLoginSendCodeRequest,
    session: PicnicLoginSession = Depends(get_login_session),
):
    _require_enabled()
    try:
        await session.send_code(req.channel)
        return PicnicLoginSendCodeResponse()
    except PicnicLoginNotInProgress:
        raise HTTPException(
            status_code=409,
            detail={"error": "no_login_in_progress"},
        )
    except Exception as e:
        log.exception("picnic login send-code failed")
        raise HTTPException(
            status_code=503,
            detail={"error": "picnic_send_code_failed", "detail": str(e)},
        )


@router.post("/login/verify", response_model=PicnicLoginVerifyResponse)
async def login_verify(
    req: PicnicLoginVerifyRequest,
    session: PicnicLoginSession = Depends(get_login_session),
):
    _require_enabled()
    try:
        await session.verify(req.code)
        return PicnicLoginVerifyResponse()
    except PicnicLoginNotInProgress:
        raise HTTPException(
            status_code=409,
            detail={"error": "no_login_in_progress"},
        )
    except PicnicLoginInvalidCode:
        raise HTTPException(
            status_code=400,
            detail={"error": "invalid_2fa_code"},
        )
    except Exception as e:
        log.exception("picnic login verify failed")
        raise HTTPException(
            status_code=503,
            detail={"error": "picnic_verify_failed", "detail": str(e)},
        )


@router.post("/import/fetch", response_model=ImportFetchResponse)
async def import_fetch(
    client: PicnicClientProtocol = Depends(page_picnic),
    db: AsyncSession = Depends(get_db),
):
    _require_enabled()
    try:
        response = await fetch_import_candidates(db, client)
        await db.commit()
        return response
    except PicnicNotConfigured:
        raise HTTPException(status_code=503, detail={"error": "picnic_not_configured"})
    except PicnicReauthRequired:
        raise HTTPException(status_code=503, detail={"error": "picnic_reauth_required"})


@router.post("/import/commit", response_model=ImportCommitResponse)
async def import_commit(
    req: ImportCommitRequest,
    client: PicnicClientProtocol = Depends(page_picnic),
    db: AsyncSession = Depends(get_db),
):
    _require_enabled()
    try:
        response = await commit_import_decisions(db, client, req.delivery_id, req.decisions)
        await db.commit()
        if response.imported or response.created or response.promoted:
            runner.request_run("delivery")  # new or refilled rows
        return response
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except PicnicReauthRequired:
        raise HTTPException(status_code=503, detail={"error": "picnic_reauth_required"})


@router.get("/search", response_model=PicnicSearchResponse)
async def search(
    q: str,
    client: PicnicClientProtocol = Depends(page_picnic),
    db: AsyncSession = Depends(get_db),
):
    """Free-text Picnic catalog search. Optional fallback for the rare case
    where an inventory item has no EAN or get_article_by_gtin missed.

    Capped at searches.MAX_HITS entries per request to bound catalog upsert
    cost. Short queries (<2 chars) are rejected to avoid cheap abuse. All pages
    together get so many searches a minute; the kept answers don't count.
    """
    _require_enabled()
    if len(q.strip()) < 2:
        raise HTTPException(status_code=400, detail={"error": "query_too_short"})
    results = searches.kept_hits(q)
    if results is None:
        if not searches.admit_page_search():
            raise HTTPException(status_code=429, detail={"error": TOO_MANY_SEARCHES})
        results = await searches.search(db, client, q)
    return PicnicSearchResponse(results=results)


@router.get("/debug/raw-offers")
async def debug_raw_offers(
    q: str | None = None,
    article: str | None = None,
    client: PicnicClientProtocol = Depends(page_picnic),
):
    """Debug: dump raw Picnic search + cart payloads, unfiltered.

    Investigation aid for bundle/offer detection. Picnic returns promotions as
    typed entries in each item's ``decorators`` array, which our normal parsing
    drops (we only read ``type == "QUANTITY"``). This endpoint returns the raw,
    unparsed JSON so we can see the real promo/bundle structure before building
    detection + display.

    Pass ``?q=<product>`` with something that is currently on offer. The
    response includes the full raw search payload plus a convenience
    ``search_decorators`` view that surfaces just the decorators per item.
    """
    _require_enabled()
    result: dict[str, Any] = {}

    if q:
        raw_search = await client.search(q)
        result["search"] = {"query": q, "raw": raw_search}
        surfaced: list[dict[str, Any]] = []
        for group in raw_search:
            for item in group.get("items", []):
                surfaced.append(
                    {
                        "id": item.get("id"),
                        "name": item.get("name"),
                        "display_price": item.get("display_price"),
                        "decorators": item.get("decorators"),
                    }
                )
        result["search_decorators"] = surfaced

        # The library's search() strips each hit down to its `sellingUnit`
        # object, discarding the rest of the search tile — where promo/offer
        # badges (e.g. "4 für X€") live. Fetch the raw search-page PML and
        # return the FULL SELLING_UNIT_TILE nodes so we can locate the promo
        # field for browsable products. Best-effort: only the real client
        # exposes `_call`; the test fake does not.
        if hasattr(client, "_call"):
            try:
                from urllib.parse import quote

                from python_picnic_api2.models.pml import find_all

                path = f"/pages/search-page-results?search_term={quote(q)}"
                raw_page = await client._call("_get", path)  # type: ignore[attr-defined]
                body = raw_page.get("body", {}) if isinstance(raw_page, dict) else {}
                tiles = find_all(body.get("child", {}), type="SELLING_UNIT_TILE")
                result["search_tiles_full"] = tiles
            except Exception as e:  # pragma: no cover - debug aid
                result["search_tiles_full_error"] = str(e)

    # Quantity-tier pricing ("Mengenstaffel": 1x 1.99, 2x 1.95, 4x 1.89) is not
    # in search results (`price_ranges` is null there) — it only appears on the
    # product-detail page. Dump the raw product-details PML so we can see how
    # the tiers are structured. Pass ?article=<picnic_id>.
    if article:
        try:
            result["article_raw"] = await client.get_product_page(article)
        except Exception as e:  # pragma: no cover - debug aid
            result["article_raw_error"] = str(e)

    result["cart_raw"] = await client.get_cart()
    return result


@router.get("/cache", response_model=list[PicnicProductCacheEntry])
async def list_cache(db: AsyncSession = Depends(get_db)):
    """Admin/debug: list cached picnic_products entries (shows ean pairings)."""
    _require_enabled()
    result = await db.execute(select(PicnicProduct).order_by(PicnicProduct.last_seen.desc()))
    return result.scalars().all()



@router.delete("/cache/{picnic_id}")
async def clear_cache_entry(picnic_id: str, db: AsyncSession = Depends(get_db)):
    """Admin/debug: clear a cache entry so the next lookup refetches from Picnic."""
    _require_enabled()
    result = await db.execute(select(PicnicProduct).where(PicnicProduct.picnic_id == picnic_id))
    row = result.scalar_one_or_none()
    if not row:
        raise HTTPException(status_code=404, detail="not found")
    await db.delete(row)
    await db.commit()
    return {"message": "deleted"}


# ── Cart endpoints ────────────────────────────────────────────────────────────

async def _changed_cart(client: PicnicClientProtocol, change: Awaitable[Any]) -> CartResponse:
    """Send `change`, and answer with the cart after it. Whoever hears „abgelehnt" or
    „fehlgeschlagen" tries again, so neither is said of what Picnic may have done."""
    try:
        with plan_ops.changing_cart():
            await change
    except Exception as exc:
        if surely_refused(exc):
            raise  # app.main says how
        log.exception("no answer to a change of the cart")
        raise HTTPException(status_code=502, detail={"error": CHANGE_IS_OPEN}) from exc
    try:
        return await parse_cart_response(client)
    except Exception as exc:
        log.exception("the cart after a change is unreadable")
        raise HTTPException(status_code=502, detail={"error": CHANGED_BUT_UNREAD}) from exc


@router.get("/cart", response_model=CartResponse)
async def get_cart(
    client: PicnicClientProtocol = Depends(page_picnic),
    _: None = Depends(_require_enabled),
):
    return await parse_cart_response(client)


@router.post("/cart/add", response_model=CartResponse)
async def cart_add(
    body: CartModifyRequest,
    client: PicnicClientProtocol = Depends(page_picnic),
    _: None = Depends(_require_enabled),
):
    return await _changed_cart(client, client.add_product(body.picnic_id, count=body.count))


@router.post("/cart/remove", response_model=CartResponse)
async def cart_remove(
    body: CartModifyRequest,
    client: PicnicClientProtocol = Depends(page_picnic),
    _: None = Depends(_require_enabled),
):
    return await _changed_cart(client, client.remove_product(body.picnic_id, count=body.count))


@router.post("/cart/clear", response_model=CartResponse)
async def cart_clear(
    client: PicnicClientProtocol = Depends(page_picnic),
    _: None = Depends(_require_enabled),
):
    return await _changed_cart(client, client.clear_cart())


# ── Delivery slots / checkout ───────────────────────────────────────────────────

@router.get("/cart/delivery-slots", response_model=DeliverySlotsResponse)
async def get_delivery_slots(
    client: PicnicClientProtocol = Depends(page_picnic),
    _: None = Depends(_require_enabled),
):
    return await parse_delivery_slots(client)


@router.post("/cart/slot", response_model=CartResponse)
async def set_slot(
    body: SetSlotRequest,
    client: PicnicClientProtocol = Depends(page_picnic),
    _: None = Depends(_require_enabled),
):
    # It counts as a change: Picnic answers with a cart of its own making.
    return await _changed_cart(client, client.set_delivery_slot(body.slot_id))


@router.post("/cart/checkout", response_model=OrderPlacedResult)
async def checkout(
    body: CheckoutRequest | None = None,
    client: PacedPicnic = Depends(page_picnic),
    _: None = Depends(_require_enabled),
):
    try:
        # Not while the cart is being filled: half of it would be ordered, the rest left over.
        with claim_cart("checkout"), plan_ops.changing_cart():  # an order empties it
            async with client.one_slot("checkout") as picnic:
                return await place_order(picnic, expected=body)
    except CartChangedError as e:
        raise HTTPException(status_code=409, detail={"error": str(e), "code": "cart_changed"})
    except PicnicCheckoutError as e:
        # MOV not met / 3DS required / refused by Picnic → actionable client error.
        # The message is already user-facing German; surface it via "error" so the
        # frontend's request() shows it directly.
        raise HTTPException(status_code=409, detail={"error": str(e)})
    except PicnicReauthRequired:
        raise HTTPException(status_code=503, detail={"error": "picnic_reauth_required"})


# ── Pending orders ────────────────────────────────────────────────────────────

@router.get("/orders/pending", response_model=PendingOrdersResponse)
async def get_pending_orders(
    client: PicnicClientProtocol = Depends(page_picnic),
    _: None = Depends(_require_enabled),
):
    try:
        return await parse_pending_orders(client)
    except PicnicNotConfigured:
        raise HTTPException(status_code=503, detail={"error": "picnic_not_configured"})
    except PicnicReauthRequired:
        raise HTTPException(status_code=503, detail={"error": "picnic_reauth_required"})
    except Exception:
        log.exception("Failed to fetch pending orders")
        return PendingOrdersResponse(orders=[], quantity_map={})


@router.get("/orders/recent", response_model=RecentOrdersResponse)
async def get_recent_orders(
    completed: int = Query(2, ge=0, le=5, description="How many delivered orders to include"),
    client: PicnicClientProtocol = Depends(page_picnic),
    _: None = Depends(_require_enabled),
):
    """Upcoming deliveries with slot and live ETA, then the last delivered ones (for voice assistants)."""
    try:
        return await parse_recent_orders(client, completed)
    except PicnicNotConfigured:
        raise HTTPException(status_code=503, detail={"error": "picnic_not_configured"})
    except PicnicReauthRequired:
        raise HTTPException(status_code=503, detail={"error": "picnic_reauth_required"})


# ── Offers ────────────────────────────────────────────────────────────────────

@router.get("/offers", response_model=OffersResponse)
async def get_current_offers(
    client: PicnicClientProtocol = Depends(page_picnic),
    _: None = Depends(_require_enabled),
):
    try:
        return await get_offers(client)
    except PicnicNotConfigured:
        raise HTTPException(status_code=503, detail={"error": "picnic_not_configured"})
    except PicnicReauthRequired:
        raise HTTPException(status_code=503, detail={"error": "picnic_reauth_required"})
    except Exception:
        log.exception("Failed to fetch offers")
        return OffersResponse(offers=[])




# ── Products ──────────────────────────────────────────────────────────────────

@router.post("/stock", response_model=dict[str, int])
async def get_stock(body: StockRequest, db: AsyncSession = Depends(get_db)):
    """Packs in the house by picnic_id, for those that are there. Never asks Picnic."""
    stock, _barcodes = await stock_by_picnic_id(db, body.picnic_ids)
    return stock


@router.get("/products/{picnic_id}", response_model=ProductDetailResponse)
async def get_product_detail(
    picnic_id: str,
    db: AsyncSession = Depends(get_db),
    client: PicnicClientProtocol = Depends(page_picnic),
    _: None = Depends(_require_enabled),
):
    from app.models.tracked_product import TrackedProduct

    try:
        # None when Picnic's page layout isn't parseable
        article = await client.get_article(picnic_id) or {}
    except Exception:
        article = {}

    # Check cart quantity
    cart_quantities = {}
    try:
        raw_cart = await client.get_cart()
        cart_quantities = _parse_cart_quantities(raw_cart)
    except Exception:
        pass

    # Check pending order quantity
    on_order = 0
    try:
        pending = await parse_pending_orders(client)
        on_order = pending.quantity_map.get(picnic_id, 0)
    except Exception:
        pass

    stock, _barcodes = await stock_by_picnic_id(db, [picnic_id])
    cached = await get_product(db, picnic_id)

    # Check subscription
    is_subscribed = False
    tp_result = await db.execute(
        select(TrackedProduct).where(TrackedProduct.picnic_id == picnic_id)
    )
    is_subscribed = tp_result.scalar_one_or_none() is not None

    name = article.get("name", cached.name if cached else "Unknown")
    unit_quantity = article.get("unit_quantity", cached.unit_quantity if cached else None)
    image_id = article.get("image_id", cached.image_id if cached else None)
    price_cents = article.get("display_price", cached.last_price_cents if cached else None)

    # Bündel-Bonus (quantity tiers) lives on the raw product-details page.
    # Best-effort: never fail the whole detail view if this lookup breaks.
    bundles: list[BundleTier] = []
    try:
        page = await client.get_product_page(picnic_id)
        bundles = [BundleTier(**t) for t in parse_bundles(page)]
    except Exception:
        log.debug("bundle lookup failed for %s", picnic_id, exc_info=True)

    return ProductDetailResponse(
        picnic_id=picnic_id,
        name=name,
        unit_quantity=unit_quantity,
        image_id=image_id,
        price_cents=price_cents,
        description=article.get("description"),
        in_cart=cart_quantities.get(picnic_id, 0),
        on_order=on_order,
        inventory_quantity=stock.get(picnic_id, 0),
        is_subscribed=is_subscribed,
        bundles=bundles,
    )
