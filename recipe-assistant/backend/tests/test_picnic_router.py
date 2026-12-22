import pytest
import requests
from httpx import AsyncClient

from app.services import plan_ops
from app.services.picnic import searches
from app.services.picnic.client import PicnicAPIError, get_picnic_client
from app.services.picnic.pacing import pacer
from app.main import app
from app.models.inventory import InventoryItem
from app.models.picnic import PicnicEanLink
from app.services.groomer import runner
from tests.conftest import TestingSessionLocal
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


@pytest.fixture
async def cached_cart(override_picnic_client):
    """The planner has read the cart a moment ago."""
    plan_ops.forget_live_cart()
    async with TestingSessionLocal() as db:
        await plan_ops.cart_and_orders(db, override_picnic_client, enabled=True)
    assert plan_ops.live_cart_fresh()
    yield
    plan_ops.forget_live_cart()


CART_CHANGES = [
    ("add", "add_product", {"picnic_id": "s100", "count": 3}),
    ("remove", "remove_product", {"picnic_id": "s100", "count": 1}),
    ("clear", "clear_cart", None),
    ("slot", "set_delivery_slot", {"slot_id": "slot-1"}),  # Picnic answers with another cart
]


@pytest.mark.parametrize("path, method, body", CART_CHANGES)
async def test_a_changed_cart_is_read_again_for_the_need(client, cached_cart, path, method, body):
    assert (await client.post(f"/api/picnic/cart/{path}", json=body)).status_code == 200
    assert plan_ops.live_cart_fresh() is False


@pytest.mark.parametrize("error", [
    requests.ReadTimeout("Read timed out."),
    requests.JSONDecodeError("Expecting value", "", 0),
    PicnicAPIError("INTERNAL", "Etwas ging schief", status_code=500),       # JSON, but no refusal
], ids=["lost", "broken", "5xx in JSON"])
@pytest.mark.parametrize("path, method, body", CART_CHANGES)
async def test_a_cart_change_without_an_answer_counts_as_one(
    client, override_picnic_client, cached_cart, monkeypatch, path, method, body, error
):
    """And the page says that it is open: after „abgelehnt" somebody would do it again."""
    async def lost(*args, **kwargs):
        raise error

    monkeypatch.setattr(override_picnic_client, method, lost)
    response = await client.post(f"/api/picnic/cart/{path}", json=body)
    assert response.status_code == 502
    assert response.json()["detail"]["error"] == (
        "Picnic hat nicht richtig geantwortet. Vielleicht ist es trotzdem angekommen – bitte im Korb nachsehen.")
    assert plan_ops.live_cart_fresh() is False


@pytest.mark.parametrize("path, method, body", CART_CHANGES)
async def test_a_refused_cart_change_is_still_called_one(
    client, override_picnic_client, monkeypatch, path, method, body
):
    async def refused(*args, **kwargs):
        raise PicnicAPIError("UNAVAILABLE", "Nicht lieferbar")

    monkeypatch.setattr(override_picnic_client, method, refused)
    response = await client.post(f"/api/picnic/cart/{path}", json=body)
    assert (response.status_code, response.json()["detail"]["error"]) == (
        502, "Picnic hat die Anfrage abgelehnt: Nicht lieferbar")


@pytest.mark.parametrize("error", [
    PicnicAPIError("HTTP_403", "Forbidden", status_code=403), requests.ReadTimeout("Read timed out."),
], ids=["block", "lost"])
async def test_a_change_whose_cart_cant_be_read_is_not_called_refused(
    client, override_picnic_client, monkeypatch, error
):
    async def fails():
        raise error

    monkeypatch.setattr(override_picnic_client, "get_cart", fails)
    response = await client.post("/api/picnic/cart/add", json={"picnic_id": "s1", "count": 1})
    assert (response.status_code, response.json()["detail"]["error"]) == (
        502, "Die Änderung ist angekommen, aber der Korb ließ sich danach nicht lesen. Bitte neu laden.")
    assert override_picnic_client.added_products == [("s1", 1)]


# ── The searches ──


async def _search(client, q: str) -> tuple[int, object]:
    response = await client.get("/api/picnic/search", params={"q": q})
    body = response.json()
    return response.status_code, [hit["picnic_id"] for hit in body["results"]] if response.is_success else body


