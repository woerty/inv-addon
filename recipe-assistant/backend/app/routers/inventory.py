from __future__ import annotations

import hmac
from datetime import UTC, date, datetime

from fastapi import APIRouter, Depends, Header, HTTPException, UploadFile
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import Settings, get_settings
from app.database import get_db
from app.models.inventory import InventoryItem, StorageLocation
from app.models.person import Person
from app.schemas.inventory import (
    BarcodeAddRequest,
    BarcodeRemoveRequest,
    CustomProductCreate,
    InventoryItemResponse,
    InventoryUpdateRequest,
    ScanInRequest,
    ScanOutRequest,
)
from app.services.barcode import lookup_barcode
from app.services.barcode_sheet import render_barcode_sheet
from app.services.custom_products import is_custom_barcode
from app.services.groomer import runner
from app.services.image_backfill import ImageBackfill, get_image_backfill
from app.services.inventory_ops import (
    LocationNotFound,
    ScanInResult,
    UnknownCustomProduct,
    create_custom,
    item_for_update,
    scan_out_one,
)
from app.services.inventory_ops import apply_decrement as _apply_decrement
from app.services.inventory_ops import delete_item as book_delete
from app.services.inventory_ops import log_action as _log_action
from app.services.inventory_ops import scan_in as book_scan_in
from app.services.picnic.catalog import image_urls_by_ean
from app.services.picnic.client import PicnicClientProtocol, get_picnic_client
from app.services.picnic.pacing import page_picnic
from app.services.restock_queue import RestockQueue, get_api_queue

router = APIRouter()


async def _opt_picnic_client() -> PicnicClientProtocol | None:
    """Return the Picnic client if configured, None otherwise."""
    try:
        return page_picnic(get_picnic_client())
    except Exception:
        return None


async def _resolve_storage_location(db: AsyncSession, name: str | None) -> int | None:
    if not name:
        return None
    result = await db.execute(select(StorageLocation).where(StorageLocation.name == name))
    location = result.scalar_one_or_none()
    if location:
        return location.id
    new_loc = StorageLocation(name=name)
    db.add(new_loc)
    await db.flush()
    return new_loc.id


@router.get("/", response_model=list[InventoryItemResponse])
async def get_inventory(
    search: str | None = None,
    sort_by: str = "name",
    order: str = "asc",
    db: AsyncSession = Depends(get_db),
):
    query = select(InventoryItem).options(selectinload(InventoryItem.storage_location))

    if search:
        query = query.where(
            InventoryItem.name.ilike(f"%{search}%")
            | InventoryItem.category.ilike(f"%{search}%")
        )

    allowed_sort = {"name", "quantity", "category", "added_date", "barcode"}
    if sort_by in allowed_sort:
        col = getattr(InventoryItem, sort_by)
        query = query.order_by(col.desc() if order == "desc" else col.asc())

    result = await db.execute(query)
    items = result.scalars().all()

    # Enrich with Picnic product images (highest priority).
    picnic_image_map = await image_urls_by_ean(db, [i.barcode for i in items])

    # Build final image_url: Picnic CDN > stored image_url from barcode lookup.
    for item in items:
        picnic_url = picnic_image_map.get(item.barcode)
        if picnic_url:
            item.image_url = picnic_url  # Picnic wins
        # else: item.image_url is already set from the DB column (OFF, etc.)

    return items


@router.get("/barcode-sheet.pdf")
async def barcode_sheet(db: AsyncSession = Depends(get_db)):
    """Return a printable A4 PDF of Code128 barcodes for flagged items."""
    result = await db.execute(
        select(InventoryItem)
        .where(InventoryItem.include_in_sheet.is_(True))
        .order_by(InventoryItem.name)
    )
    items = result.scalars().all()
    pdf = render_barcode_sheet([(i.barcode, i.name) for i in items])
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=barcode-blatt.pdf"},
    )


