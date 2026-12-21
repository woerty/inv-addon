import pytest
from httpx import AsyncClient

from app.services.picnic.client import get_picnic_client
from app.main import app
from tests.fixtures.picnic.fake_client import FakePicnicClient


@pytest.fixture(autouse=True)
def override_picnic_client(monkeypatch):
    fake = FakePicnicClient()
    app.dependency_overrides[get_picnic_client] = lambda: fake
    # Enable feature flag (use either PICNIC_MAIL or PICNIC_EMAIL alias - test both in separate tests if needed)
    monkeypatch.setenv("PICNIC_MAIL", "test@example.com")
    monkeypatch.setenv("PICNIC_PASSWORD", "secret")
    # Clear settings cache
    from app.config import get_settings
    get_settings.cache_clear()
    try:
        yield fake
    finally:
        app.dependency_overrides.pop(get_picnic_client, None)
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_status_enabled(client: AsyncClient):
    response = await client.get("/api/picnic/status")
    assert response.status_code == 200
    data = response.json()
    assert data["enabled"] is True
    assert data["account"]["email"] == "test@example.com"


@pytest.mark.asyncio
async def test_import_fetch_returns_candidates(client: AsyncClient):
    response = await client.post("/api/picnic/import/fetch")
    assert response.status_code == 200
    data = response.json()
    assert len(data["deliveries"]) == 1


@pytest.mark.asyncio
async def test_import_commit_then_refetch_is_empty(client: AsyncClient):
    fetch = await client.post("/api/picnic/import/fetch")
    delivery = fetch.json()["deliveries"][0]
    decisions = [
        {
            "picnic_id": item["picnic_id"],
            "action": "create_new",
            "storage_location": "Küche",
        }
        for item in delivery["items"]
    ]
    commit = await client.post(
        "/api/picnic/import/commit",
        json={"delivery_id": delivery["delivery_id"], "decisions": decisions},
    )
    assert commit.status_code == 200
    assert commit.json()["created"] == 2

    # Dedup: second fetch should return empty
    refetch = await client.post("/api/picnic/import/fetch")
    assert refetch.json()["deliveries"] == []


async def test_get_cart(client, override_picnic_client):
    fake = override_picnic_client
    fake.cart_items = {"s100": 2}
    resp = await client.get("/api/picnic/cart")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_items"] == 2
    assert len(data["items"]) == 1
    assert data["items"][0]["picnic_id"] == "s100"


async def test_cart_add(client, override_picnic_client):
    resp = await client.post("/api/picnic/cart/add", json={"picnic_id": "s100", "count": 3})
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_items"] == 3


async def test_cart_remove(client, override_picnic_client):
    fake = override_picnic_client
    fake.cart_items = {"s100": 5}
    resp = await client.post("/api/picnic/cart/remove", json={"picnic_id": "s100", "count": 2})
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_items"] == 3


async def test_cart_clear(client, override_picnic_client):
    fake = override_picnic_client
    fake.cart_items = {"s100": 5, "s200": 2}
    resp = await client.post("/api/picnic/cart/clear")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_items"] == 0


async def test_get_pending_orders(client, override_picnic_client):
    resp = await client.get("/api/picnic/orders/pending")
    assert resp.status_code == 200
    data = resp.json()
    assert "orders" in data
    assert "quantity_map" in data


async def test_get_recent_orders(client, override_picnic_client):
    # The sample client has one COMPLETED delivery (del-1).
    resp = await client.get("/api/picnic/orders/recent?completed=1")
    assert resp.status_code == 200
    orders = resp.json()["orders"]
    assert [o["delivery_id"] for o in orders] == ["del-1"]
    assert orders[0]["items"]


async def test_get_recent_orders_limits_completed(client, override_picnic_client):
    resp = await client.get("/api/picnic/orders/recent?completed=6")
    assert resp.status_code == 422


async def test_get_offers(client, override_picnic_client):
    from app.services.picnic.offers import _reset_cache
    _reset_cache()
    resp = await client.get("/api/picnic/offers")
    assert resp.status_code == 200
    offers = resp.json()["offers"]
    assert len(offers) == 2
    gouda = next(o for o in offers if o["picnic_id"] == "s100")
    assert gouda["price_cents"] == 143
    assert gouda["original_price_cents"] == 179
    assert gouda["promo_label"] == "20% Rabatt"
    _reset_cache()


async def test_debug_raw_offers_surfaces_decorators(client, override_picnic_client):
    fake = override_picnic_client
    fake.search_results["angebot"] = [
        {
            "items": [
                {
                    "id": "s1",
                    "name": "Angebotsprodukt",
                    "display_price": 199,
                    "decorators": [{"type": "PROMO", "text": "2 für 3,00"}],
                }
            ]
        }
    ]
    resp = await client.get("/api/picnic/debug/raw-offers?q=angebot")
    assert resp.status_code == 200
    data = resp.json()
    # raw, unfiltered passthrough is preserved
    assert data["search"]["raw"][0]["items"][0]["id"] == "s1"
    # convenience view surfaces the decorators we'd otherwise drop
    surfaced = data["search_decorators"][0]
    assert surfaced["decorators"][0]["type"] == "PROMO"
    assert surfaced["decorators"][0]["text"] == "2 für 3,00"
    # cart is always dumped raw too
    assert "cart_raw" in data


