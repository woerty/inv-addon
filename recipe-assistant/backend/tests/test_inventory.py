import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.main import app
from app.models.inventory import InventoryItem
from app.models.log import InventoryLog
from app.models.picnic import PicnicEanLink, PicnicProduct
from app.routers.inventory import _opt_picnic_client
from app.services import inventory_ops
from app.services.picnic.catalog import picnic_image_url
from tests.conftest import TestingSessionLocal
from tests.fixtures.picnic.fake_client import FakePicnicClient


@pytest.mark.asyncio
async def test_get_inventory_empty(client: AsyncClient):
    response = await client.get("/api/inventory/")
    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.asyncio
async def test_add_item_by_barcode(client: AsyncClient):
    response = await client.post(
        "/api/inventory/barcode",
        json={"barcode": "4014400900057", "storage_location": None},
    )
    assert response.status_code == 201
    data = response.json()
    assert "message" in data


@pytest.mark.asyncio
async def test_add_duplicate_barcode_increments_quantity(client: AsyncClient):
    await client.post("/api/inventory/barcode", json={"barcode": "1234567890123"})
    await client.post("/api/inventory/barcode", json={"barcode": "1234567890123"})
    response = await client.get("/api/inventory/")
    items = response.json()
    matching = [i for i in items if i["barcode"] == "1234567890123"]
    assert len(matching) == 1
    assert matching[0]["quantity"] == 2


@pytest.mark.asyncio
async def test_update_item_quantity(client: AsyncClient):
    await client.post("/api/inventory/barcode", json={"barcode": "1111111111111"})
    response = await client.put("/api/inventory/1111111111111", json={"quantity": 5})
    assert response.status_code == 200
    inv = await client.get("/api/inventory/")
    matching = [i for i in inv.json() if i["barcode"] == "1111111111111"]
    assert matching[0]["quantity"] == 5


@pytest.mark.asyncio
async def test_update_quantity_to_zero_keeps_the_article(client: AsyncClient):
    """Only DELETE deletes; the page asks before it."""
    await client.post("/api/inventory/barcode", json={"barcode": "2222222222222"})
    response = await client.put("/api/inventory/2222222222222", json={"quantity": 0})
    assert response.status_code == 200
    inv = await client.get("/api/inventory/")
    matching = [i for i in inv.json() if i["barcode"] == "2222222222222"]
    assert [i["quantity"] for i in matching] == [0]

    assert (await client.put("/api/inventory/2222222222222", json={"quantity": -1})).status_code == 422


@pytest.mark.asyncio
async def test_an_amount_set_on_an_old_view_is_refused(client: AsyncClient):
    """Sam saw 3 and sets 2. Chris has taken one meanwhile: nothing of what Sam
    sent is saved, and the answer names what is there now."""
    async with TestingSessionLocal() as db:
        db.add(InventoryItem(barcode="b1", name="Milch", category="Kühlware", quantity=3))
        await db.commit()
    await client.post("/api/inventory/scan-out", json={"barcode": "b1"})
    before = (await client.get("/api/inventory/")).json()

    sent = {"name": "Hafermilch", "category": "Vorrat", "storage_location": "Keller", "include_in_sheet": True}
    response = await client.put("/api/inventory/b1", json={**sent, "quantity": 2, "seen_quantity": 3})
    assert response.status_code == 409
    assert response.json()["detail"] == {
        "error": "Die Menge von „Milch“ ist inzwischen 2. Gespeichert wurde nichts, bitte noch einmal prüfen.",
        "code": "quantity_changed",
    }
    assert (await client.get("/api/inventory/")).json() == before
    async with TestingSessionLocal() as db:
        assert (await db.scalars(select(InventoryLog.action))).all() == ["scan-out"]
        assert (await db.scalar(select(InventoryItem))).groomed_at is None

    # Decided again on what is there now.
    response = await client.put("/api/inventory/b1", json={**sent, "quantity": 1, "seen_quantity": 2})
    assert response.status_code == 200
    [item] = (await client.get("/api/inventory/")).json()
    assert (item["name"], item["quantity"]) == ("Hafermilch", 1)


@pytest.mark.asyncio
async def test_who_does_not_say_what_was_seen_sets_the_amount_as_ever(client: AsyncClient):
    async with TestingSessionLocal() as db:
        db.add(InventoryItem(barcode="b1", name="Milch", quantity=3))
        await db.commit()
    await client.post("/api/inventory/scan-out", json={"barcode": "b1"})
    for body in ({"quantity": 5}, {"quantity": 4, "seen_quantity": None}):
        assert (await client.put("/api/inventory/b1", json=body)).status_code == 200
        [item] = (await client.get("/api/inventory/")).json()
        assert item["quantity"] == body["quantity"]


