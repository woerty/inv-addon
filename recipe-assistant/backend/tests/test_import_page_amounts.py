"""The page's import: a line for another product's item, and packs scanned in before."""
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.main import app
from app.models.inventory import InventoryItem
from app.models.log import InventoryLog
from app.models.picnic import PicnicEanLink
from app.services.picnic.client import get_picnic_client
from tests.conftest import TestingSessionLocal

CAME = (datetime.now(UTC) - timedelta(hours=2)).isoformat()


def delivery(*lines):
    return {"delivery_id": "d1", "status": "COMPLETED", "delivery_time": {"start": CAME, "end": CAME},
            "orders": [{"items": [{"price": 119 * n, "items": [
                {"id": pid, "name": name, "unit_quantity": "1 l", "image_ids": [],
                 "decorators": [{"type": "QUANTITY", "quantity": n}]}]} for pid, name, n in lines]}]}


@pytest.fixture
def picnic(monkeypatch):
    from app.config import get_settings
    monkeypatch.setenv("PICNIC_MAIL", "a@example.org")
    monkeypatch.setenv("PICNIC_EMAIL", "a@example.org")
    monkeypatch.setenv("PICNIC_PASSWORD", "x")
    get_settings.cache_clear()
    client = AsyncMock()
    client.get_deliveries.return_value = [{"delivery_id": "d1", "status": "COMPLETED"}]
    app.dependency_overrides[get_picnic_client] = lambda: client
    yield client
    app.dependency_overrides.pop(get_picnic_client, None)


async def page_books(client):
    """What ReviewCard preselects and "Einbuchen" sends, without a tap in between."""
    item = (await client.post("/api/picnic/import/fetch")).json()["deliveries"][0]["items"][0]
    sure = item["best_confidence"] >= 92
    decision = {"picnic_id": item["picnic_id"], "action": "match_existing" if sure else "skip",
                "target_barcode": item["match_suggestions"][0]["inventory_barcode"] if sure else None}
    answer = await client.post("/api/picnic/import/commit", json={"delivery_id": "d1", "decisions": [decision]})
    assert answer.status_code == 200, answer.text
    return decision


async def stock():
    async with TestingSessionLocal() as db:
        return dict((await db.execute(select(InventoryItem.barcode, InventoryItem.quantity))).all())


async def test_item_of_another_product(client, picnic):
    picnic.get_delivery.return_value = delivery(("s15", "H-Milch 1,5% Fett", 3))
    async with TestingSessionLocal() as db:
        db.add(InventoryItem(barcode="4000000000035", name="H-Milch 3,5% Fett", quantity=2, category="x"))
        db.add(PicnicEanLink(ean="4000000000035", picnic_id="s35", source="paired",
                             checked_at=datetime.now(UTC).replace(tzinfo=None)))
        await db.commit()
    await page_books(client)
    async with TestingSessionLocal() as db:
        link = await db.get(PicnicEanLink, "4000000000035")
        assert link.picnic_id == "s35"
    assert (await stock())["4000000000035"] == 2


async def test_packs_scanned_in_before(client, picnic):
    picnic.get_delivery.return_value = delivery(("s35", "H-Milch 3,5% Fett", 3))
    async with TestingSessionLocal() as db:
        db.add(InventoryItem(barcode="4000000000035", name="H-Milch 3,5% Fett", quantity=2, category="x"))
        db.add(PicnicEanLink(ean="4000000000035", picnic_id="s35", source="paired",
                             checked_at=datetime.now(UTC).replace(tzinfo=None)))
        await db.commit()
    for _ in range(3):
        assert (await client.post("/api/inventory/scan-in", json={"barcode": "4000000000035"})).status_code == 200
    await page_books(client)
    assert (await stock())["4000000000035"] == 5


async def test_only_the_deliveries_of_late_are_asked_for(client, picnic):
    """A household that scans everything in never marks a delivery as imported."""
    def stub(n, days, key="delivery_time", start="start"):
        return {"delivery_id": f"d{n}", "status": "COMPLETED",
                key: {start: (datetime.now(UTC) - timedelta(days=days)).isoformat()}}
    picnic.get_deliveries.return_value = [
        stub(1, 1), stub(2, 13, "slot", "window_start"), stub(3, 15), stub(4, 16, "slot", "window_start"), stub(5, 700)]
    picnic.get_delivery.side_effect = lambda i: {**delivery(("s1", "Reis", 1)), "delivery_id": i}
    answer = (await client.post("/api/picnic/import/fetch")).json()
    assert [d["delivery_id"] for d in answer["deliveries"]] == ["d1", "d2"]
    assert picnic.get_delivery.await_count == 2


async def test_at_most_five_deliveries_are_asked_for(client, picnic):
    picnic.get_deliveries.return_value = [{"delivery_id": f"d{n}", "status": "COMPLETED"} for n in range(9)]
    picnic.get_delivery.side_effect = lambda i: {**delivery(("s1", "Reis", 1)), "delivery_id": i}
    answer = (await client.post("/api/picnic/import/fetch")).json()
    assert [d["delivery_id"] for d in answer["deliveries"]] == [f"d{n}" for n in range(5)]
    assert picnic.get_delivery.await_count == 5