@router.post("/relookup/{barcode}")
async def relookup_barcode(barcode: str, db: AsyncSession = Depends(get_db)):
    """Re-lookup a barcode across all providers and update the item."""
    result = await db.execute(
        select(InventoryItem).where(InventoryItem.barcode == barcode)
    )
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail=f"Kein Artikel mit Barcode {barcode} gefunden")

    product = await lookup_barcode(barcode)
    if product["name"] == "Unbekanntes Produkt":
        return {"message": "Kein Ergebnis bei allen Providern gefunden.", "updated": False}

    old_name = item.name
    item.name = product["name"]
    item.category = product["category"]
    item.groomed_at = None  # raw database values: the groomer sorts the row in again
    if product.get("image_url") and not item.image_url:
        item.image_url = product["image_url"]
    await _log_action(
        db, barcode, "update", f"re-lookup: {old_name} → {product['name']}", name=item.name
    )
    await db.commit()
    runner.request_run("relookup")
    return {"message": f'Aktualisiert: "{product["name"]}"', "updated": True}


@router.post("/relookup-all")
async def relookup_all_unknown(db: AsyncSession = Depends(get_db)):
    """Re-lookup all items named 'Unbekanntes Produkt'."""
    result = await db.execute(
        select(InventoryItem.barcode).where(InventoryItem.name == "Unbekanntes Produkt")
    )
    barcodes = result.scalars().all()
    if not barcodes:
        return {"message": "Keine unbekannten Produkte gefunden.", "updated": 0}

    updated = 0
    for barcode in barcodes:
        product = await lookup_barcode(barcode)
        if product["name"] == "Unbekanntes Produkt":
            continue
        item = await item_for_update(db, barcode)
        # Not when it is gone, or a person has named it while the databases were asked.
        if item is not None and item.name == "Unbekanntes Produkt":
            item.name = product["name"]
            item.category = product["category"]
            item.groomed_at = None  # raw database values: the groomer sorts the row in again
            if product.get("image_url") and not item.image_url:
                item.image_url = product["image_url"]
            updated += 1
        await db.commit()  # lets go of the row before the next lookup

    if updated:
        runner.request_run("relookup")
    return {"message": f"{updated} von {len(barcodes)} Produkten aktualisiert.", "updated": updated}


@router.post("/backfill-images")
async def backfill_images(
    picnic: PicnicClientProtocol | None = Depends(_opt_picnic_client),
    backfill: ImageBackfill = Depends(get_image_backfill),
):
    """Fetch images for inventory items + catalog products without images, in the
    background: Picnic first, OFF/UPCitemdb for what it does not know.

    Answers within seconds how far that is; see app.services.image_backfill.
    """
    return await backfill.press(picnic)


@router.post("/custom", status_code=201, response_model=InventoryItemResponse)
async def create_custom_product(
    req: CustomProductCreate,
    db: AsyncSession = Depends(get_db),
):
    """Create a user-defined product with an auto-assigned EIGEN- barcode."""
    item = await create_custom(
        db,
        name=req.name,
        quantity=req.quantity,
        category=req.category,
        location_id=await _resolve_storage_location(db, req.storage_location),
    )
    await db.commit()
    runner.request_run("custom")

    result = await db.execute(
        select(InventoryItem)
        .options(selectinload(InventoryItem.storage_location))
        .where(InventoryItem.barcode == item.barcode)
    )
    return result.scalar_one()


@router.post("/barcode", status_code=201)
async def add_item_by_barcode(
    req: BarcodeAddRequest,
    db: AsyncSession = Depends(get_db),
):
    try:
        return await _add_one(db, req)
    except IntegrityError:
        # The scanner or an app has just added the same new product.
        await db.rollback()
        return await _add_one(db, req)


async def _add_one(db: AsyncSession, req: BarcodeAddRequest) -> dict[str, str]:
    existing = await item_for_update(db, req.barcode)

    if existing:
        before = max(existing.quantity, 0)  # as in inventory_ops.scan_in
        existing.quantity = before + 1
        await _log_action(
            db, req.barcode, "add", f"quantity: {before} → {existing.quantity}",
            name=existing.name, before=before, after=existing.quantity,
        )
        await db.commit()
        return {"message": f'Produkt "{existing.name}" existierte bereits. Menge um 1 erhöht.'}

    if is_custom_barcode(req.barcode):
        raise HTTPException(
            status_code=404,
            detail="Unbekanntes eigenes Produkt — bitte erst anlegen",
        )

    product = await lookup_barcode(req.barcode)
    location_id = await _resolve_storage_location(db, req.storage_location)

    item = InventoryItem(
        barcode=req.barcode,
        name=product["name"],
        quantity=1,
        category=product["category"],
        image_url=product.get("image_url"),
        storage_location_id=location_id,
        expiration_date=req.expiration_date,
    )
    db.add(item)
    await _log_action(db, req.barcode, "add", name=item.name, before=0, after=1)
    await db.commit()
    runner.request_run("barcode")
    return {"message": f'Artikel "{product["name"]}" hinzugefügt!'}


