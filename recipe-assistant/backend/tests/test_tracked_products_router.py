import asyncio

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.main import app
from app.models.inventory import InventoryItem
from app.models.picnic import PicnicEanLink, PicnicProduct
from app.models.tracked_product import TrackedProduct
from app.services import restock_queue
from app.services.groomer import runner
from app.services.picnic.client import get_picnic_client
from tests.conftest import TestingSessionLocal
from tests.fixtures.picnic.fake_client import FakePicnicClient


@pytest.fixture(autouse=True)
def override_picnic_client(monkeypatch):
    fake = FakePicnicClient()
    app.dependency_overrides[get_picnic_client] = lambda: fake
    monkeypatch.setenv("PICNIC_MAIL", "test@example.com")
    monkeypatch.setenv("PICNIC_PASSWORD", "secret")
    monkeypatch.setattr(restock_queue, "RESTOCK_SETTLE_S", 0)
    from app.config import get_settings

    get_settings.cache_clear()
    try:
        yield fake
    finally:
        app.dependency_overrides.pop(get_picnic_client, None)
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_resolve_preview_hit(client: AsyncClient):
    response = await client.post(
        "/api/tracked-products/resolve-preview",
        json={"barcode": "4014400900057"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["resolved"] is True
    assert data["picnic_id"] == "s100"
    assert data["picnic_name"] == "Ja! Vollmilch 1 L"


@pytest.mark.asyncio
async def test_resolve_preview_miss(client: AsyncClient):
    response = await client.post(
        "/api/tracked-products/resolve-preview",
        json={"barcode": "0000000000000"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["resolved"] is False
    assert data["reason"] == "not_in_picnic_catalog"


async def _what_counts() -> tuple[list, list]:
    async with TestingSessionLocal() as db:
        links = await db.execute(select(PicnicEanLink.ean, PicnicEanLink.picnic_id, PicnicEanLink.source))
        products = await db.execute(select(PicnicProduct.picnic_id, PicnicProduct.ean, PicnicProduct.name))
        return sorted(links.all()), sorted(products.all())


@pytest.mark.parametrize("known,seen,reason", [
    (["paired", "miss"], "s7", "cache_hit"),  # a person has paired it since Picnic did not know it
    (["paired"], "s7", "cache_hit"),
    (["equivalent"], "s100", "live_lookup"),  # as the groomer sees it
    (["rule"], "s100", "live_lookup"),  # as a person's rule on it says
])
async def test_a_preview_changes_nothing_that_counts(client: AsyncClient, known, seen, reason):
    ean = "4014400900057"
    rows = {
        "paired": PicnicProduct(picnic_id="s7", ean=ean, name="Butter"),
        "miss": PicnicEanLink(ean=ean, picnic_id=None),
        "equivalent": PicnicEanLink(ean=ean, picnic_id="s7", source="equivalent"),
        "rule": TrackedProduct(barcode=ean, picnic_id="s7", name="Butter", min_quantity=1, target_quantity=2),
    }
    async with TestingSessionLocal() as db:
        db.add_all([rows[name] for name in known])
        await db.commit()
    before = await _what_counts()

    response = await client.post("/api/tracked-products/resolve-preview", json={"barcode": ean})

    assert (response.json()["picnic_id"], response.json()["reason"]) == (seen, reason)
    assert await _what_counts() == before


async def test_a_preview_keeps_what_picnic_says_about_an_unknown_barcode(client: AsyncClient, override_picnic_client):
    for reason in ("live_lookup", "cache_hit"):
        response = await client.post("/api/tracked-products/resolve-preview", json={"barcode": "4014400900057"})
        assert (response.json()["picnic_id"], response.json()["reason"]) == ("s100", reason)
    assert override_picnic_client.gtin_calls == ["4014400900057"]
    assert (await _what_counts())[0] == [("4014400900057", "s100", "gtin")]


@pytest.mark.asyncio
async def test_create_tracked_product(client: AsyncClient):
    response = await client.post(
        "/api/tracked-products",
        json={"barcode": "4014400900057", "min_quantity": 1, "target_quantity": 4},
    )
    assert response.status_code == 201
    data = response.json()
    assert data["barcode"] == "4014400900057"
    assert data["picnic_id"] == "s100"
    assert data["min_quantity"] == 1
    assert data["target_quantity"] == 4
    assert data["current_quantity"] == 0
    assert data["below_threshold"] is True  # qty=0 < min=1


@pytest.mark.asyncio
async def test_create_adds_to_picnic_cart_if_below_threshold(
    client: AsyncClient, override_picnic_client: FakePicnicClient, page_queue
):
    response = await client.post(
        "/api/tracked-products",
        json={"barcode": "4014400900057", "min_quantity": 1, "target_quantity": 4},
    )
    assert response.status_code == 201

    await page_queue.idle()
    # Restock should have called add_product with the full target (4 - 0)
    assert ("s100", 4) in override_picnic_client.added_products


@pytest.mark.asyncio
async def test_create_not_in_picnic_catalog_returns_422(client: AsyncClient):
    response = await client.post(
        "/api/tracked-products",
        json={"barcode": "0000000000000", "min_quantity": 1, "target_quantity": 4},
    )
    assert response.status_code == 422
    # FastAPI wraps HTTPException(detail={...}) into {"detail": {...}}
    detail = response.json()["detail"]
    assert detail["error"] == "picnic_product_not_found"


@pytest.mark.asyncio
async def test_create_target_le_min_returns_422(client: AsyncClient):
    response = await client.post(
        "/api/tracked-products",
        json={"barcode": "4014400900057", "min_quantity": 5, "target_quantity": 3},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_create_duplicate_returns_409(client: AsyncClient):
    payload = {
        "barcode": "4014400900057",
        "min_quantity": 1,
        "target_quantity": 4,
    }
    await client.post("/api/tracked-products", json=payload)
    response = await client.post("/api/tracked-products", json=payload)
    assert response.status_code == 409


@pytest.mark.asyncio
async def test_list_tracked_products_joins_current_quantity(client: AsyncClient):
    # Seed inventory with a quantity
    await client.post(
        "/api/inventory/barcode", json={"barcode": "4014400900057"}
    )
    await client.post(
        "/api/tracked-products",
        json={"barcode": "4014400900057", "min_quantity": 1, "target_quantity": 4},
    )

    response = await client.get("/api/tracked-products")
    assert response.status_code == 200
    items = response.json()
    assert len(items) == 1
    assert items[0]["current_quantity"] == 1
    assert items[0]["below_threshold"] is False  # qty=1 == min=1


@pytest.mark.asyncio
async def test_patch_tracked_product_updates_and_rechecks(
    client: AsyncClient, override_picnic_client: FakePicnicClient, page_queue
):
    # Seed qty=1 inventory and rule min=1 target=2 → not below threshold
    await client.post(
        "/api/inventory/barcode", json={"barcode": "4014400900057"}
    )
    await client.post(
        "/api/tracked-products",
        json={"barcode": "4014400900057", "min_quantity": 1, "target_quantity": 2},
    )
    await page_queue.idle()
    # No cart additions yet (qty=1 >= min=1)
    assert override_picnic_client.added_products == []

    # Raise min_quantity to 3 → now below threshold, check should fire
    response = await client.patch(
        "/api/tracked-products/4014400900057",
        json={"min_quantity": 3, "target_quantity": 5},
    )
    assert response.status_code == 200
    assert response.json()["below_threshold"] is True

    await page_queue.idle()
    # Restock should have added delta = target(5) - current(1) = 4 to cart
    assert ("s100", 4) in override_picnic_client.added_products


@pytest.mark.asyncio
async def test_delete_tracked_product(client: AsyncClient):
    await client.post(
        "/api/tracked-products",
        json={"barcode": "4014400900057", "min_quantity": 1, "target_quantity": 4},
    )
    response = await client.delete("/api/tracked-products/4014400900057")
    assert response.status_code == 200

    listing = await client.get("/api/tracked-products")
    assert listing.json() == []


@pytest.mark.asyncio
async def test_patch_nonexistent_returns_404(client: AsyncClient):
    response = await client.patch(
        "/api/tracked-products/nope", json={"min_quantity": 1, "target_quantity": 2}
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_feature_disabled_returns_503(client: AsyncClient, monkeypatch):
    # Force-empty (env overrides .env) so a populated dev .env can't enable it.
    monkeypatch.setenv("PICNIC_MAIL", "")
    monkeypatch.setenv("PICNIC_PASSWORD", "")
    from app.config import get_settings

    get_settings.cache_clear()

    response = await client.get("/api/tracked-products")
    assert response.status_code == 503
    assert response.json()["detail"]["error"] == "picnic_not_configured"


@pytest.mark.asyncio
async def test_create_synth_barcode_from_picnic_id(client: AsyncClient):
    """Subscribe from store browser: no barcode, just picnic_id + name."""
    response = await client.post(
        "/api/tracked-products",
        json={
            "picnic_id": "s100",
            "name": "Ja! Vollmilch 1 L",
            "min_quantity": 1,
            "target_quantity": 4,
        },
    )
    assert response.status_code == 201
    data = response.json()
    assert data["barcode"] == "picnic:s100"
    assert data["picnic_id"] == "s100"
    assert data["name"] == "Ja! Vollmilch 1 L"
    assert data["min_quantity"] == 1
    assert data["target_quantity"] == 4


@pytest.mark.asyncio
async def test_create_synth_duplicate_returns_409(client: AsyncClient):
    payload = {
        "picnic_id": "s100",
        "name": "Ja! Vollmilch 1 L",
        "min_quantity": 1,
        "target_quantity": 4,
    }
    await client.post("/api/tracked-products", json=payload)
    response = await client.post("/api/tracked-products", json=payload)
    assert response.status_code == 409


@pytest.mark.asyncio
async def test_create_synth_missing_picnic_id_returns_422(client: AsyncClient):
    """barcode=null without picnic_id should fail validation."""
    response = await client.post(
        "/api/tracked-products",
        json={"min_quantity": 1, "target_quantity": 4},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_create_with_real_barcode_still_works(client: AsyncClient):
    """Existing creation path (barcode + Picnic GTIN lookup) must remain unchanged."""
    response = await client.post(
        "/api/tracked-products",
        json={"barcode": "4014400900057", "min_quantity": 1, "target_quantity": 4},
    )
    assert response.status_code == 201
    data = response.json()
    assert data["barcode"] == "4014400900057"
    assert data["picnic_id"] == "s100"


@pytest.mark.asyncio
async def test_reconcile_endpoint_tops_up_and_reports(
    client: AsyncClient, override_picnic_client: FakePicnicClient, page_queue
):
    await client.post(
        "/api/tracked-products",
        json={"picnic_id": "s200", "name": "Spaghetti", "min_quantity": 1, "target_quantity": 2},
    )
    await page_queue.idle()
    # The create path already topped up; empty the cart to simulate a refused add.
    override_picnic_client.cart_items.clear()
    override_picnic_client.added_products.clear()

    response = await client.post("/api/tracked-products/reconcile")

    assert response.status_code == 200
    body = response.json()
    assert body["checked"] == 1
    assert body["added"] == [{"name": "Spaghetti", "quantity": 2}]
    assert body["failed"] == []
    assert override_picnic_client.added_products == [("s200", 2)]


@pytest.mark.asyncio
async def test_read_model_counts_every_ean_of_the_product(client: AsyncClient):
    """A placeholder rule shows the stock scanned under the real EAN."""
    from app.models.inventory import InventoryItem
    from app.models.picnic import PicnicEanLink

    await client.post(
        "/api/tracked-products",
        json={"picnic_id": "s100", "name": "Milch", "min_quantity": 1, "target_quantity": 2},
    )
    async with TestingSessionLocal() as session:
        session.add(InventoryItem(barcode="4014400900057", name="Milch", quantity=3))
        session.add(PicnicEanLink(ean="4014400900057", picnic_id="s100"))
        await session.commit()

    listing = (await client.get("/api/tracked-products")).json()

    assert listing[0]["barcode"] == "picnic:s100"
    assert listing[0]["current_quantity"] == 3
    assert listing[0]["below_threshold"] is False
    assert listing[0]["inventory_barcodes"] == ["4014400900057"]


@pytest.mark.asyncio
async def test_reconcile_while_one_is_running_is_refused(client: AsyncClient):
    from app.services.restock import reconcile_lock

    async with reconcile_lock:
        response = await client.post("/api/tracked-products/reconcile")

    assert response.status_code == 409


async def test_a_reconcile_that_went_through_requests_a_groomer_run(client: AsyncClient, monkeypatch):
    requested: list[str] = []
    monkeypatch.setattr(runner, "request_run", requested.append)

    assert (await client.post("/api/tracked-products/reconcile")).status_code == 200
    assert requested == ["restock"]          # new GTIN misses are new "gilt als" cases

    async def failing(*args, **kwargs):
        raise RuntimeError("Picnic weg")

    monkeypatch.setattr("app.routers.tracked_products.reconcile_all", failing)
    assert (await client.post("/api/tracked-products/reconcile")).status_code == 502
    assert requested == ["restock"]


@pytest.mark.parametrize("method,path,body", [
    ("POST", "", {"barcode": "4014400900057", "min_quantity": 3, "target_quantity": 5}),
    ("PATCH", "/b1", {"min_quantity": 3}),
])
async def test_a_rule_is_stored_before_the_cart_is_read(
    client: AsyncClient, override_picnic_client: FakePicnicClient, page_queue, method, path, body
):
    """Reading it may take half a minute. The answer is the rule as it is now."""
    asked, release = asyncio.Event(), asyncio.Event()

    async def slow_cart():
        asked.set()
        await release.wait()
        return {"items": []}

    override_picnic_client.get_cart = slow_cart
    async with TestingSessionLocal() as db:
        db.add(TrackedProduct(barcode="b1", picnic_id="s900", name="Senf", min_quantity=0, target_quantity=5))
        await db.commit()

    async with asyncio.timeout(5):
        response = await client.request(method, f"/api/tracked-products{path}", json=body)
        await asked.wait()
    data = response.json()
    assert (data["min_quantity"], data["target_quantity"], data["below_threshold"]) == (3, 5, True)
    async with TestingSessionLocal() as db:
        assert (await db.get(TrackedProduct, data["barcode"])).min_quantity == 3
    assert override_picnic_client.added_products == []

    release.set()
    await page_queue.idle()
    assert override_picnic_client.added_products == [(data["picnic_id"], 5)]


@pytest.mark.parametrize("barcode", ["4014400900057", "b9"])
async def test_a_rule_an_app_makes_meanwhile(
    client: AsyncClient, override_picnic_client: FakePicnicClient, barcode
):
    """The page did not know of it: no second one for the product."""
    look = override_picnic_client.get_article_by_gtin

    async def meanwhile(ean):
        async with TestingSessionLocal() as db:
            db.add(TrackedProduct(
                barcode=barcode, picnic_id="s100", name="Vom Handy", min_quantity=1, target_quantity=2
            ))
            await db.commit()
        return await look(ean)

    override_picnic_client.get_article_by_gtin = meanwhile
    response = await client.post(
        "/api/tracked-products", json={"barcode": "4014400900057", "min_quantity": 1, "target_quantity": 4}
    )
    assert response.status_code == 409
    assert response.json()["detail"] == {"error": "already_tracked", "barcode": barcode}
    [rule] = (await client.get("/api/tracked-products")).json()
    assert (rule["name"], rule["target_quantity"]) == ("Vom Handy", 2)


async def test_two_packs_of_one_product_get_one_rule(client: AsyncClient, override_picnic_client: FakePicnicClient):
    """A rule buys, so two would buy twice. Only the placeholder from the store
    may stand next to a real barcode, until it is promoted."""
    milk, other_pack = "4014400900057", "4014400900058"
    override_picnic_client.gtin_lookup[other_pack] = {"id": "s100", "name": "Ja! Vollmilch 1 L"}

    async def make(**which) -> tuple:
        response = await client.post("/api/tracked-products", json={"min_quantity": 1, "target_quantity": 2} | which)
        return response.status_code, response.json().get("detail")

    assert await make(barcode=milk) == (201, None)
    assert await make(barcode=other_pack) == (409, {"error": "already_tracked", "barcode": milk})
    assert await make(picnic_id="s100", name="Milch") == (201, None)
    assert await make(barcode=other_pack) == (409, {"error": "already_tracked", "barcode": milk})
    assert (await client.delete(f"/api/tracked-products/{milk}")).status_code == 200
    assert await make(barcode=other_pack) == (201, None)  # next to the placeholder


async def test_a_rule_on_the_page_for_an_item_without_a_name_yet(client: AsyncClient, override_picnic_client):
    async with TestingSessionLocal() as db:
        db.add(InventoryItem(barcode="4014400900057", name="Unbekanntes Produkt", quantity=1))
        await db.commit()
    response = await client.post(
        "/api/tracked-products", json={"barcode": "4014400900057", "min_quantity": 0, "target_quantity": 2}
    )
    assert response.json()["name"] == "Ja! Vollmilch 1 L"
