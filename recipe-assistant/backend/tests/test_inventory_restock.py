"""Integration tests for the restock trigger firing through inventory
decrement paths. Covers scan-out, /remove, PUT /{barcode} (manual
quantity edit) and DELETE. Each test seeds a TrackedProduct directly in the DB
because the /api/tracked-products/* router is added in a later task.

Without a configured Picnic client the restock queue adds nothing, and most
tests don't wait for it. They verify:
  - Inventory row behavior (zombie/delete, quantity changes) is correct.
  - HTTP responses are correct.
  - The restock path does not crash or break the response when no Picnic
    client is available.
"""

import asyncio
import logging
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.config import Settings
from app.main import app
from app.models.inventory import InventoryItem
from app.models.log import InventoryLog
from app.models.tracked_product import TrackedProduct
from app.services import restock_queue
from tests.conftest import TestingSessionLocal


async def _seed(*, barcode: str, quantity: int, tracked: bool = True) -> None:
    async with TestingSessionLocal() as session:
        session.add(InventoryItem(barcode=barcode, name="Milch", quantity=quantity))
        if tracked:
            session.add(
                TrackedProduct(
                    barcode=barcode,
                    picnic_id="s100",
                    name="Ja! Vollmilch 1 L",
                    min_quantity=2,
                    target_quantity=5,
                )
            )
        await session.commit()


async def _inventory_row(barcode: str) -> InventoryItem | None:
    async with TestingSessionLocal() as session:
        result = await session.execute(
            select(InventoryItem).where(InventoryItem.barcode == barcode)
        )
        return result.scalar_one_or_none()


@pytest.mark.asyncio
async def test_scan_out_below_threshold_returns_correct_qty(client: AsyncClient):
    await _seed(barcode="b1", quantity=3)

    response = await client.post("/api/inventory/scan-out", json={"barcode": "b1"})
    assert response.status_code == 200
    assert response.json()["remaining_quantity"] == 2

    response = await client.post("/api/inventory/scan-out", json={"barcode": "b1"})
    assert response.status_code == 200
    assert response.json()["remaining_quantity"] == 1


@pytest.mark.asyncio
async def test_scan_out_last_item_keeps_zombie_row_when_tracked(client: AsyncClient):
    await _seed(barcode="b1", quantity=1)

    response = await client.post("/api/inventory/scan-out", json={"barcode": "b1"})
    assert response.status_code == 200
    assert response.json()["remaining_quantity"] == 0
    assert response.json()["deleted"] is False  # tracked → keep row

    row = await _inventory_row("b1")
    assert row is not None
    assert row.quantity == 0


@pytest.mark.asyncio
async def test_scan_out_last_item_still_deletes_when_not_tracked(client: AsyncClient):
    await _seed(barcode="b2", quantity=1, tracked=False)

    response = await client.post("/api/inventory/scan-out", json={"barcode": "b2"})
    assert response.status_code == 200
    assert response.json()["deleted"] is True

    assert await _inventory_row("b2") is None


@pytest.mark.asyncio
async def test_remove_endpoint_decrements_inventory(client: AsyncClient):
    await _seed(barcode="b1", quantity=2)

    response = await client.post("/api/inventory/remove", json={"barcode": "b1"})
    assert response.status_code == 200

    row = await _inventory_row("b1")
    assert row is not None
    assert row.quantity == 1


@pytest.mark.asyncio
async def test_remove_last_item_keeps_zombie_when_tracked(client: AsyncClient):
    await _seed(barcode="b1", quantity=1)

    response = await client.post("/api/inventory/remove", json={"barcode": "b1"})
    assert response.status_code == 200

    row = await _inventory_row("b1")
    assert row is not None
    assert row.quantity == 0


@pytest.mark.asyncio
async def test_put_quantity_edit_below_threshold_updates_inventory(client: AsyncClient):
    await _seed(barcode="b1", quantity=5)

    response = await client.put("/api/inventory/b1", json={"quantity": 1})
    assert response.status_code == 200

    row = await _inventory_row("b1")
    assert row is not None
    assert row.quantity == 1