async def test_update_name_category_and_date(client: AsyncClient):
    await client.post("/api/inventory/barcode", json={"barcode": "2222222222222"})
    url = "/api/inventory/2222222222222"

    async def item() -> dict:
        return next(i for i in (await client.get("/api/inventory/")).json() if i["barcode"] == "2222222222222")

    sent = {"name": " 10 Eier ", "category": "Eier", "expiration_date": "2027-01-05"}
    assert (await client.put(url, json=sent)).status_code == 200
    changed = await item()
    assert (changed["name"], changed["category"], changed["expiration_date"]) == ("10 Eier", "Eier", "2027-01-05")

    # What is not sent stays; an explicit null takes the date away.
    await client.put(url, json={"quantity": 3})
    assert (await item())["expiration_date"] == "2027-01-05"
    await client.put(url, json={"expiration_date": None})
    assert (await item())["expiration_date"] is None

    assert (await client.put(url, json={"name": "  "})).status_code == 400
    assert (await item())["name"] == "10 Eier"
    async with TestingSessionLocal() as db:  # what a person has set, the groomer leaves alone
        assert (await db.scalar(select(InventoryItem))).groomed_at is not None
    # The new name is no amount in the article's history.
    detail = (await client.get("/api/dashboard/product/2222222222222")).json()
    assert [h["quantity_after"] for h in detail["history"]] == [3]


@pytest.mark.asyncio
async def test_delete_item(client: AsyncClient):
    await client.post("/api/inventory/barcode", json={"barcode": "3333333333333"})
    response = await client.delete("/api/inventory/3333333333333")
    assert response.status_code == 200
    inv = await client.get("/api/inventory/")
    matching = [i for i in inv.json() if i["barcode"] == "3333333333333"]
    assert len(matching) == 0


@pytest.mark.asyncio
async def test_remove_decrements_quantity(client: AsyncClient):
    await client.post("/api/inventory/barcode", json={"barcode": "4444444444444"})
    await client.post("/api/inventory/barcode", json={"barcode": "4444444444444"})
    response = await client.post("/api/inventory/remove", json={"barcode": "4444444444444"})
    assert response.status_code == 200
    inv = await client.get("/api/inventory/")
    matching = [i for i in inv.json() if i["barcode"] == "4444444444444"]
    assert matching[0]["quantity"] == 1


@pytest.mark.asyncio
async def test_remove_last_item_deletes(client: AsyncClient):
    await client.post("/api/inventory/barcode", json={"barcode": "5555555555555"})
    response = await client.post("/api/inventory/remove", json={"barcode": "5555555555555"})
    assert response.status_code == 200
    inv = await client.get("/api/inventory/")
    matching = [i for i in inv.json() if i["barcode"] == "5555555555555"]
    assert len(matching) == 0


@pytest.mark.asyncio
async def test_delete_nonexistent_returns_404(client: AsyncClient):
    response = await client.delete("/api/inventory/9999999999999")
    assert response.status_code == 404


# ---- /scan-out endpoint (scanner API contract) ----
#
# See docs/superpowers/specs/2026-04-05-scanner-api-design.md for the contract.
# Response bodies are FLAT (no {"detail": ...} wrapper) so remote terminal
# clients can branch on the `status` field directly.

from app.config import Settings, get_settings
from app.main import app as fastapi_app


def _override_settings_with_token(token: str):
    """Install a settings override for the duration of one test."""
    def _factory():
        return Settings(scanner_token=token)
    fastapi_app.dependency_overrides[get_settings] = _factory


def _clear_settings_override():
    fastapi_app.dependency_overrides.pop(get_settings, None)


@pytest.mark.asyncio
async def test_scan_out_decrements_quantity(client: AsyncClient):
    """200 OK, structured body, deleted=False when qty > 1."""
    await client.post("/api/inventory/barcode", json={"barcode": "6000000000001"})
    await client.post("/api/inventory/barcode", json={"barcode": "6000000000001"})
    await client.post("/api/inventory/barcode", json={"barcode": "6000000000001"})

    response = await client.post("/api/inventory/scan-out", json={"barcode": "6000000000001"})

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["barcode"] == "6000000000001"
    assert body["name"] == "Testprodukt"
    assert body["remaining_quantity"] == 2
    assert body["deleted"] is False