async def test_debug_raw_offers_without_query_dumps_cart_only(client, override_picnic_client):
    resp = await client.get("/api/picnic/debug/raw-offers")
    assert resp.status_code == 200
    data = resp.json()
    assert "cart_raw" in data
    assert "search" not in data


async def test_product_detail_includes_bundle_tiers(client, override_picnic_client):
    fake = override_picnic_client
    fake.product_pages["s1026031"] = {
        "body": {"child": {"child": {"children": [
            {
                "id": "product-page-bundles-1",
                "type": "BLOCK",
                "children": [
                    {
                        "id": "s1026031",
                        "child": {
                            "content": {"type": "SELLING_UNIT_TILE", "sellingUnit": {"id": "s1026031"}},
                            "pml": {"component": {"children": [
                                {"type": "PRICE", "price": 199},
                            ]}},
                        },
                    },
                    {
                        "id": "s1079386",
                        "child": {
                            "content": {"type": "SELLING_UNIT_TILE", "sellingUnit": {"id": "s1079386"}},
                            "pml": {"component": {"children": [
                                {"markdown": "#(#b40117)Spare 56 Cent#(#b40117)", "type": "RICH_TEXT"},
                                {"markdown": "#(#b40117)4#(#b40117)", "type": "RICH_TEXT"},
                                {"type": "ICON", "iconKey": "crossSmall"},
                                {"type": "PRICE", "price": 185},
                            ]}},
                        },
                    },
                ],
            }
        ]}}}
    }
    resp = await client.get("/api/picnic/products/s1026031")
    assert resp.status_code == 200
    bundles = resp.json()["bundles"]
    assert len(bundles) == 2
    assert bundles[1] == {
        "picnic_id": "s1079386",
        "quantity": 4,
        "unit_price_cents": 185,
        "total_price_cents": 740,
        "savings_text": "Spare 56 Cent",
    }


async def test_product_detail_without_bundles_is_empty(client, override_picnic_client):
    resp = await client.get("/api/picnic/products/s9999")
    assert resp.status_code == 200
    assert resp.json()["bundles"] == []


# ── Delivery slots / checkout ─────────────────────────────────────────

async def test_get_delivery_slots(client, override_picnic_client):
    fake = override_picnic_client
    fake.delivery_slots_raw = {
        "delivery_slots": [
            {
                "slot_id": "slot-1",
                "window_start": "2026-06-08T15:45:00.000+02:00",
                "window_end": "2026-06-08T17:35:00.000+02:00",
                "cut_off_time": "2026-06-07T23:00:00.000+02:00",
                "is_available": True,
                "selected": True,
                "reserved": True,
                "minimum_order_value": 4500,
            }
        ]
    }
    fake.cart = {"items": [], "total_price": 1099, "selected_slot": {"slot_id": "slot-1"}}
    resp = await client.get("/api/picnic/cart/delivery-slots")
    assert resp.status_code == 200
    data = resp.json()
    assert data["selected_slot_id"] == "slot-1"
    assert data["cart_total_price_cents"] == 1099
    assert data["slots"][0]["minimum_order_value_cents"] == 4500


async def test_set_slot(client, override_picnic_client):
    fake = override_picnic_client
    resp = await client.post("/api/picnic/cart/slot", json={"slot_id": "slot-1"})
    assert resp.status_code == 200
    assert fake.set_slot_calls == ["slot-1"]


async def test_checkout_success(client, override_picnic_client):
    fake = override_picnic_client
    fake.cart = {"items": [], "total_price": 5000, "mts": 42}
    fake.checkout_start_results = [{"order_id": "ord-9", "total_price": 5000}]
    fake.initiate_payment_result = {"transaction_id": "tx-9"}
    fake.status_sequence = ["FINISHED"]
    resp = await client.post("/api/picnic/cart/checkout")
    assert resp.status_code == 200
    data = resp.json()
    assert data["order_id"] == "ord-9"
    assert data["status"] == "FINISHED"


async def test_checkout_failure_returns_409(client, override_picnic_client):
    fake = override_picnic_client
    fake.cart = {"items": [], "total_price": 100, "mts": 42}
    fake.checkout_start_results = [
        {"error": {"code": "MIN_ORDER_VALUE", "message": "Mindestbestellwert nicht erreicht"}}
    ]
    resp = await client.post("/api/picnic/cart/checkout")
    assert resp.status_code == 409