@pytest.mark.asyncio
async def test_put_quantity_to_zero_keeps_zombie_when_tracked(client: AsyncClient):
    await _seed(barcode="b1", quantity=5)

    response = await client.put("/api/inventory/b1", json={"quantity": 0})
    assert response.status_code == 200

    row = await _inventory_row("b1")
    assert row is not None
    assert row.quantity == 0


@pytest.mark.asyncio
async def test_put_quantity_increase_does_not_crash(client: AsyncClient):
    await _seed(barcode="b1", quantity=3)

    response = await client.put("/api/inventory/b1", json={"quantity": 10})
    assert response.status_code == 200

    row = await _inventory_row("b1")
    assert row is not None
    assert row.quantity == 10


@pytest.mark.asyncio
async def test_scan_in_into_zombie_revives_row(client: AsyncClient):
    await _seed(barcode="b1", quantity=1)
    # Trigger a zombie
    await client.post("/api/inventory/scan-out", json={"barcode": "b1"})

    # Scan back in — inventory row revives
    response = await client.post(
        "/api/inventory/scan-in", json={"barcode": "b1", "storage_location_id": None}
    )
    assert response.status_code == 200

    row = await _inventory_row("b1")
    assert row is not None
    assert row.quantity == 1  # zombie revived, not recreated


@pytest.mark.asyncio
async def test_delete_endpoint_triggers_restock_check(client: AsyncClient, page_queue, monkeypatch):
    """DELETE /{barcode} on a tracked product must have its rule checked with
    a quantity of 0 — without this fix, explicit-delete bypassed auto-restock.
    """
    from tests.fixtures.picnic.fake_client import FakePicnicClient

    fake = FakePicnicClient()
    monkeypatch.setattr(restock_queue, "RESTOCK_SETTLE_S", 0)
    monkeypatch.setattr(page_queue, "_picnic_factory", lambda: fake)

    await _seed(barcode="b1", quantity=1)  # tracked: min=2, target=5

    response = await client.delete("/api/inventory/b1")
    assert response.status_code == 200

    # Inventory row gone (explicit delete intent preserved)
    assert await _inventory_row("b1") is None
    # Picnic cart got the target quantity
    await page_queue.idle()
    assert fake.added_products == [("s100", 5)]


@pytest.mark.asyncio
async def test_delete_endpoint_without_tracked_rule_no_restock(client: AsyncClient, page_queue, monkeypatch):
    """Untracked deletes don't touch the cart."""
    from tests.fixtures.picnic.fake_client import FakePicnicClient

    fake = FakePicnicClient()
    monkeypatch.setattr(restock_queue, "RESTOCK_SETTLE_S", 0)
    monkeypatch.setattr(page_queue, "_picnic_factory", lambda: fake)

    await _seed(barcode="b2", quantity=1, tracked=False)

    response = await client.delete("/api/inventory/b2")
    assert response.status_code == 200
    await page_queue.idle()
    assert fake.added_products == []


@pytest.mark.asyncio
async def test_json_import_below_threshold_triggers_restock(client: AsyncClient, page_queue, monkeypatch):
    """JSON import overwriting quantity below threshold must trigger restock."""
    import io
    import json

    from tests.fixtures.picnic.fake_client import FakePicnicClient

    fake = FakePicnicClient()
    monkeypatch.setattr(restock_queue, "RESTOCK_SETTLE_S", 0)
    monkeypatch.setattr(page_queue, "_picnic_factory", lambda: fake)

    # Seed: tracked product (min=2, target=5) with current quantity 5 (at target)
    await _seed(barcode="b1", quantity=5)

    # Backup file lowers quantity to 1 → below threshold
    payload = {
        "version": "2.0",
        "inventory": [{"barcode": "b1", "name": "Milch", "quantity": 1}],
        "storage_locations": [],
        "persons": [],
    }
    files = {"file": ("backup.json", io.BytesIO(json.dumps(payload).encode()), "application/json")}
    response = await client.post("/api/inventory/import", files=files)
    assert response.status_code == 200

    await page_queue.idle()
    # needed = 5 - 1 = 4
    assert fake.added_products == [("s100", 4)]


