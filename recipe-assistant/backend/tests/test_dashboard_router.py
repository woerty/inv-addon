from datetime import UTC, datetime, timedelta

from httpx import AsyncClient

from app.models.inventory import InventoryItem, StorageLocation
from app.models.log import InventoryLog
from app.models.tracked_product import TrackedProduct
from app.models.picnic import PicnicProduct


async def _seed(client: AsyncClient):
    from tests.conftest import TestingSessionLocal

    async with TestingSessionLocal() as db:
        loc = StorageLocation(name="Kühlschrank")
        db.add(loc)
        await db.flush()

        milk = InventoryItem(
            barcode="111", name="Milch", quantity=3, category="Milchprodukte",
            storage_location_id=loc.id, is_pinned=True,
        )
        butter = InventoryItem(
            barcode="222", name="Butter", quantity=1, category="Milchprodukte",
            is_pinned=False,
        )
        db.add_all([milk, butter])

        tp = TrackedProduct(
            barcode="222", picnic_id="p222", name="Butter",
            min_quantity=2, target_quantity=4,
        )
        pp = PicnicProduct(picnic_id="p222", name="Butter", last_price_cents=199)
        db.add_all([tp, pp])

        now = datetime.now(UTC)
        logs = [
            InventoryLog(barcode="111", action="remove", details="quantity: 4 \u2192 3", timestamp=now - timedelta(hours=2)),
            InventoryLog(barcode="222", action="restock_auto", details="qty\u21924, cart delta=2", timestamp=now - timedelta(days=3)),
        ]
        db.add_all(logs)
        await db.commit()


async def test_dashboard_summary(client: AsyncClient):
    await _seed(client)
    resp = await client.get("/api/dashboard/summary?days=30")
    assert resp.status_code == 200
    data = resp.json()
    assert "pinned_products" in data
    assert "low_stock" in data
    assert "recent_activity" in data
    assert "consumption_trend" in data
    assert "top_consumers" in data
    assert "categories" in data
    assert "restock_costs" in data
    assert "storage_locations" in data
    assert len(data["pinned_products"]) == 1
    assert data["pinned_products"][0]["name"] == "Milch"
    assert len(data["low_stock"]) == 1
    assert data["low_stock"][0]["barcode"] == "222"


async def test_dashboard_product_detail(client: AsyncClient):
    await _seed(client)
    resp = await client.get("/api/dashboard/product/111?days=30")
    assert resp.status_code == 200
    data = resp.json()
    assert data["barcode"] == "111"
    assert data["current_quantity"] == 3
    assert data["stats"]["total_consumed"] == 1


async def test_dashboard_product_not_found(client: AsyncClient):
    resp = await client.get("/api/dashboard/product/nonexistent?days=30")
    assert resp.status_code == 200
    data = resp.json()
    assert data["current_quantity"] == 0


async def test_dashboard_pin_toggle(client: AsyncClient):
    await _seed(client)
    resp = await client.patch("/api/dashboard/pin/222")
    assert resp.status_code == 200
    assert resp.json()["is_pinned"] is True

    resp = await client.patch("/api/dashboard/pin/222")
    assert resp.status_code == 200
    assert resp.json()["is_pinned"] is False


async def _log(**entry) -> None:
    from tests.conftest import TestingSessionLocal

    async with TestingSessionLocal() as db:
        db.add(InventoryLog(**entry))
        await db.commit()


async def test_activity_times_are_moments(client: AsyncClient):
    """Without an offset the browser takes them for its own local time: where
    the database keeps UTC, a fresh scan was "vor 1 h" in winter."""
    await _log(barcode="111", action="scan-in", details="new item")  # stamped by the database

    entry = (await client.get("/api/dashboard/summary")).json()["recent_activity"][0]

    at = datetime.fromisoformat(entry["timestamp"])
    assert at.utcoffset() == timedelta(0)
    assert abs(datetime.now(UTC) - at) < timedelta(seconds=10)


async def test_activity_names_an_article_that_is_gone(client: AsyncClient):
    """Scanning the last one out deletes the row; the log keeps its name."""
    await _log(barcode="4001", action="scan-out", details="removed last item", name="Naturjoghurt")
    await _log(barcode="4002", action="remove", details="removed last item")  # from before names were kept

    entries = (await client.get("/api/dashboard/summary")).json()["recent_activity"]

    assert {e["barcode"]: e["product_name"] for e in entries} == {"4001": "Naturjoghurt", "4002": "4002"}


async def test_activity_reaches_further_back(client: AsyncClient):
    for number in range(20):
        await _log(barcode=str(number), action="scan-out", quantity_before=2, quantity_after=1)

    entries = (await client.get("/api/dashboard/activity")).json()

    assert [e["barcode"] for e in entries] == [str(n) for n in reversed(range(20))]
    assert (entries[0]["quantity_before"], entries[0]["quantity_after"]) == (2, 1)
    assert len((await client.get("/api/dashboard/activity?limit=5")).json()) == 5


async def test_product_history_times_are_moments(client: AsyncClient):
    await _log(barcode="111", action="scan-in", details="new item")

    history = (await client.get("/api/dashboard/product/111")).json()["history"]

    at = datetime.fromisoformat(history[0]["timestamp"])
    assert at.utcoffset() == timedelta(0)
    assert abs(datetime.now(UTC) - at) < timedelta(seconds=10)