@router.post("/remove")
async def remove_item_by_barcode(
    req: BarcodeRemoveRequest,
    db: AsyncSession = Depends(get_db),
    restock: RestockQueue = Depends(get_api_queue),
):
    item = await item_for_update(db, req.barcode)
    if not item:
        raise HTTPException(status_code=404, detail=f"Kein Artikel mit Barcode {req.barcode} gefunden")

    if item.quantity <= 0:  # a kept row stops at 0, as in inventory_ops.scan_out_one
        item.quantity = 0
        await db.commit()
        restock.note(req.barcode)
        return {"message": f'Produkt "{item.name}" war schon leer. Verbleibend: 0'}

    old_qty = item.quantity
    new_qty = old_qty - 1
    deleted = await _apply_decrement(
        db,
        item,
        new_qty,
        action="remove" if new_qty > 0 else "delete",
        log_details=(
            f"quantity: {old_qty} → {new_qty}"
            if new_qty > 0
            else "removed last item"
        ),
    )
    await db.commit()
    restock.note(req.barcode)
    if deleted:
        return {"message": f"Produkt mit Barcode {req.barcode} wurde entfernt."}
    return {"message": f"Produkt um 1 reduziert. Verbleibend: {new_qty}"}


def _check_scanner_token(
    provided: str | None, configured: str
) -> JSONResponse | None:
    """Return a 401 JSONResponse if the token check fails, else None.

    Matches the scanner API contract's optional shared-secret auth:
    - Empty `configured` → auth is disabled, always passes.
    - Non-empty `configured` → header must match, constant-time comparison.
    """
    if not configured:
        return None
    if not provided or not hmac.compare_digest(provided, configured):
        return JSONResponse(
            status_code=401,
            content={
                "status": "unauthorized",
                "error": "Invalid or missing X-Scanner-Token",
            },
        )
    return None


@router.post("/scan-out")
async def scan_out(
    req: ScanOutRequest,
    x_scanner_token: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
    db: AsyncSession = Depends(get_db),
    restock: RestockQueue = Depends(get_api_queue),
):
    """Decrement inventory by one for a scanned barcode. The rule is checked
    after the answer: the scanner gives up after 5 s and scans again.

    Contract: docs/superpowers/specs/2026-04-05-scanner-api-design.md.
    All response bodies are flat JSON (no FastAPI {"detail": ...} wrapper)
    so remote terminal clients can branch on the `status` field directly.
    """
    auth_fail = _check_scanner_token(x_scanner_token, settings.scanner_token)
    if auth_fail is not None:
        return auth_fail

    result = await scan_out_one(db, req.barcode)
    if result is None:
        return JSONResponse(
            status_code=404,
            content={
                "status": "not_found",
                "barcode": req.barcode,
                "error": "Kein Artikel mit diesem Barcode im Inventar",
            },
        )
    await db.commit()
    restock.note(req.barcode)
    return {
        "status": "ok",
        "barcode": req.barcode,
        "name": result.name,
        "remaining_quantity": result.remaining_quantity,
        "deleted": result.deleted,
    }