@pytest.mark.asyncio
async def test_scan_out_to_zero_keeps_a_row_tracked_under_another_ean(client: AsyncClient):
    """The rule sits on one EAN of the product, the row on another: the row
    must survive at 0 like a directly tracked one ("leer, nachbestellen")."""
    from app.models.picnic import PicnicEanLink

    async with TestingSessionLocal() as session:
        session.add(InventoryItem(barcode="pack-ean", name="Sahne", quantity=1))
        session.add(PicnicEanLink(ean="pack-ean", picnic_id="s100"))
        session.add(
            TrackedProduct(
                barcode="rule-ean", picnic_id="s100", name="Sahne",
                min_quantity=2, target_quantity=3,
            )
        )
        await session.commit()

    response = await client.post("/api/inventory/scan-out", json={"barcode": "pack-ean"})

    assert response.status_code == 200
    assert response.json()["deleted"] is False
    row = await _inventory_row("pack-ean")
    assert row is not None and row.quantity == 0


@pytest.mark.asyncio
async def test_backup_import_does_no_live_picnic_lookups(client: AsyncClient, page_queue, monkeypatch):
    """One GTIN lookup per imported row was exactly the burst that got the
    Picnic account blocked; linking is left to the throttled reconcile."""
    import json

    from tests.fixtures.picnic.fake_client import FakePicnicClient

    fake = FakePicnicClient()
    monkeypatch.setattr(restock_queue, "RESTOCK_SETTLE_S", 0)
    monkeypatch.setattr(page_queue, "_picnic_factory", lambda: fake)
    async with TestingSessionLocal() as session:
        session.add(
            TrackedProduct(
                barcode="picnic:s100", picnic_id="s100", name="Milch",
                min_quantity=2, target_quantity=3,
            )
        )
        await session.commit()
    backup = {
        "inventory": [
            {"barcode": f"40000000000{i:02d}", "name": f"Artikel {i}", "quantity": 1}
            for i in range(20)
        ]
    }

    response = await client.post(
        "/api/inventory/import",
        files={"file": ("backup.json", json.dumps(backup), "application/json")},
    )

    assert response.status_code == 200
    async with asyncio.timeout(5):  # none of them is short, so no pauses for Picnic either
        await page_queue.idle()
    assert fake.gtin_calls == []


async def test_a_backup_is_stored_before_picnic_is_asked(client: AsyncClient, page_queue, monkeypatch):
    """It changes every row of the inventory: nobody could book until Picnic has answered."""
    import json

    from tests.fixtures.picnic.fake_client import FakePicnicClient

    fake = FakePicnicClient()
    asked, release = asyncio.Event(), asyncio.Event()

    async def slow_cart():
        asked.set()
        await release.wait()
        return {"items": []}

    fake.get_cart = slow_cart
    monkeypatch.setattr(restock_queue, "RESTOCK_SETTLE_S", 0)
    monkeypatch.setattr(page_queue, "_picnic_factory", lambda: fake)
    await _seed(barcode="b1", quantity=5)
    backup = {"inventory": [{"barcode": "b1", "name": "Milch", "quantity": 0}]}

    async with asyncio.timeout(5):
        response = await client.post(
            "/api/inventory/import", files={"file": ("backup.json", json.dumps(backup), "application/json")}
        )
        await asked.wait()
        assert response.json() == {"message": "1 Artikel importiert."}
        assert (await client.post("/api/inventory/scan-in", json={"barcode": "b1"})).json()["quantity"] == 1
    release.set()
    await page_queue.idle()
    assert fake.added_products == [("s100", 4)]  # what was scanned in meanwhile counts