async def test_the_page_sends_picnic_thirty_searches_a_minute(client, override_picnic_client, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(searches, "_clock", lambda: now)
    first = await _search(client, "Suche 0")
    assert first[0] == 200
    for n in range(1, 30):
        now += 1
        assert (await _search(client, f"Suche {n}"))[0] == 200
    assert pacer.search_count(caller_prefix="page") == 30

    too_many = (429, {"detail": {"error":
                "Zu viele Suchen bei Picnic in kurzer Zeit. Bitte in einer Minute noch einmal."}})
    assert await _search(client, "noch eine") == too_many
    assert await _search(client, " SUCHE   0 ") == first            # kept answers don't count
    assert pacer.search_count(caller_prefix="page") == 30

    now = 1060.0                                                    # the first is a minute old
    assert (await _search(client, "noch eine"))[0] == 200
    assert await _search(client, "und noch eine") == too_many


async def test_a_failed_search_counts_and_is_not_kept(client, override_picnic_client, monkeypatch):
    asked = []

    async def search(q):
        asked.append(q)
        raise PicnicAPIError("DOWN", "Gerade nicht", status_code=500)

    monkeypatch.setattr(override_picnic_client, "search", search)
    assert [(await _search(client, "milch"))[0] for _ in range(31)] == [502] * 30 + [429]
    assert len(asked) == 30


@pytest.mark.parametrize("start, status", [
    ({"order_id": "ord-9", "total_price": 5000}, 200),              # Picnic empties the cart
    ({"error": {"code": "MIN_ORDER_VALUE", "message": "Zu wenig"}}, 409),
])
async def test_a_checkout_changes_the_cart_too(client, override_picnic_client, cached_cart, start, status):
    override_picnic_client.checkout_start_results = [start]
    assert (await client.post("/api/picnic/cart/checkout")).status_code == status
    assert plan_ops.live_cart_fresh() is False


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


async def test_stock_by_picnic_product(client, override_picnic_client):
    async with TestingSessionLocal() as db:
        db.add_all([
            InventoryItem(barcode="4001", name="Vollmilch", quantity=2),
            InventoryItem(barcode="4002", name="Vollmilch, anderer Hersteller", quantity=1),
            InventoryItem(barcode="4003", name="Butter", quantity=0),
            PicnicEanLink(ean="4001", picnic_id="s100", source="gtin"),
            PicnicEanLink(ean="4002", picnic_id="s100", source="gtin"),
            PicnicEanLink(ean="4003", picnic_id="s200", source="gtin"),
        ])
        await db.commit()

    resp = await client.post("/api/picnic/stock", json={"picnic_ids": ["s100", "s200", "s300"]})

    assert resp.status_code == 200
    assert resp.json() == {"s100": 3}
    assert (await client.get("/api/picnic/products/s100")).json()["inventory_quantity"] == 3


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


async def test_checkout_without_an_answer_to_the_payment_is_no_error(client, override_picnic_client, monkeypatch):
    async def lost(order_id):
        raise requests.ReadTimeout("Read timed out.")

    override_picnic_client.checkout_start_results = [{"order_id": "ord-9", "total_price": 5000}]
    monkeypatch.setattr(override_picnic_client, "initiate_payment", lost)
    resp = await client.post("/api/picnic/cart/checkout")
    assert (resp.status_code, resp.json()) == (
        200, {"order_id": "ord-9", "status": "PROCESSING", "total_price_cents": 5000})


async def test_checkout_failure_returns_409(client, override_picnic_client):
    fake = override_picnic_client
    fake.cart = {"items": [], "total_price": 100, "mts": 42}
    fake.checkout_start_results = [
        {"error": {"code": "MIN_ORDER_VALUE", "message": "Mindestbestellwert nicht erreicht"}}
    ]
    resp = await client.post("/api/picnic/cart/checkout")
    assert resp.status_code == 409


SHOWN = {"expected_items": {"s100": 2, "s200": 1}, "expected_count": 3, "expected_total_cents": 367,
         "expected_slot_id": "slot-1"}


@pytest.mark.parametrize("body, ordered", [
    (SHOWN, True),
    (SHOWN | {"expected_count": 2}, False),
    (SHOWN | {"expected_items": {"s100": 2, "s300": 1}}, False),  # swapped for one at the same price
    (SHOWN | {"expected_items": {"s100": 1, "s200": 2}}, False),
    (SHOWN | {"expected_total_cents": 366}, False),
    (SHOWN | {"expected_slot_id": "slot-2"}, False),
    ({"expected_total_cents": 366}, False),
    ({}, True),
    (None, True),
])
@pytest.mark.parametrize("slot_in_cart", [True, False])
async def test_checkout_orders_only_what_was_shown(client, override_picnic_client, body, ordered, slot_in_cart):
    fake = override_picnic_client
    fake.cart = {"mts": 42, "items": [
        {"id": "s100", "name": "Milch", "quantity": 2, "price": 109},
        {"id": "s200", "name": "Spaghetti", "quantity": 1, "price": 149},
    ]}
    if slot_in_cart:
        fake.cart["selected_slot"] = {"slot_id": "slot-1"}
    else:  # then the page shows the one marked in the list of slots
        fake.delivery_slots_raw = {"delivery_slots": [{"slot_id": "slot-2"}, {"slot_id": "slot-1", "selected": True}]}
    fake.checkout_start_results = [{"order_id": "ord-1"}]
    resp = await client.post("/api/picnic/cart/checkout", json=body)
    if ordered:
        assert resp.status_code == 200
        assert fake.initiate_payment_calls == ["ord-1"]
    else:
        assert resp.status_code == 409
        assert resp.json()["detail"] == {
            "error": "Der Korb hat sich gerade geändert. Bitte noch einmal ansehen.",
            "code": "cart_changed",
        }
        assert fake.checkout_start_calls == []


@pytest.mark.parametrize("action, reasons", [
    ("skip", []),                         # nothing booked in: nothing for the groomer
    ("create_new", ["delivery"]),         # new rows: category, maybe "gilt als"
    ("match_existing", ["delivery"]),     # a row filled up again counts as in stock
])
async def test_a_booked_in_delivery_requests_one_groomer_run(client: AsyncClient, monkeypatch, action, reasons):
    async with TestingSessionLocal() as db:
        db.add(InventoryItem(barcode="4014400900057", name="Vollmilch", quantity=0))
        await db.commit()
    requested: list[str] = []
    monkeypatch.setattr(runner, "request_run", requested.append)
    if action == "match_existing":
        decisions = [{"picnic_id": "s100", "action": action, "target_barcode": "4014400900057"},
                     {"picnic_id": "s200", "action": "skip"}]
    else:
        decisions = [{"picnic_id": "s100", "action": action}, {"picnic_id": "s200", "action": action}]

    commit = await client.post("/api/picnic/import/commit",
                               json={"delivery_id": "del-1", "decisions": decisions})

    assert commit.status_code == 200, commit.text
    assert requested == reasons            # one call per request, not per row