@pytest.mark.asyncio
async def test_scan_out_deletes_last_unit(client: AsyncClient):
    """200 OK, deleted=True, item no longer in inventory."""
    await client.post("/api/inventory/barcode", json={"barcode": "6000000000002"})

    response = await client.post("/api/inventory/scan-out", json={"barcode": "6000000000002"})

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["remaining_quantity"] == 0
    assert body["deleted"] is True

    inv = await client.get("/api/inventory/")
    assert not [i for i in inv.json() if i["barcode"] == "6000000000002"]


@pytest.mark.asyncio
async def test_scan_out_returns_404_for_unknown_barcode(client: AsyncClient):
    """404 with flat body; no {"detail": ...} wrapper."""
    response = await client.post("/api/inventory/scan-out", json={"barcode": "9999999999999"})

    assert response.status_code == 404
    body = response.json()
    assert body["status"] == "not_found"
    assert body["barcode"] == "9999999999999"
    assert "error" in body
    # Make sure we're NOT wrapping in FastAPI's default {"detail": ...}
    assert "detail" not in body


@pytest.mark.asyncio
async def test_scan_out_requires_token_when_configured(client: AsyncClient):
    """With scanner_token set, missing header → 401 with flat body."""
    _override_settings_with_token("supersecret")
    try:
        await client.post("/api/inventory/barcode", json={"barcode": "6000000000003"})

        response = await client.post(
            "/api/inventory/scan-out", json={"barcode": "6000000000003"}
        )

        assert response.status_code == 401
        body = response.json()
        assert body["status"] == "unauthorized"
        assert "error" in body
        assert "detail" not in body
    finally:
        _clear_settings_override()


@pytest.mark.asyncio
async def test_scan_out_accepts_correct_token(client: AsyncClient):
    """With scanner_token set, matching header → 200."""
    _override_settings_with_token("supersecret")
    try:
        await client.post("/api/inventory/barcode", json={"barcode": "6000000000004"})

        response = await client.post(
            "/api/inventory/scan-out",
            json={"barcode": "6000000000004"},
            headers={"X-Scanner-Token": "supersecret"},
        )

        assert response.status_code == 200
        assert response.json()["status"] == "ok"
    finally:
        _clear_settings_override()


@pytest.mark.asyncio
async def test_scan_out_rejects_wrong_token(client: AsyncClient):
    """With scanner_token set, wrong header → 401 (not a timing leak via != comparison)."""
    _override_settings_with_token("supersecret")
    try:
        await client.post("/api/inventory/barcode", json={"barcode": "6000000000005"})

        response = await client.post(
            "/api/inventory/scan-out",
            json={"barcode": "6000000000005"},
            headers={"X-Scanner-Token": "wrong"},
        )

        assert response.status_code == 401
        assert response.json()["status"] == "unauthorized"
    finally:
        _clear_settings_override()


@pytest.mark.asyncio
async def test_scan_out_ignores_token_when_unconfigured(client: AsyncClient):
    """Empty scanner_token → endpoint accepts requests with or without header."""
    # No override: conftest uses default Settings() → scanner_token == ""
    await client.post("/api/inventory/barcode", json={"barcode": "6000000000006"})

    response = await client.post(
        "/api/inventory/scan-out",
        json={"barcode": "6000000000006"},
        headers={"X-Scanner-Token": "arbitrary-value"},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


async def test_scanning_out_an_empty_kept_row_stays_at_zero(client: AsyncClient):
    """A row kept at 0 (an own product, or one with a rule) can't go below."""
    barcode = (await client.post("/api/inventory/custom", json={"name": "Banane"})).json()["barcode"]

    response = await client.post("/api/inventory/scan-out", json={"barcode": barcode})

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok", "barcode": barcode, "name": "Banane", "remaining_quantity": 0, "deleted": False,
    }
    [item] = (await client.get("/api/inventory/")).json()
    assert item["quantity"] == 0
    async with TestingSessionLocal() as db:
        actions = (await db.execute(select(InventoryLog.action))).scalars().all()
    assert actions == ["create-custom"]


# ---- /scan-in endpoint (scanner API contract) ----
#
# See docs/superpowers/specs/2026-04-05-scanner-api-design.md. Parallels
# /scan-out: flat JSON, same auth model, optional storage_location_id that
# references storage_locations.id (not name — scanner clients pick from a
# cached list, auto-create on typo would be wrong).