@pytest.mark.parametrize(
    "method,path,body,left",
    [
        ("POST", "scan-out", {"barcode": "b1"}, 1),  # the scanner
        ("POST", "remove", {"barcode": "b1"}, 1),  # the scan page
        ("PUT", "b1", {"quantity": 1}, 1),  # the inventory page
        ("DELETE", "b1", None, None),
    ],
)
async def test_taking_out_answers_while_picnic_is_blocked(
    client: AsyncClient, page_queue, monkeypatch, method, path, body, left
):
    """Reading the cart may take half a minute. The booking is done and
    answered by then, and the top-up follows."""
    from tests.fixtures.picnic.fake_client import FakePicnicClient

    fake = FakePicnicClient()
    asked, release = asyncio.Event(), asyncio.Event()

    async def blocked_cart():
        asked.set()
        await release.wait()
        return {"items": []}

    fake.get_cart = blocked_cart
    monkeypatch.setattr(restock_queue, "RESTOCK_SETTLE_S", 0)
    monkeypatch.setattr(page_queue, "_picnic_factory", lambda: fake)
    await _seed(barcode="b1", quantity=2)  # tracked: min=2, target=5

    async with asyncio.timeout(5):
        response = await client.request(method, f"/api/inventory/{path}", json=body)
        await asked.wait()
    assert response.status_code == 200
    row = await _inventory_row("b1")
    assert (row.quantity if row else None, fake.added_products) == (left, [])

    release.set()
    await page_queue.idle()
    assert fake.added_products == [("s100", 5 - (left or 0))]


async def test_a_row_of_scans_asks_picnic_once(client: AsyncClient, page_queue, monkeypatch):
    from tests.fixtures.picnic.fake_client import FakePicnicClient

    fake = FakePicnicClient()
    fake.get_cart = AsyncMock(return_value={"items": []})
    monkeypatch.setattr(restock_queue, "RESTOCK_SETTLE_S", 0.5)
    monkeypatch.setattr(page_queue, "_picnic_factory", lambda: fake)
    await _seed(barcode="b1", quantity=4)

    for _ in range(3):
        await client.post("/api/inventory/scan-out", json={"barcode": "b1"})
    await page_queue.idle()

    assert (fake.get_cart.await_count, fake.added_products) == (1, [("s100", 4)])


async def test_more_on_the_page_checks_no_rule(client: AsyncClient, page_queue):
    await _seed(barcode="b1", quantity=1)
    await client.put("/api/inventory/b1", json={"quantity": 9})
    await client.put("/api/inventory/b1", json={"include_in_sheet": True})
    assert page_queue._due == {}


@pytest.mark.parametrize("quantity", [0, -1])
async def test_the_page_scans_an_empty_kept_row_out_to_zero(client: AsyncClient, quantity):
    await _seed(barcode="b1", quantity=quantity)
    response = await client.post("/api/inventory/remove", json={"barcode": "b1"})
    assert response.json() == {"message": 'Produkt "Milch" war schon leer. Verbleibend: 0'}
    assert (await _inventory_row("b1")).quantity == 0
    async with TestingSessionLocal() as session:
        assert (await session.execute(select(InventoryLog))).all() == []


async def test_the_queue_is_in_the_addon_log_without_the_link(monkeypatch, capfd):
    """Its info lines say why something was not bought. The link's logger has
    the only handler, and the page's queue needs it with the link off, too."""
    shown = logging.getLogger("ass3_link")
    for name, value in (("handlers", []), ("propagate", True), ("level", logging.NOTSET)):
        monkeypatch.setattr(shown, name, value)
    shown.manager._clear_cache()
    monkeypatch.setattr("app.main.get_settings", lambda: Settings(
        database_url="postgresql+asyncpg://not-asked", groomer_enabled=False,
        ass3_url="", ass3_token="", picnic_email="", picnic_password="",
    ))
    try:
        async with app.router.lifespan_context(app):
            logging.getLogger("ass3_link.restock").info("restock left to the next reconcile: busy")
    finally:
        shown.manager._clear_cache()
    assert "INFO ass3_link.restock: restock left to the next reconcile: busy" in capfd.readouterr().err


async def test_adding_on_the_page_starts_at_zero(client: AsyncClient):
    """Rows below 0 are left from before the page's scan-out stopped at 0."""
    await _seed(barcode="b1", quantity=-1)
    await client.post("/api/inventory/barcode", json={"barcode": "b1"})
    assert (await _inventory_row("b1")).quantity == 1