@router.post("/scan-in")
async def scan_in(
    req: ScanInRequest,
    x_scanner_token: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
    db: AsyncSession = Depends(get_db),
):
    """Add-by-barcode for scanner clients with structured response.

    Contract: docs/superpowers/specs/2026-04-05-scanner-api-design.md.
    Parallels /scan-out: flat JSON, same auth model. Takes a
    storage_location_id (int, references storage_locations.id) rather
    than a name — scanner clients pick from a cached list, so a typo
    should 400 instead of silently creating a new location.
    """
    auth_fail = _check_scanner_token(x_scanner_token, settings.scanner_token)
    if auth_fail is not None:
        return auth_fail

    async def book() -> ScanInResult:
        # An unknown place is refused before anything is booked, also for a
        # product that would keep its own: the scanner's list is out of date.
        location_id = req.storage_location_id
        if location_id is not None and await db.get(StorageLocation, location_id) is None:
            raise LocationNotFound(location_id)
        booked = await book_scan_in(db, req.barcode, location_id=location_id, lookup=lookup_barcode)
        await db.commit()
        return booked

    try:
        try:
            booked = await book()
        except IntegrityError:
            # Another scanner or an app has just added the same new product.
            await db.rollback()
            booked = await book()
    except LocationNotFound:
        return JSONResponse(
            status_code=400,
            content={
                "status": "invalid_storage_location",
                "storage_location_id": req.storage_location_id,
                "error": f"Lagerort mit ID {req.storage_location_id} existiert nicht",
            },
        )
    except UnknownCustomProduct:
        return JSONResponse(
            status_code=404,
            content={
                "status": "unknown_custom_product",
                "barcode": req.barcode,
                "error": "Unbekanntes eigenes Produkt — bitte erst anlegen",
            },
        )
    if booked.created:
        runner.request_run("barcode")

    # The place the item is at, which may differ from the requested one.
    item, place = booked.item, booked.item.storage_location
    return {
        "status": "ok",
        "barcode": req.barcode,
        "name": item.name,
        "quantity": item.quantity,
        "storage_location": {"id": place.id, "name": place.name} if place is not None else None,
        "created": booked.created,
    }


@router.put("/{barcode}")
async def update_item(
    barcode: str,
    req: InventoryUpdateRequest,
    db: AsyncSession = Depends(get_db),
    restock: RestockQueue = Depends(get_api_queue),
):
    item = await item_for_update(db, barcode)
    if not item:
        raise HTTPException(status_code=404, detail=f"Kein Artikel mit Barcode {barcode} gefunden")

    if req.seen_quantity is not None and req.seen_quantity != item.quantity:
        raise HTTPException(
            status_code=409,
            detail={
                "error": f"Die Menge von „{item.name}“ ist inzwischen {item.quantity}. "
                "Gespeichert wurde nichts, bitte noch einmal prüfen.",
                "code": "quantity_changed",
            },
        )

    name = req.name.strip() if req.name is not None else item.name
    if not name:
        raise HTTPException(status_code=400, detail="Der Name darf nicht leer sein.")
    category = (req.category or "").strip() or item.category
    if (name, category) != (item.name, item.category):
        # The groomer leaves alone what a person has set.
        item.groomed_at = datetime.now(UTC).replace(tzinfo=None)
    if name != item.name:
        await _log_action(db, barcode, "update", f"umbenannt: {item.name} → {name}", name=name)
    item.name, item.category = name, category

    went_down = False
    if req.quantity is not None:
        old_qty = item.quantity
        if req.quantity < old_qty:
            # Decrement path: the restock check follows the commit. An amount
            # set to 0 keeps the row; only DELETE deletes.
            went_down = True
            await _apply_decrement(
                db,
                item,
                req.quantity,
                action="update",
                log_details=f"quantity: {old_qty} → {req.quantity}",
                keep=True,
            )
        else:
            # Non-decrement (increment or no-op on quantity): no restock
            # check, no delete rule — simple assignment.
            item.quantity = req.quantity
            await _log_action(
                db, barcode, "update", f"quantity: {old_qty} → {req.quantity}",
                name=item.name, before=old_qty, after=req.quantity,
            )

    if req.storage_location is not None:
        item.storage_location_id = await _resolve_storage_location(db, req.storage_location)

    if "expiration_date" in req.model_fields_set:
        item.expiration_date = req.expiration_date

    if req.include_in_sheet is not None:
        item.include_in_sheet = req.include_in_sheet

    await db.commit()
    if went_down:
        restock.note(barcode)
    return {"message": f"Artikel mit Barcode {barcode} aktualisiert."}