async def _create_location(client: AsyncClient, name: str) -> int:
    """Create a storage location via the public API and return its id."""
    response = await client.post("/api/storage-locations/", json={"location_name": name})
    assert response.status_code == 201, response.text
    return response.json()["id"]


@pytest.mark.asyncio
async def test_scan_in_creates_new_item_without_location(client: AsyncClient):
    """Unknown barcode, no storage_location_id → 200, created:true, location null."""
    response = await client.post(
        "/api/inventory/scan-in", json={"barcode": "7000000000001"}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["barcode"] == "7000000000001"
    assert body["name"] == "Testprodukt"  # from conftest mock
    assert body["quantity"] == 1
    assert body["storage_location"] is None
    assert body["created"] is True


@pytest.mark.asyncio
async def test_scan_in_creates_new_item_with_location(client: AsyncClient):
    """Unknown barcode + valid id → 200, created:true, storage_location populated."""
    loc_id = await _create_location(client, "Kühlschrank")

    response = await client.post(
        "/api/inventory/scan-in",
        json={"barcode": "7000000000002", "storage_location_id": loc_id},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["created"] is True
    assert body["storage_location"] == {"id": loc_id, "name": "Kühlschrank"}


@pytest.mark.asyncio
async def test_scan_in_increments_existing_quantity(client: AsyncClient):
    """Existing barcode → 200, created:false, quantity +1."""
    await client.post("/api/inventory/scan-in", json={"barcode": "7000000000003"})
    await client.post("/api/inventory/scan-in", json={"barcode": "7000000000003"})

    response = await client.post(
        "/api/inventory/scan-in", json={"barcode": "7000000000003"}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["created"] is False
    assert body["quantity"] == 3


@pytest.mark.asyncio
async def test_scan_in_preserves_existing_location(client: AsyncClient):
    """Existing item has location A; scan-in with location B must not overwrite."""
    loc_a = await _create_location(client, "Speisekammer")
    loc_b = await _create_location(client, "Tiefkühler")

    # First scan sets location A
    await client.post(
        "/api/inventory/scan-in",
        json={"barcode": "7000000000004", "storage_location_id": loc_a},
    )

    # Second scan tries to move to B — should be refused silently,
    # response should echo the item's ACTUAL (still A) location.
    response = await client.post(
        "/api/inventory/scan-in",
        json={"barcode": "7000000000004", "storage_location_id": loc_b},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["created"] is False
    assert body["quantity"] == 2
    assert body["storage_location"] == {"id": loc_a, "name": "Speisekammer"}

    # Double-check DB state via the inventory list
    inv = await client.get("/api/inventory/")
    matching = [i for i in inv.json() if i["barcode"] == "7000000000004"]
    assert len(matching) == 1
    assert matching[0]["storage_location"]["id"] == loc_a


@pytest.mark.asyncio
async def test_scan_in_rejects_unknown_storage_location_id(client: AsyncClient):
    """Non-null storage_location_id that doesn't exist → 400, no state change."""
    response = await client.post(
        "/api/inventory/scan-in",
        json={"barcode": "7000000000005", "storage_location_id": 9999},
    )

    assert response.status_code == 400
    body = response.json()
    assert body["status"] == "invalid_storage_location"
    assert body["storage_location_id"] == 9999
    assert "error" in body
    assert "detail" not in body

    # Ensure no item was created despite the failure
    inv = await client.get("/api/inventory/")
    assert not [i for i in inv.json() if i["barcode"] == "7000000000005"]


async def test_scan_in_rejects_an_unknown_location_also_for_a_known_product(client: AsyncClient):
    """The product would keep its own place, but the scanner's list is out of date."""
    await client.post("/api/inventory/scan-in", json={"barcode": "7000000000008"})

    response = await client.post(
        "/api/inventory/scan-in",
        json={"barcode": "7000000000008", "storage_location_id": 9999},
    )

    assert response.status_code == 400
    assert response.json()["status"] == "invalid_storage_location"
    [item] = (await client.get("/api/inventory/")).json()
    assert item["quantity"] == 1


async def test_scan_in_of_a_product_somebody_else_is_just_adding(client: AsyncClient, monkeypatch):
    """Both find no row and insert one. The second counts up instead of a 500."""
    async def lookup(barcode: str) -> dict:
        async with TestingSessionLocal() as db:
            db.add(InventoryItem(barcode=barcode, name="Vom anderen Scanner", quantity=1))
            await db.commit()
        return {"name": "Testprodukt", "category": "Testkategorie"}

    monkeypatch.setattr("app.routers.inventory.lookup_barcode", lookup)

    response = await client.post("/api/inventory/scan-in", json={"barcode": "7000000000009"})

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok", "barcode": "7000000000009", "name": "Vom anderen Scanner", "quantity": 2,
        "storage_location": None, "created": False,
    }


@pytest.mark.parametrize("before, source", [(None, "gtin"), ("s7", "gtin"), ("s7", "paired"), ("s100", "paired")])
async def test_a_backfill_links_what_it_finds(client: AsyncClient, monkeypatch, before, source):
    """Picnic knows the EAN by now, so its packs count for the product's rule.
    This also repairs a wrong pairing that the reconcile stored before 2.66, in
    the catalog as well, and makes a right one Picnic's word."""
    async with TestingSessionLocal() as db:
        db.add_all([
            InventoryItem(barcode="4014400900057", name="Milch", quantity=1),
            PicnicEanLink(ean="4014400900057", picnic_id=before, source=source),
            PicnicProduct(picnic_id="s7", ean="4014400900057" if before == "s7" else None, name="Butter"),
        ])
        await db.commit()
    monkeypatch.setitem(app.dependency_overrides, _opt_picnic_client, FakePicnicClient)
    assert (await client.post("/api/inventory/backfill-images")).status_code == 200
    async with TestingSessionLocal() as db:
        link = await db.get(PicnicEanLink, "4014400900057")
        assert (link.picnic_id, link.source) == ("s100", "gtin")
        eans = dict((await db.execute(select(PicnicProduct.picnic_id, PicnicProduct.ean))).all())
        assert eans == {"s7": None, "s100": "4014400900057"}


async def test_backfill_images_keeps_nobody_waiting(client: AsyncClient, monkeypatch):
    """Each request to Picnic or a barcode database may take seconds. Whoever
    books meanwhile must get through, and what is found is kept item by item."""
    async with TestingSessionLocal() as db:
        db.add_all([
            InventoryItem(barcode="b1", name="Milch", quantity=1),
            InventoryItem(barcode="b2", name="Brot", quantity=1),
            InventoryItem(barcode="b3", name="Salz", quantity=1),
            InventoryItem(barcode="b4", name="Honig", quantity=1),
            InventoryItem(barcode="b5", name="Senf", quantity=1, image_url="https://off.test/b5.jpg"),
            PicnicProduct(picnic_id="s3", name="Salz", image_id="old"),
            PicnicProduct(picnic_id="s9", name="Quark"),
        ])
        await db.commit()
    asked = []

    async def meanwhile(what: str) -> None:
        asked.append(what)
        async with TestingSessionLocal() as db:
            await inventory_ops.scan_in(db, "b1", lookup=None)
            if what == "search Salz":
                await db.delete(await inventory_ops.item_for_update(db, "b3"))
            await db.commit()

    class Picnic(FakePicnicClient):
        async def gtin_picnic_id(self, ean):
            await meanwhile(f"gtin {ean}")
            return {"b1": "s1", "b3": "s3"}.get(ean)

        async def get_article(self, article_id):
            await meanwhile(f"article {article_id}")
            return {"id": "s1", "name": "Vollmilch"}

        async def search(self, query):
            await meanwhile(f"search {query}")
            picnic_id = {"Vollmilch": "s1", "Salz": "s3", "Quark": "s9"}[query]
            return [{"items": [{"id": picnic_id, "image_id": f"img-{picnic_id}", "display_price": 99}]}]

    async def lookup(barcode: str) -> dict:
        await meanwhile(f"off {barcode}")
        if barcode == "b2":
            raise ValueError("an HTML page instead of JSON")
        return {"name": "x", "category": "y", "image_url": f"https://off.test/{barcode}.jpg"}

    monkeypatch.setitem(app.dependency_overrides, _opt_picnic_client, lambda: Picnic())
    monkeypatch.setattr("app.services.image_backfill.lookup_barcode", lookup)

    response = await client.post("/api/inventory/backfill-images")

    assert asked == [
        "gtin b1", "article s1", "search Vollmilch", "gtin b2", "off b2", "gtin b3", "search Salz", "gtin b4", "off b4",
        "gtin b5", "search Quark",
    ]
    async with TestingSessionLocal() as db:
        items = {i.barcode: i for i in (await db.execute(select(InventoryItem))).scalars()}
        products = {p.picnic_id: p for p in (await db.execute(select(PicnicProduct))).scalars()}
    assert items["b1"].quantity == 1 + len(asked)
    assert {barcode: item.image_url for barcode, item in items.items()} == {
        "b1": picnic_image_url("img-s1"), "b2": None, "b4": "https://off.test/b4.jpg", "b5": "https://off.test/b5.jpg",
    }
    assert (products["s1"].ean, products["s9"].image_id, products["s9"].last_price_cents) == ("b1", "img-s9", 99)
    assert products["s3"].image_id == "img-s3"  # known now, although b3 is gone
    body = response.json()
    assert body["message"] == "6 Produkte nachgeschlagen: 3 Bilder aktualisiert (Inventar: 2, Picnic-Produkte: 1)."
    assert body["diagnostics"] == {
        "total": 5, "inv_total": 5, "inv_updated": 2, "gtin_hit": 2, "gtin_miss": 3, "gtin_err": 0,
        "search_match": 2, "search_no_match": 0, "search_err": 0, "off_hit": 1, "off_miss": 0,
        "tracked_total": 1, "tracked_updated": 1,
    }


async def test_relookup_all_leaves_a_name_a_person_has_just_given(client: AsyncClient, monkeypatch):
    """The databases take seconds for each barcode."""
    async with TestingSessionLocal() as db:
        db.add_all(
            InventoryItem(barcode=code, name="Unbekanntes Produkt", quantity=1) for code in ("b1", "b2", "b3", "b4")
        )
        await db.commit()

    async def lookup(barcode: str) -> dict:
        async with TestingSessionLocal() as db:
            if barcode == "b1":
                (await inventory_ops.item_for_update(db, "b1")).name = "Omas Senf"
            if barcode == "b2":
                await db.delete(await inventory_ops.item_for_update(db, "b2"))
            await db.commit()
        name = "Unbekanntes Produkt" if barcode == "b3" else f"Produkt {barcode}"
        return {"name": name, "category": "Sonstiges"}

    monkeypatch.setattr("app.routers.inventory.lookup_barcode", lookup)

    response = await client.post("/api/inventory/relookup-all")

    assert response.json() == {"message": "1 von 4 Produkten aktualisiert.", "updated": 1}
    async with TestingSessionLocal() as db:
        items = {i.barcode: (i.name, i.category) for i in (await db.execute(select(InventoryItem))).scalars()}
    assert items == {
        "b1": ("Omas Senf", "Unbekannt"), "b3": ("Unbekanntes Produkt", "Unbekannt"), "b4": ("Produkt b4", "Sonstiges"),
    }


async def test_adding_a_barcode_somebody_else_is_just_adding(client: AsyncClient, monkeypatch):
    """The scan page is no worse off than the scanner: it counts up as well."""
    async def lookup(barcode: str) -> dict:
        async with TestingSessionLocal() as db:
            db.add(InventoryItem(barcode=barcode, name="Vom Scanner", quantity=1))
            await db.commit()
        return {"name": "Testprodukt", "category": "Testkategorie"}

    monkeypatch.setattr("app.routers.inventory.lookup_barcode", lookup)

    response = await client.post(
        "/api/inventory/barcode", json={"barcode": "7000000000009", "storage_location": "Keller"}
    )

    assert response.status_code == 201
    assert response.json() == {"message": 'Produkt "Vom Scanner" existierte bereits. Menge um 1 erhöht.'}
    async with TestingSessionLocal() as db:
        assert (await db.scalar(select(InventoryItem))).quantity == 2
        [entry] = (await db.execute(select(InventoryLog))).scalars()
    assert (entry.action, entry.quantity_before, entry.quantity_after) == ("add", 1, 2)


@pytest.mark.asyncio
async def test_scan_in_requires_token_when_configured(client: AsyncClient):
    _override_settings_with_token("supersecret")
    try:
        response = await client.post(
            "/api/inventory/scan-in", json={"barcode": "7000000000006"}
        )
        assert response.status_code == 401
        body = response.json()
        assert body["status"] == "unauthorized"
        assert "detail" not in body
    finally:
        _clear_settings_override()


@pytest.mark.asyncio
async def test_scan_in_accepts_correct_token(client: AsyncClient):
    _override_settings_with_token("supersecret")
    try:
        response = await client.post(
            "/api/inventory/scan-in",
            json={"barcode": "7000000000007"},
            headers={"X-Scanner-Token": "supersecret"},
        )
        assert response.status_code == 200
        assert response.json()["status"] == "ok"
    finally:
        _clear_settings_override()