@router.delete("/{barcode}")
async def delete_item(
    barcode: str,
    db: AsyncSession = Depends(get_db),
    restock: RestockQueue = Depends(get_api_queue),
):
    item = await item_for_update(db, barcode)
    if not item:
        raise HTTPException(status_code=404, detail=f"Kein Artikel mit Barcode {barcode} gefunden")

    await book_delete(db, item)
    await db.commit()
    restock.note(barcode)  # gone is short as well, if there is a rule
    return {"message": f"Artikel mit Barcode {barcode} wurde gelöscht."}


@router.get("/export")
async def export_data(db: AsyncSession = Depends(get_db)):
    """Export all inventory data as JSON for backup."""
    items_result = await db.execute(
        select(InventoryItem).options(selectinload(InventoryItem.storage_location))
    )
    items = items_result.scalars().all()

    locations_result = await db.execute(select(StorageLocation))
    locations = locations_result.scalars().all()

    persons_result = await db.execute(select(Person))
    persons = persons_result.scalars().all()

    export = {
        "version": "2.0",
        "inventory": [
            {
                "barcode": item.barcode,
                "name": item.name,
                "quantity": item.quantity,
                "category": item.category,
                "storage_location": item.storage_location.name if item.storage_location else None,
                "expiration_date": item.expiration_date.isoformat() if item.expiration_date else None,
            }
            for item in items
        ],
        "storage_locations": [loc.name for loc in locations],
        "persons": [
            {"name": p.name, "preferences": p.preferences}
            for p in persons
        ],
    }
    return JSONResponse(content=export)


@router.post("/import")
async def import_data(
    db: AsyncSession = Depends(get_db),
    restock: RestockQueue = Depends(get_api_queue),
    file: UploadFile = ...,
):
    """Import inventory data from JSON backup. Merges with existing data."""
    import json

    content = await file.read()
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Ungültige JSON Datei")

    imported_count = 0
    imported_barcodes: list[str] = []

    # Import storage locations
    for loc_name in data.get("storage_locations", []):
        result = await db.execute(select(StorageLocation).where(StorageLocation.name == loc_name))
        if not result.scalar_one_or_none():
            db.add(StorageLocation(name=loc_name))

    await db.flush()

    # Import persons
    for person_data in data.get("persons", []):
        result = await db.execute(select(Person).where(Person.name == person_data["name"]))
        existing = result.scalar_one_or_none()
        if existing:
            existing.preferences = person_data.get("preferences", "")
        else:
            db.add(Person(name=person_data["name"], preferences=person_data.get("preferences", "")))

    # Import inventory items
    for item_data in data.get("inventory", []):
        from datetime import date

        result = await db.execute(
            select(InventoryItem).where(InventoryItem.barcode == item_data["barcode"])
        )
        existing = result.scalar_one_or_none()

        location_id = None
        if item_data.get("storage_location"):
            loc_result = await db.execute(
                select(StorageLocation).where(StorageLocation.name == item_data["storage_location"])
            )
            loc = loc_result.scalar_one_or_none()
            if loc:
                location_id = loc.id

        exp_date = None
        if item_data.get("expiration_date"):
            exp_date = date.fromisoformat(item_data["expiration_date"])

        if existing:
            name = item_data.get("name", existing.name)
            category = item_data.get("category", existing.category)
            if (name, category) != (existing.name, existing.category):
                existing.groomed_at = None  # the groomer sorts the row in again
            existing.quantity = item_data.get("quantity", existing.quantity)
            existing.name = name
            existing.category = category
            existing.storage_location_id = location_id
            existing.expiration_date = exp_date
            imported_barcodes.append(existing.barcode)
        else:
            db.add(InventoryItem(
                barcode=item_data["barcode"],
                name=item_data.get("name", "Unbekannt"),
                quantity=item_data.get("quantity", 1),
                category=item_data.get("category", "Unbekannt"),
                storage_location_id=location_id,
                expiration_date=exp_date,
            ))
            imported_barcodes.append(item_data["barcode"])
        imported_count += 1

    await db.commit()
    # Tracked-product rules survive backup/restore but the import overwrote
    # quantities without going through _apply_decrement, so the auto-restock
    # trigger was never fired. Re-check each imported barcode against its
    # rule so anything that ended up below threshold gets queued.
    for barcode in imported_barcodes:
        restock.note(barcode)
    runner.request_run("import")
    return {"message": f"{imported_count} Artikel importiert."}
