"""Scanner, page and apps book at the same time: nothing gets lost, nothing is
booked twice, nobody undoes what somebody else has just changed. Row locks and
waiting on a key are Postgres' work, so these run only with a scratch server:
TEST_POSTGRES_URL=postgresql+asyncpg://...
"""

import asyncio
import inspect
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import get_settings
from app.database import Base, get_db, get_session_factory
from app.main import app
from app.models.groom import GroomLog
from app.models.inventory import InventoryItem, StorageLocation
from app.models.link import LinkOperation
from app.models.log import InventoryLog
from app.models.picnic import PicnicEanLink, PicnicProduct
from app.models.tracked_product import TrackedProduct
from app.routers.inventory import _opt_picnic_client
from app.schemas.picnic import ImportDecision
from app.services import inventory_ops, restock_queue
from app.services.ass3_link import Ass3Link
from app.services.assistant.cart_fill import running_fills
from app.services.assistant.picnic_reads import get_assistant_picnic
from app.services.dashboard import get_product_detail
from app.services.groomer import equivalents
from app.services.groomer import inventory as groomed
from app.services.groomer.inventory import UNKNOWN_NAME
from app.services.picnic.client import get_picnic_client
from app.services.picnic.ean_links import SOURCES, link_ean, link_for_update, pair_by_hand, pair_ean, store_answer
from app.services.picnic.import_flow import commit_import_decisions
from app.services.picnic.pacing import PacedPicnic, pacer
from app.services.tracked_products import add_rule, lock_rules, resolve_known, rule_for_update
from tests.assistant_fakes import FakeResponse, FakeStreamingAI, make_env, text as say, tool_use
from tests.fixtures.picnic.fake_client import FakePicnicClient
from tests.fixtures.picnic.sample_deliveries import SAMPLE_DELIVERIES_SUMMARY, SAMPLE_DELIVERY_DETAIL
from tests.groomer_fakes import FakeAI
from tests.test_ass3_link import Ass3Stub, _cmd, _settings

pytestmark = pytest.mark.skipif(
    not os.environ.get("TEST_POSTGRES_URL"),
    reason="needs a scratch Postgres: TEST_POSTGRES_URL=postgresql+asyncpg://...",
)

#: The tables get a schema of their own: other test files may use the server too.
SCHEMA = "booking_at_once"
AT_ONCE = 6


@pytest.fixture
async def sessions() -> AsyncIterator[async_sessionmaker]:
    engine = create_async_engine(
        os.environ["TEST_POSTGRES_URL"],
        pool_size=AT_ONCE * 2,
        connect_args={"server_settings": {"search_path": SCHEMA}},
    )
    async with engine.begin() as conn:
        await conn.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
        await conn.execute(text(f"CREATE SCHEMA {SCHEMA}"))
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.execute(text(f"DROP SCHEMA {SCHEMA} CASCADE"))
    await engine.dispose()


@pytest.fixture
def picnic() -> FakePicnicClient:
    return FakePicnicClient()


@pytest.fixture
async def page(sessions, page_queue, images, picnic, monkeypatch) -> AsyncIterator[AsyncClient]:
    """The add-on's own API on that database, as the page and the scanner use it."""

    async def pg_db():
        async with sessions() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, pg_db)
    monkeypatch.setattr(page_queue, "_sessions", sessions)
    monkeypatch.setattr(images, "_sessions", sessions)
    monkeypatch.setattr(page_queue, "_picnic_factory", lambda: picnic)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture
async def link(sessions, picnic) -> AsyncIterator[Ass3Link]:
    async def lookup(barcode: str) -> dict:
        return {"name": "Hafermilch", "category": "Getränke", "image_url": None}

    link = Ass3Link(
        _settings(),
        session_factory=sessions,
        picnic_factory=lambda: picnic,
        transport=httpx.MockTransport(Ass3Stub().handler),
        lookup=lookup,
    )
    yield link
    await link.aclose()


async def _stock(sessions, quantity: int, *, tracked: bool = True) -> None:
    async with sessions() as db:
        db.add(InventoryItem(barcode="b1", name="Milch", quantity=quantity))
        if tracked:
            db.add(
                TrackedProduct(
                    barcode="b1", picnic_id="s100", name="Milch", min_quantity=2, target_quantity=5
                )
            )
        await db.commit()


async def _left(sessions) -> int | None:
    async with sessions() as db:
        return await db.scalar(select(InventoryItem.quantity).where(InventoryItem.barcode == "b1"))


async def _entries(sessions) -> list[tuple]:
    async with sessions() as db:
        logs = (await db.execute(select(InventoryLog).order_by(InventoryLog.id))).scalars()
        return [(e.action, e.quantity_before, e.quantity_after) for e in logs]


async def test_a_second_scan_out_waits_for_the_first(sessions):
    """2 in stock, two scan-outs: the second starts before the first has committed."""
    await _stock(sessions, 2)

    async def second() -> int:
        async with sessions() as db:
            result = await inventory_ops.scan_out_one(db, "b1")
            await db.commit()
            return result.remaining_quantity

    async with sessions() as db:
        await inventory_ops.scan_out_one(db, "b1")
        waiting = asyncio.create_task(second())
        await asyncio.sleep(0.2)
        assert not waiting.done()
        await db.commit()

    async with asyncio.timeout(5):
        assert await waiting == 0
    assert await _left(sessions) == 0
    assert await _entries(sessions) == [("scan-out", 2, 1), ("scan-out", 1, 0)]


@pytest.mark.parametrize(
    "path,left",
    [
        ("scan-out", 10 - AT_ONCE),
        ("remove", 10 - AT_ONCE),
        ("scan-in", 10 + AT_ONCE),
        ("barcode", 10 + AT_ONCE),
    ],
)
async def test_what_comes_at_once_is_all_booked(sessions, page, path, left):
    await _stock(sessions, 10)
    answers = await asyncio.gather(
        *(page.post(f"/api/inventory/{path}", json={"barcode": "b1"}) for _ in range(AT_ONCE))
    )
    assert {a.status_code for a in answers} <= {200, 201}
    assert await _left(sessions) == left
    # Each entry goes on where the one before it ended.
    entries = await _entries(sessions)
    assert len(entries) == AT_ONCE
    assert [before for _, before, _ in entries] == [10, *(after for _, _, after in entries[:-1])]


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("POST", "scan-out", {"barcode": "b1"}),
        ("POST", "remove", {"barcode": "b1"}),
        ("PUT", "b1", {"quantity": 1}),
    ],
)
async def test_nobody_waits_for_picnic(sessions, page, picnic, page_queue, monkeypatch, method, path, body):
    """The scanner gives up after 5 s and scans again: a booking must not hold
    the row while Picnic is asked."""
    monkeypatch.setattr("app.services.restock_queue.RESTOCK_SETTLE_S", 0)
    await _stock(sessions, 2)
    asked, release = asyncio.Event(), asyncio.Event()

    async def get_cart():
        asked.set()
        await release.wait()
        return {"items": []}

    monkeypatch.setattr(picnic, "get_cart", get_cart)
    async with asyncio.timeout(5):
        assert (await page.request(method, f"/api/inventory/{path}", json=body)).status_code == 200
        await asked.wait()
        answer = await page.post("/api/inventory/scan-out", json={"barcode": "b1"})
    assert answer.json()["remaining_quantity"] == 0
    release.set()
    await page_queue.idle()


async def test_a_deleted_product_comes_back_without_waiting_for_picnic(
    sessions, page, picnic, page_queue, monkeypatch
):
    monkeypatch.setattr("app.services.restock_queue.RESTOCK_SETTLE_S", 0)
    await _stock(sessions, 2)
    asked, release = asyncio.Event(), asyncio.Event()

    async def get_cart():
        asked.set()
        await release.wait()
        return {"items": []}

    monkeypatch.setattr(picnic, "get_cart", get_cart)
    async with asyncio.timeout(5):
        assert (await page.delete("/api/inventory/b1")).status_code == 200
        await asked.wait()
        answer = await page.post("/api/inventory/scan-in", json={"barcode": "b1"})
    assert (answer.json()["quantity"], answer.json()["created"]) == (1, True)
    release.set()
    await page_queue.idle()


async def test_several_delete_the_same_product(sessions, page):
    await _stock(sessions, 2)
    answers = await asyncio.gather(*(page.delete("/api/inventory/b1") for _ in range(AT_ONCE)))
    assert sorted(a.status_code for a in answers) == [200] + [404] * (AT_ONCE - 1)


async def test_of_several_who_saw_the_same_amount_one_sets_it(sessions, page):
    await _stock(sessions, 10)
    body = {"quantity": 9, "seen_quantity": 10}
    answers = await asyncio.gather(*(page.put("/api/inventory/b1", json=body) for _ in range(AT_ONCE)))
    assert sorted(a.status_code for a in answers) == [200] + [409] * (AT_ONCE - 1)
    assert await _left(sessions) == 9
    assert [entry[1:] for entry in await _entries(sessions)] == [(10, 9)]


async def test_several_scanners_add_the_same_new_product(sessions, page):
    answers = await asyncio.gather(
        *(page.post("/api/inventory/scan-in", json={"barcode": "b1"}) for _ in range(AT_ONCE))
    )
    assert [a.status_code for a in answers] == [200] * AT_ONCE
    assert sorted(a.json()["quantity"] for a in answers) == list(range(1, AT_ONCE + 1))
    assert sum(a.json()["created"] for a in answers) == 1
    assert await _left(sessions) == AT_ONCE


@pytest.mark.parametrize(
    "stock,action,left,entries",
    [
        (3, "scan_in", 5, [("scan-in", 3, 5)]),
        (None, "scan_in", 2, [("scan-in", 0, 2)]),
        (3, "scan_out", 1, [("scan-out", 3, 2), ("scan-out", 2, 1)]),
        (2, "scan_out", None, [("scan-out", 2, 1), ("scan-out", 1, 0)]),
    ],
)
async def test_one_act_delivered_several_times_at_once(sessions, link, stock, action, left, entries):
    if stock is not None:
        await _stock(sessions, stock, tracked=False)
    command = _cmd(action, {"barcode": "b1", "count": 2, "op": "one-and-the-same"})

    results = await asyncio.gather(*(link.execute(command) for _ in range(AT_ONCE)))

    assert all(r["ok"] for r in results), results
    first = [r["data"] for r in results if not r["data"]["replayed"]]
    assert len(first) == 1
    assert [r["data"] | {"replayed": False} for r in results] == first * AT_ONCE
    assert (await _left(sessions), await _entries(sessions)) == (left, entries)
    async with sessions() as db:
        assert (await db.execute(select(LinkOperation.op))).scalars().all() == ["one-and-the-same"]


async def test_the_scanner_and_an_app_add_the_same_new_product(sessions, link, page):
    """Both find no row and both insert one: the app's command starts over."""
    lookup, scanned = link._lookup, []

    async def slow(barcode: str) -> dict:
        if not scanned:
            scanned.append(await page.post("/api/inventory/scan-in", json={"barcode": barcode}))
        return await lookup(barcode)

    link._lookup = slow
    result = await link.execute(_cmd("scan_in", {"barcode": "b1", "count": 2, "op": "new-product"}))

    assert scanned[0].json()["created"] is True
    assert (result["data"]["item"]["quantity"], result["data"]["created"]) == (3, False)
    assert await _left(sessions) == 3


def _deliver(sessions, picnic, delivery_id: str, *targets: tuple[str, str]):
    """Book a delivery as the page does: (picnic_id, barcode) for each line."""

    async def book() -> None:
        async with sessions() as db:
            await commit_import_decisions(db, picnic, delivery_id, [
                ImportDecision(picnic_id=picnic_id, action="match_existing", target_barcode=barcode)
                for picnic_id, barcode in targets
            ])
            await db.commit()

    picnic.delivery_details.setdefault(delivery_id, SAMPLE_DELIVERY_DETAIL)
    return book()


async def test_a_delivery_waits_for_a_booking_under_way(sessions, picnic):
    await _stock(sessions, 3)
    async with sessions() as scanner:
        await inventory_ops.scan_out_one(scanner, "b1")
        await scanner.flush()
        delivery = asyncio.create_task(_deliver(sessions, picnic, "del-1", ("s100", "b1")))
        await asyncio.sleep(0.2)
        assert not delivery.done()
        await scanner.commit()
    async with asyncio.timeout(5):
        await delivery
    assert await _left(sessions) == 3 - 1 + 2


async def test_a_delivery_locks_nothing_while_picnic_is_asked(sessions, page, picnic):
    await _stock(sessions, 3)
    get_delivery = picnic.get_delivery

    async def slow(delivery_id: str) -> dict:
        async with asyncio.timeout(5):
            answer = await page.post("/api/inventory/scan-out", json={"barcode": "b1"})
        assert answer.json()["remaining_quantity"] == 2
        return await get_delivery(delivery_id)

    picnic.get_delivery = slow
    await _deliver(sessions, picnic, "del-1", ("s100", "b1"))
    assert await _left(sessions) == 3 - 1 + 2


async def test_a_delivery_takes_its_rows_in_order(sessions, picnic):
    """By barcode, whatever the order of its lines: while it waits for b1 it
    holds nothing that somebody who has b1 may want next."""
    async with sessions() as db:
        db.add(InventoryItem(barcode="b2", name="Brot", quantity=2))
        await db.commit()
    await _stock(sessions, 3)
    async with asyncio.timeout(5), sessions() as other:
        await inventory_ops.item_for_update(other, "b1")
        delivery = asyncio.create_task(_deliver(sessions, picnic, "del-1", ("s200", "b2"), ("s100", "b1")))
        await asyncio.sleep(0.2)
        assert not delivery.done()
        await inventory_ops.scan_out_one(other, "b2")
        await other.commit()
        await delivery
    assert await _left(sessions) == 3 + 2


async def _linked(sessions, barcode: str = "b1") -> str | None:
    async with sessions() as db:
        return (await db.get(PicnicEanLink, barcode)).picnic_id


async def test_a_delivery_pairs_what_the_reconcile_is_just_storing_as_unknown(sessions, picnic):
    """The first line about an EAN, from both at once: neither fails."""
    await _stock(sessions, 3)
    await _at_the_same_time(
        sessions, lambda db: store_answer(db, "b1", None), _deliver(sessions, picnic, "del-1", ("s100", "b1"))
    )
    assert (await _left(sessions), await _linked(sessions)) == (3 + 2, "s100")


async def test_a_delivery_pairs_what_picnic_is_just_answering(sessions, picnic):
    """Its answer stands in the catalog as well, though the delivery has not seen it yet
    when it writes there."""
    async with sessions() as db:
        db.add_all([
            InventoryItem(barcode="b1", name="Butter", quantity=3), PicnicProduct(picnic_id="s7", name="Butter"),
        ])
        await db.commit()
    await _at_the_same_time(
        sessions, lambda db: store_answer(db, "b1", "s7"), _deliver(sessions, picnic, "del-1", ("s100", "b1"))
    )
    assert (await _left(sessions), await _linked(sessions)) == (3 + 2, "s7")
    async with sessions() as db:
        assert (await db.get(PicnicProduct, "s100")).ean is None


async def test_the_reconcile_stores_as_unknown_what_a_delivery_is_just_pairing(sessions, picnic):
    async def reconcile() -> None:
        async with sessions() as db:
            await store_answer(db, "b1", None)
            await db.commit()

    await _at_the_same_time(sessions, lambda db: pair_ean(db, "b1", "s100"), reconcile())
    assert await _linked(sessions) == "s100"


@pytest.mark.parametrize("who", ["reconcile", "rule"])
async def test_what_the_catalog_said_before_a_delivery_does_not_come_back(sessions, picnic, who):
    """The butter had been matched to the milk. While a delivery puts that
    right, somebody else still reads the old pairing."""
    async with sessions() as db:
        db.add_all([
            InventoryItem(barcode="b1", name="Butter", quantity=1),
            PicnicProduct(picnic_id="s100", ean="b1", name="Milch"), PicnicProduct(picnic_id="s200", name="Butter"),
        ])
        await db.commit()

    async def ask() -> str:
        async with sessions() as db:
            found = await (link_ean(db, picnic, "b1") if who == "reconcile" else resolve_known(db, "b1"))
            await db.commit()
            return found if who == "reconcile" else found.picnic_id

    right = ImportDecision(picnic_id="s200", action="match_existing", target_barcode="b1")
    found = await _at_the_same_time(sessions, lambda db: commit_import_decisions(db, picnic, "del-1", [right]), ask())

    assert (found, await _linked(sessions)) == ("s200", "s200")


async def test_a_delivery_pairs_in_order(sessions, picnic):
    """Whatever the order of its lines: while it waits for the first product it
    holds none that somebody who has that one may want next."""
    async with sessions() as db:
        db.add_all([
            InventoryItem(barcode="b2", name="Brot", quantity=2),
            PicnicProduct(picnic_id="s100", name="Milch"), PicnicProduct(picnic_id="s200", name="Brot"),
        ])
        await db.commit()
    await _stock(sessions, 3)
    async with asyncio.timeout(5), sessions() as other:
        (await other.get(PicnicProduct, "s100")).unit_quantity = "1 L"
        await other.flush()
        delivery = asyncio.create_task(_deliver(sessions, picnic, "del-1", ("s200", "b2"), ("s100", "b1")))
        await asyncio.sleep(0.2)
        assert not delivery.done()
        (await other.get(PicnicProduct, "s200")).unit_quantity = "500 g"
        await other.commit()
        await delivery
    assert (await _linked(sessions), await _linked(sessions, "b2")) == ("s100", "s200")


async def test_the_groomer_holds_one_link_at_a_time(sessions, picnic):
    """A delivery pairs several EANs in one go. If the groomer held one while it
    waits for the next, each would have what the other wants."""
    async with sessions() as db:
        for barcode in ("b1", "b2"):
            db.add_all([InventoryItem(barcode=barcode, name=f"Möhren {barcode}", quantity=1),
                        PicnicEanLink(ean=barcode, picnic_id=None)])
            await db.flush()
        await db.commit()
    picnic.search_results = {
        f"möhren {barcode}": [{"items": [{"id": "s300", "name": "Möhren"}]}] for barcode in ("b1", "b2")
    }
    ai = FakeAI([{"zuordnungen": [
        {"ean": barcode, "produkt_id": "s300", "sicher": True, "grund": "", "neue_suche": ""} for barcode in ("b1", "b2")
    ]}])

    async def groom():
        async with sessions() as db:
            return await equivalents.run(db, picnic, ai, run_id="r1", pause_s=0)

    async with asyncio.timeout(5), sessions() as delivery:
        await pair_ean(delivery, "b2", "s200")
        groomer = asyncio.create_task(groom())
        await asyncio.sleep(0.3)
        assert not groomer.done()
        await pair_ean(delivery, "b1", "s100")
        await delivery.commit()
        assert (await groomer).error is None
    # Each keeps what was linked first.
    assert (await _linked(sessions), await _linked(sessions, "b2")) == ("s300", "s200")


@pytest.fixture
async def groomed_own(sessions, picnic):
    """The groomer looks at a product the household made up, which has no link
    yet. How it is run, and what Claude was asked."""
    async with sessions() as db:
        db.add(InventoryItem(barcode="EIGEN-1", name="Möhren", quantity=1))
        await db.commit()
    picnic.search_results = {"möhren": [{"items": [{"id": "s300", "name": "Möhren"}]}]}
    ai = FakeAI([])

    async def groom(sure: bool):
        ai.answers.append({"zuordnungen": [
            {"ean": "EIGEN-1", "produkt_id": "s300", "sicher": sure, "grund": "", "neue_suche": ""}
        ]})
        async with sessions() as db:
            return await equivalents.run(db, picnic, ai, run_id="r1", pause_s=0)

    return groom, ai


async def test_the_groomer_links_what_a_delivery_is_just_pairing(sessions, groomed_own):
    """The delivery's word stands, and the run goes on: nobody pays Claude for
    the same question again."""
    groom, ai = groomed_own
    result = await _at_the_same_time(sessions, lambda db: pair_by_hand(db, "EIGEN-1", "s100"), groom(True))
    assert (result.error, result.changed, len(ai.requests)) == (None, 0, 1)
    assert await _linked(sessions, "EIGEN-1") == "s100"


@pytest.mark.parametrize("action,row", [("accept", True), ("accept", False), ("undo", True)])
async def test_a_person_pairs_while_somebody_answers_the_groomer(sessions, page, groomed_own, action, row):
    groom, _ = groomed_own
    await groom(action == "undo")
    async with sessions() as db:
        if not row:
            await db.execute(delete(PicnicEanLink))
        entry = await db.scalar(select(GroomLog.id))
        await db.commit()

    response = await _at_the_same_time(
        sessions,
        lambda db: pair_by_hand(db, "EIGEN-1", "s100", over=SOURCES),
        page.post(f"/api/groomer/log/{entry}/{action}"),
    )

    assert response.status_code == 409
    assert await _linked(sessions, "EIGEN-1") == "s100"


# ── Changing items and places ──


async def _at_the_same_time(sessions, other, command) -> dict:
    """`other` is done but not committed when `command` comes: it has to wait
    for the commit. Its result."""
    async with sessions() as db:
        await other(db)
        await db.flush()
        waiting = asyncio.create_task(command)
        await asyncio.sleep(0.2)
        assert not waiting.done()
        await db.commit()
    async with asyncio.timeout(5):
        return await waiting


async def _place_names(sessions) -> list[str]:
    async with sessions() as db:
        return sorted((await db.execute(select(StorageLocation.name))).scalars())


async def _put_places(sessions, *names: str) -> None:
    async with sessions() as db:
        db.add_all(StorageLocation(id=n, name=name) for n, name in enumerate(names, start=101))
        await db.commit()


def _codes(results: list[dict]) -> list[str]:
    return sorted("ok" if r["ok"] else r["error"] for r in results)


async def test_one_place_per_name_however_many_make_it(sessions, link):
    names = ("Keller", "keller", "KELLER", "kELLER", "keLLer", "Keller")
    results = await asyncio.gather(*(link.execute(_cmd("location_put", {"name": n})) for n in names))
    assert _codes(results) == ["location_exists"] * 5 + ["ok"]
    assert len(await _place_names(sessions)) == 1


async def test_two_places_renamed_to_the_same_name(sessions, link):
    await _put_places(sessions, "Kammer", "Kühlschrank")
    results = await asyncio.gather(
        link.execute(_cmd("location_put", {"id": 101, "name": "Vorrat", "seen": "Kammer"})),
        link.execute(_cmd("location_put", {"id": 102, "name": "vorrat", "seen": "Kühlschrank"})),
    )
    assert _codes(results) == ["location_exists", "ok"]
    assert len({name.casefold() for name in await _place_names(sessions)}) == 2


async def test_one_place_renamed_by_two(sessions, link):
    await _put_places(sessions, "Kammer")
    results = await asyncio.gather(
        *(link.execute(_cmd("location_put", {"id": 101, "name": n, "seen": "Kammer"})) for n in ("Keller", "Vorrat"))
    )
    assert _codes(results) == ["changed_meanwhile", "ok"]


async def test_a_place_the_page_is_just_making(sessions, link):
    async def page_makes_one(db) -> None:
        db.add(StorageLocation(name="Keller"))

    result = await _at_the_same_time(
        sessions, page_makes_one, link.execute(_cmd("location_put", {"name": "keller"}))
    )
    assert (result["error"], await _place_names(sessions)) == ("location_exists", ["Keller"])


@pytest.mark.parametrize("action,args", [
    ("item_update", {"barcode": "b1", "changes": {"location_id": 101}, "seen": {"location_id": None}}),
    ("item_create", {"name": "Marmelade", "count": 1, "location_id": 101, "op": "into-the-cellar"}),
])
async def test_into_a_place_that_is_just_being_removed(sessions, link, action, args):
    await _put_places(sessions, "Keller")
    await _stock(sessions, 3)

    async def removed(db) -> None:
        await db.delete(await db.get(StorageLocation, 101))

    result = await _at_the_same_time(sessions, removed, link.execute(_cmd(action, args)))
    assert result["error"] == "location_not_found"
    assert await _entries(sessions) == []


async def test_a_place_is_removed_while_somebody_moves_things(sessions, link):
    """Whoever changes an item may make a place next (the page does): removing
    one must not hold the places while it waits for the item."""
    await _put_places(sessions, "Keller")
    await _stock(sessions, 3)
    async with sessions() as db:
        (await inventory_ops.item_for_update(db, "b1")).storage_location_id = 101
        await db.commit()

    async with asyncio.timeout(5), sessions() as db:
        item = await inventory_ops.item_for_update(db, "b1")
        removing = asyncio.create_task(link.execute(_cmd("location_delete", {"id": 101, "seen": "Keller"})))
        await asyncio.sleep(0.2)
        assert not removing.done()
        item.quantity, item.storage_location = 4, StorageLocation(name="Speisekammer")
        await db.commit()
        result = await removing
    assert (result["ok"], result["data"]["items"]) == (True, 0)
    async with sessions() as db:
        item = await inventory_ops.item_for_update(db, "b1")
        assert (item.quantity, item.storage_location.name) == (4, "Speisekammer")


async def test_an_item_scanned_in_meanwhile_is_not_deleted(sessions, link):
    await _stock(sessions, 3)
    result = await _at_the_same_time(
        sessions,
        lambda db: inventory_ops.scan_in(db, "b1", lookup=None),
        link.execute(_cmd("item_delete", {"barcode": "b1", "seen": 3})),
    )
    assert (result["error"], await _left(sessions)) == ("changed_meanwhile", 4)


async def test_two_change_the_same_item(sessions, link):
    """Different fields go together, the same field is set by one of them."""
    await _stock(sessions, 3)
    name, pin = {"name": "Milch"}, {"pinned": False}

    def change(changes: dict, seen: dict):
        return link.execute(_cmd("item_update", {"barcode": "b1", "changes": changes, "seen": seen}))

    results = await asyncio.gather(
        change({"name": "Vollmilch"}, name), change({"name": "H-Milch"}, name), change({"pinned": True}, pin)
    )
    assert _codes(results) == ["changed_meanwhile", "ok", "ok"]
    assert results[2]["ok"]
    async with sessions() as db:
        item = await inventory_ops.item_for_update(db, "b1")
    assert item.is_pinned and item.name in ("Vollmilch", "H-Milch")
    assert await _entries(sessions) == [("update", 3, 3)] * 2


async def test_own_products_made_at_once(sessions, link):
    """One per op, each with a barcode of its own."""
    ops = [f"marmelade-{n}" for n in range(AT_ONCE)] * 2
    results = await asyncio.gather(
        *(link.execute(_cmd("item_create", {"name": "Marmelade", "count": 1, "op": op})) for op in ops)
    )
    assert _codes(results) == ["ok"] * len(ops)
    assert sum(r["data"]["replayed"] for r in results) == AT_ONCE
    async with sessions() as db:
        barcodes = (await db.execute(select(InventoryItem.barcode))).scalars().all()
    assert len(set(barcodes)) == len(barcodes) == AT_ONCE
    assert {r["data"]["item"]["barcode"] for r in results} == set(barcodes)


async def test_a_deadlock_with_the_backup_import(sessions, link):
    """It makes places and then changes items, the command goes the other way
    round. Postgres breaks off the one that has waited longer, the command."""
    await _put_places(sessions, "Keller")
    await _stock(sessions, 3)
    async with sessions() as db:
        (await inventory_ops.item_for_update(db, "b1")).storage_location_id = 101
        await db.commit()
    async with asyncio.timeout(10), sessions() as backup:
        backup.add(StorageLocation(name="Speisekammer"))
        await backup.flush()
        removing = asyncio.create_task(link.execute(_cmd("location_delete", {"id": 101, "seen": "Keller"})))
        await asyncio.sleep(0.2)
        (await inventory_ops.item_for_update(backup, "b1")).quantity = 4
        await backup.commit()
        result = await removing
    assert (result["ok"], result.get("data")) == (True, {
        "items": 1, "locations": [{"id": 1, "name": "Speisekammer"}],
    })
    async with sessions() as db:
        item = await inventory_ops.item_for_update(db, "b1")
        assert (item.quantity, item.storage_location_id) == (4, None)


@pytest.mark.parametrize("name,category,groom", [
    (UNKNOWN_NAME, "Unbekannt", lambda db: groomed.name_unknown(db, run_id="r1")),
    ("Mlch", "en:milks", lambda db: groomed.tidy(db, FakeAI([{"artikel": [
        {"barcode": "b1", "name": "Milch", "kategorie": "Milchprodukte & Eier", "name_sicher": True},
    ]}]), run_id="r1")),
])
async def test_a_name_a_person_is_just_giving_survives_the_groomer(sessions, name, category, groom):
    async with sessions() as db:
        db.add_all([
            InventoryItem(barcode="b1", name=name, quantity=1, category=category),
            PicnicEanLink(ean="b1", picnic_id="s100"),
            PicnicProduct(picnic_id="s100", name="Ja! Vollmilch 1 L"),
        ])
        await db.commit()

    async def person(db) -> None:
        (await inventory_ops.item_for_update(db, "b1")).name = "Hafermilch"

    async def groomer() -> None:
        async with sessions() as db:
            await groom(db)

    await _at_the_same_time(sessions, person, groomer())
    async with sessions() as db:
        assert await db.scalar(select(InventoryItem.name)) == "Hafermilch"


async def test_the_groomer_takes_its_log_before_the_items(sessions, page):
    """As whoever undoes its categories does. The other way round each would have what
    the other wants."""
    async def tidy(barcode: str) -> None:
        async with sessions() as db:
            db.add(InventoryItem(barcode=barcode, name="Milch", quantity=1, category="en:milks"))
            await db.commit()
            answer = {"barcode": barcode, "kategorie": "Milchprodukte & Eier", "name": "Milch", "name_sicher": True}
            await groomed.tidy(db, FakeAI([{"artikel": [answer]}]), run_id="r1")

    await tidy("b1")
    async with asyncio.timeout(5), sessions() as person:
        entry = await person.scalar(select(GroomLog).with_for_update())
        batch = asyncio.create_task(tidy("b2"))
        await asyncio.sleep(0.3)
        assert not batch.done()
        await person.execute(select(InventoryItem).with_for_update(nowait=True))
        entry.status = "undone"
        await person.commit()
        await batch
    async with sessions() as db:
        entries = (await db.execute(select(GroomLog.status, GroomLog.after).order_by(GroomLog.id))).all()
    assert [(status, list(after)) for status, after in entries] == [("undone", ["b1"]), ("applied", ["b2"])]


async def test_the_groomer_lets_go_of_a_row_it_leaves_alone(sessions, monkeypatch):
    """Named while the databases were asked about it, so not the groomer's any
    more: it must not stay locked while they are asked about the next one."""
    async with sessions() as db:
        db.add_all([InventoryItem(barcode=code, name=UNKNOWN_NAME, quantity=1) for code in ("b1", "b2")])
        await db.commit()
    asked = []

    async def lookup(barcode: str) -> dict:
        asked.append(barcode)
        async with asyncio.timeout(3), sessions() as db:
            (await inventory_ops.item_for_update(db, "b1")).name += "!"
            await db.commit()
        return {"name": "Senf", "category": "Unbekannt", "image_url": None}

    monkeypatch.setattr(groomed, "lookup_barcode", lookup)
    async with sessions() as db:
        await groomed.name_unknown(db, run_id="r1")
    async with sessions() as db:
        names = dict((await db.execute(select(InventoryItem.barcode, InventoryItem.name))).tuples().all())
    assert (asked, names) == (["b1", "b2"], {"b1": f"{UNKNOWN_NAME}!!", "b2": "Senf"})


# ── Restock rules ──


@pytest.fixture
def rules_page(page, picnic, monkeypatch) -> AsyncClient:
    """The page with Picnic set up: b1 and b2 are packs of s100."""
    monkeypatch.setenv("PICNIC_MAIL", "test@example.com")
    monkeypatch.setenv("PICNIC_PASSWORD", "secret")
    get_settings.cache_clear()
    monkeypatch.setitem(app.dependency_overrides, get_picnic_client, lambda: picnic)
    for barcode in ("b1", "b2"):
        picnic.gtin_lookup[barcode] = {"id": "s100", "name": "Milch"}
    return page


def _make(barcode: str, low: int, target: int = 9) -> dict:
    return {"barcode": barcode, "min_quantity": low, "target_quantity": target}


def _changed(low: int, target: int, seen: tuple[int, int]) -> dict:
    return _make("b1", low, target) | {"seen": {"min_quantity": seen[0], "target_quantity": seen[1]}}


async def _rules(sessions) -> list[tuple]:
    async with sessions() as db:
        rules = (await db.execute(select(TrackedProduct).order_by(TrackedProduct.barcode))).scalars()
        return [(r.barcode, r.min_quantity, r.target_quantity) for r in rules]


@pytest.mark.parametrize("barcodes", [("b1", "b1"), ("b1", "b2")])
@pytest.mark.parametrize("known", [True, False])
async def test_one_rule_per_product_however_many_make_it(sessions, link, rules_page, picnic, barcodes, known):
    """Two phones and the page, with one pack of the product or two. All of
    them ask Picnic at the same moment when nothing is known of it."""
    if known:
        async with sessions() as db:
            db.add_all([PicnicProduct(picnic_id="s100", ean="b1", name="Milch"),
                        PicnicEanLink(ean="b2", picnic_id="s100")])
            await db.commit()
    makes = [_make(barcodes[n % 2], low=n) for n in range(AT_ONCE)]
    answers = await asyncio.gather(
        *(link.execute(_cmd("rule_put", args)) for args in makes[:3]),
        *(rules_page.post("/api/tracked-products", json=args) for args in makes[3:]),
    )
    outcomes = [a.get("error", "ok") for a in answers[:3]] + [a.status_code for a in answers[3:]]
    winners = [n for n, outcome in enumerate(outcomes) if outcome in ("ok", 201)]
    assert len(winners) == 1, outcomes
    assert set(outcomes) <= {"ok", 201, "changed_meanwhile", 409}
    assert await _rules(sessions) == [(makes[winners[0]]["barcode"], winners[0], 9)]


async def _another_rule(db) -> None:
    await add_rule(db, TrackedProduct(
        barcode="b2", picnic_id="s100", name="Milch", min_quantity=1, target_quantity=2
    ))


async def test_a_rule_the_page_is_just_making(sessions, link, rules_page):
    result = await _at_the_same_time(sessions, _another_rule, link.execute(_cmd("rule_put", _make("b1", 1))))
    assert (result["error"], await _rules(sessions)) == ("changed_meanwhile", [("b2", 1, 2)])


async def test_a_rule_an_app_is_just_making(sessions, rules_page):
    answer = await _at_the_same_time(
        sessions, _another_rule, rules_page.post("/api/tracked-products", json=_make("b1", 1))
    )
    assert (answer.status_code, answer.json()["detail"]["barcode"]) == (409, "b2")
    assert await _rules(sessions) == [("b2", 1, 2)]


@pytest.mark.parametrize("by", ["page", "app"])
async def test_whoever_waits_for_the_rules_holds_nothing_else(sessions, link, rules_page, by):
    """Promoting a placeholder changes the rules first and then the product in
    the catalog, which the one waiting has just looked up at Picnic."""
    async with sessions() as db:
        db.add(PicnicProduct(picnic_id="s100", name="Milch"))
        await db.commit()
    async with asyncio.timeout(5), sessions() as promoting:
        await add_rule(promoting, TrackedProduct(
            barcode="b7", picnic_id="s700", name="Senf", min_quantity=1, target_quantity=2
        ))
        make = (
            rules_page.post("/api/tracked-products", json=_make("b1", 1)) if by == "page"
            else link.execute(_cmd("rule_put", _make("b1", 1)))
        )
        waiting = asyncio.create_task(make)
        await asyncio.sleep(0.3)
        assert not waiting.done()
        (await promoting.get(PicnicProduct, "s100", with_for_update=True)).unit_quantity = "1 L"
        await promoting.commit()
        await waiting
    assert [rule[0] for rule in await _rules(sessions)] == ["b1", "b7"]


async def test_a_placeholder_that_is_just_being_promoted(sessions, link, rules_page):
    async def promoted(db) -> None:
        await db.delete(await db.get(TrackedProduct, "picnic:s100"))
        await db.flush()
        db.add(TrackedProduct(barcode="b2", picnic_id="s100", name="Milch", min_quantity=1, target_quantity=2))

    async with sessions() as db:
        db.add(TrackedProduct(
            barcode="picnic:s100", picnic_id="s100", name="Milch", min_quantity=1, target_quantity=2
        ))
        await db.commit()
    result = await _at_the_same_time(sessions, promoted, link.execute(_cmd("rule_put", _make("b1", 1))))
    assert (result["error"], await _rules(sessions)) == ("changed_meanwhile", [("b2", 1, 2)])


@pytest.mark.parametrize("action,args,outcome", [
    ("rule_put", _changed(3, 6, seen=(2, 5)), "changed_meanwhile"),
    ("rule_put", _changed(4, 5, seen=(2, 5)), "ok"),  # so already
    ("rule_delete", {"barcode": "b1", "seen": {"min_quantity": 2, "target_quantity": 5}}, "changed_meanwhile"),
])
async def test_a_rule_the_page_is_just_changing(sessions, link, action, args, outcome):
    await _stock(sessions, 9)  # rule: min 2, target 5

    async def page_changes_it(db) -> None:
        (await rule_for_update(db, "b1")).min_quantity = 4

    result = await _at_the_same_time(sessions, page_changes_it, link.execute(_cmd(action, args)))
    assert (_codes([result]), await _rules(sessions)) == ([outcome], [("b1", 4, 5)])


async def test_the_page_changes_a_rule_an_app_is_just_changing(sessions, rules_page):
    """The page sends only what was typed: the other half is the app's."""
    await _stock(sessions, 9)

    async def app_changes_it(db) -> None:
        rule = await rule_for_update(db, "b1")
        rule.min_quantity, rule.target_quantity = 1, 3

    change = rules_page.patch("/api/tracked-products/b1", json={"min_quantity": 4})
    answer = await _at_the_same_time(sessions, app_changes_it, change)
    assert (answer.status_code, await _rules(sessions)) == (422, [("b1", 1, 3)])


@pytest.mark.parametrize("deleted", [False, True])
async def test_a_placeholder_is_promoted_as_an_app_leaves_it(sessions, rules_page, deleted):
    """The promoted rule is a copy of the placeholder's, so it has to be the last one."""
    async with sessions() as db:
        db.add(TrackedProduct(
            barcode="picnic:s100", picnic_id="s100", name="Milch", min_quantity=1, target_quantity=2
        ))
        await db.commit()

    async def app_was_faster(db) -> None:
        rule = await rule_for_update(db, "picnic:s100")
        if deleted:
            await db.delete(rule)
        else:
            rule.min_quantity, rule.target_quantity = 4, 8

    promote = rules_page.post("/api/tracked-products/picnic:s100/promote-barcode", json={"new_barcode": "b1"})
    answer = await _at_the_same_time(sessions, app_was_faster, promote)
    assert (answer.status_code, await _rules(sessions)) == ((404, []) if deleted else (200, [("b1", 4, 8)]))


async def _placeholder(sessions) -> None:
    async with sessions() as db:
        db.add_all([
            TrackedProduct(barcode="picnic:s100", picnic_id="s100", name="Milch", min_quantity=1, target_quantity=2),
            PicnicProduct(picnic_id="s100", name="Milch"),
        ])
        await db.commit()


PROMOTE = "/api/tracked-products/picnic:s100/promote-barcode"


async def test_a_promotion_onto_a_barcode_that_is_just_getting_a_rule(sessions, rules_page):
    """Picnic sells another product under it. As one after the other: the
    promoted rule takes the place of the one that is there."""
    await _placeholder(sessions)

    async def app_makes_one(db) -> None:
        await add_rule(db, TrackedProduct(
            barcode="b1", picnic_id="s700", name="Senf", min_quantity=3, target_quantity=4
        ))

    answer = await _at_the_same_time(sessions, app_makes_one, rules_page.post(PROMOTE, json={"new_barcode": "b1"}))
    assert (answer.status_code, answer.json()["merged"]) == (200, True)
    assert await _rules(sessions) == [("b1", 1, 2)]


@pytest.mark.parametrize("who", ["promotion", "delivery", "backfill"])
async def test_whoever_pairs_takes_the_catalog_before_the_link(sessions, rules_page, picnic, monkeypatch, who):
    """Also the product that has had the barcode so far. The other way round
    each would have what the other wants."""
    monkeypatch.setitem(app.dependency_overrides, _opt_picnic_client, lambda: picnic)
    await _placeholder(sessions)
    async with sessions() as db:
        db.add_all([
            InventoryItem(barcode="b1", name="Milch", quantity=3), PicnicProduct(picnic_id="s7", ean="b1", name="Senf"),
        ])
        await db.commit()

    async with asyncio.timeout(5), sessions() as other:
        (await other.get(PicnicProduct, "s7")).name = "Senf, scharf"
        await other.flush()
        pairing = asyncio.create_task(
            rules_page.post(PROMOTE, json={"new_barcode": "b1"}) if who == "promotion"
            else rules_page.post("/api/inventory/backfill-images") if who == "backfill"
            else _deliver(sessions, picnic, "del-1", ("s100", "b1"))
        )
        await asyncio.sleep(0.2)
        assert not pairing.done()
        await pair_by_hand(other, "b1", "s7")
        await other.commit()
        await pairing
    assert await _linked(sessions) == "s100"
    async with sessions() as db:
        assert (await db.get(PicnicProduct, "s7")).ean is None


async def test_placeholders_promoted_onto_one_barcode_at_once(sessions, rules_page):
    """As one after the other: each takes the place of the one before."""
    async with sessions() as db:
        for n in range(AT_ONCE):
            db.add(TrackedProduct(
                barcode=f"picnic:s{n}", picnic_id=f"s{n}", name="Milch", min_quantity=1, target_quantity=2
            ))
        await db.commit()
    answers = await asyncio.gather(*(
        rules_page.post(f"/api/tracked-products/picnic:s{n}/promote-barcode", json={"new_barcode": "b1"})
        for n in range(AT_ONCE)
    ))
    assert [a.status_code for a in answers] == [200] * AT_ONCE
    assert sorted(a.json()["merged"] for a in answers) == [False] + [True] * (AT_ONCE - 1)
    assert await _rules(sessions) == [("b1", 1, 2)]


async def test_a_promotion_waits_for_a_rule_that_is_only_locked_yet(sessions, rules_page):
    """An app has read the placeholder's rule to change it. A promotion that
    kept the others out first would wait for the app, and the app for it."""
    await _placeholder(sessions)
    async with asyncio.timeout(5), sessions() as app_session:
        rule = await rule_for_update(app_session, "picnic:s100")
        promotion = asyncio.create_task(rules_page.post(PROMOTE, json={"new_barcode": "b1"}))
        await asyncio.sleep(0.2)
        assert not promotion.done()
        rule.min_quantity, rule.target_quantity = 4, 8
        await app_session.commit()
        assert (await promotion).status_code == 200
    assert await _rules(sessions) == [("b1", 4, 8)]


async def test_the_page_deletes_a_rule_an_app_is_just_deleting(sessions, rules_page):
    await _stock(sessions, 9)

    async def app_deletes_it(db) -> None:
        await db.delete(await rule_for_update(db, "b1"))
        await db.flush()

    answer = await _at_the_same_time(sessions, app_deletes_it, rules_page.delete("/api/tracked-products/b1"))
    assert (answer.status_code, await _rules(sessions)) == (404, [])


async def test_a_rule_both_delete(sessions, link, rules_page):
    await _stock(sessions, 9)
    gone = {"barcode": "b1", "seen": {"min_quantity": 2, "target_quantity": 5}}
    answers = await asyncio.gather(
        *(rules_page.delete("/api/tracked-products/b1") for _ in range(3)),
        *(link.execute(_cmd("rule_delete", gone)) for _ in range(3)),
    )
    outcomes = [a.status_code for a in answers[:3]] + [a.get("error", "ok") for a in answers[3:]]
    assert len([o for o in outcomes if o in (200, "ok")]) == 1, outcomes
    assert set(outcomes) <= {200, "ok", 404, "not_found"}
    assert await _rules(sessions) == []


async def test_a_top_up_in_its_slot_waits_for_nobody(sessions, page_queue, page, picnic, monkeypatch):
    """What it reads there may be locked: a whole import may be waiting for a slot
    behind it, or somebody be slow. Everybody would wait, for one row."""
    monkeypatch.setattr(restock_queue, "RESTOCK_SETTLE_S", 0)
    monkeypatch.setattr(pacer, "gap_s", 0)
    monkeypatch.setattr(page_queue, "_picnic_factory", lambda: PacedPicnic(picnic, "restock"))
    await _stock(sessions, 1)
    async with sessions() as other:
        await inventory_ops.item_for_update(other, "b1")
        await rule_for_update(other, "b1")
        await lock_rules(other)
        await link_for_update(other, "b1")
        page_queue.note("b1")
        async with asyncio.timeout(3):
            await page_queue.idle()
    assert picnic.added_products == [("s100", 4)]


async def test_nobody_waits_while_picnic_is_asked_about_a_rule(sessions, link, page, picnic):
    """Neither a scan of the product nor another rule."""
    await _stock(sessions, 9, tracked=False)

    async def slow(ean: str) -> dict:
        async with asyncio.timeout(3), sessions() as db:
            await add_rule(db, TrackedProduct(
                barcode="b7", picnic_id="s700", name="Senf", min_quantity=1, target_quantity=2
            ))
            await db.commit()
            scanned = await page.post("/api/inventory/scan-out", json={"barcode": ean})
        assert scanned.json()["remaining_quantity"] == 8
        return {"id": "s100", "name": "Milch"}

    picnic.get_article_by_gtin = slow
    result = await link.execute(_cmd("rule_put", _make("b1", 1)))
    assert (result["ok"], result["data"]["rule"]["current"]) == (True, 8)
    assert [rule[0] for rule in await _rules(sessions)] == ["b1", "b7"]


# ── Maintenance from the page, and what the log says ──


async def test_the_backfill_takes_the_item_before_the_catalog(sessions, page, picnic, monkeypatch):
    """As the import of a delivery does. The other way round each has what the other wants."""
    monkeypatch.setitem(app.dependency_overrides, _opt_picnic_client, lambda: picnic)
    picnic.gtin_lookup["b1"] = {"id": "s100", "name": "Milch"}
    await _stock(sessions, 3, tracked=False)
    async with sessions() as db:
        db.add(PicnicProduct(picnic_id="s100", name="Milch"))
        await db.commit()

    async with asyncio.timeout(5), sessions() as delivery:
        await inventory_ops.item_for_update(delivery, "b1")
        backfill = asyncio.create_task(page.post("/api/inventory/backfill-images"))
        await asyncio.sleep(0.2)
        assert not backfill.done()
        (await delivery.get(PicnicProduct, "s100")).ean = "b1"
        await delivery.commit()
        assert (await backfill).json()["diagnostics"]["inv_updated"] == 1


# ── Nothing is locked or half done while somebody waits for Picnic ──


#: Whoever has changed a row, or locked a row or a table, has one of these until the commit.
HELD = text("""
    SELECT DISTINCT relation::regclass::text || ' ' || mode
    FROM pg_locks JOIN pg_stat_activity USING (pid)
    WHERE locktype = 'relation' AND mode <> 'AccessShareLock' AND backend_type = 'client backend'
""")


class Watched(FakePicnicClient):
    """Notes with each request what is held in the database: as much as while its
    turn was waited for, which may be minutes."""

    def __init__(self, sessions) -> None:
        super().__init__()
        self._sessions = sessions
        self.held: list[tuple[str, list[str]]] = []

    def __getattribute__(self, name):
        found = super().__getattribute__(name)
        if name.startswith("_") or not inspect.iscoroutinefunction(found):
            return found

        async def noted(*args, **kwargs):
            async with self._sessions() as db:
                self.held.append((name, list(await db.scalars(HELD))))
            return await found(*args, **kwargs)

        return noted


@pytest.fixture
def watched(sessions, rules_page, page_queue, link, monkeypatch) -> Watched:
    """Everybody's Picnic. In stock: b1 with a rule, short; b3 and b4, which nobody has
    asked Picnic about; two deliveries that are not booked."""
    for module, name, value in [
        (restock_queue, "RESTOCK_SETTLE_S", 0), (restock_queue, "RESTOCK_PAUSE_S", 0), (pacer, "gap_s", 0),
    ]:
        monkeypatch.setattr(module, name, value)
    picnic = Watched(sessions)
    for n, barcode in enumerate(("b1", "b2", "b3", "b4", "4014400900057"), start=1):
        picnic.gtin_lookup[barcode] = {"id": f"s{n}00", "name": f"Ware {n}"}
    picnic.deliveries_summary = [
        {**SAMPLE_DELIVERIES_SUMMARY[0], "delivery_id": delivery_id} for delivery_id in ("del-1", "del-2")
    ]
    picnic.delivery_details = dict.fromkeys(("del-1", "del-2"), SAMPLE_DELIVERY_DETAIL)
    monkeypatch.setitem(app.dependency_overrides, get_picnic_client, lambda: picnic)
    monkeypatch.setitem(app.dependency_overrides, _opt_picnic_client, lambda: picnic)
    monkeypatch.setattr(page_queue, "_picnic_factory", lambda: picnic)
    link._picnic_factory = link._restock._picnic_factory = lambda: picnic
    return picnic


DECISIONS = {"delivery_id": "del-1", "decisions": [
    {"picnic_id": "s100", "action": "match_existing", "target_barcode": "b3"},
]}


@pytest.mark.parametrize("who, asks", [
    (("POST", "/api/tracked-products/reconcile", None), ["gtin_picnic_id"] * 2 + ["add_product"] * 2),
    (("POST", "/api/tracked-products", _make("4014400900057", 1)), ["get_article_by_gtin", "add_product"]),
    (("POST", "/api/tracked-products/resolve-preview", {"barcode": "4014400900057"}), ["get_article_by_gtin"]),
    (("PATCH", "/api/tracked-products/b1", {"min_quantity": 5}), ["add_product"]),
    (("POST", "/api/inventory/backfill-images", None), ["gtin_picnic_id"] * 3),
    (("POST", "/api/inventory/scan-out", {"barcode": "b1"}), ["add_product"]),
    (("DELETE", "/api/inventory/b1", None), ["add_product"]),
    (("POST", "/api/picnic/import/fetch", None), ["get_delivery"] * 2),
    (("POST", "/api/picnic/import/commit", DECISIONS), ["get_delivery"]),
    (("GET", "/api/picnic/search?q=milch", None), ["search"]),
    (("rule_put", _make("4014400900057", 1)), ["get_article_by_gtin", "add_product"]),
    (("scan_out", {"barcode": "b1", "count": 1, "op": "one-and-the-same"}), ["add_product"]),
    (("item_delete", {"barcode": "b1", "seen": 1}), ["add_product"]),
    (("picnic_search", {"q": "milch"}), ["search"]),
    (("cart_add", {"picnic_id": "s1", "count": 1}), ["add_product"]),
    (("needs_get", {"start": "2026-12-21", "end": "2026-12-27"}), ["get_cart"]),
], ids=lambda case: " ".join(case[:-1]) if isinstance(case, tuple) else "")
async def test_nobody_holds_anything_while_waiting_for_picnic(
    sessions, watched, rules_page, page_queue, link, who, asks
):
    async with sessions() as db:
        db.add_all([
            *(InventoryItem(barcode=code, name=f"Ware {code}", quantity=1) for code in ("b1", "b3", "b4")),
            *(TrackedProduct(barcode=code, picnic_id=picnic_id, name=name, min_quantity=2, target_quantity=5)
              for code, picnic_id, name in (("b1", "s1", "Senf"), ("b2", "s2", "Reis"))),
            PicnicEanLink(ean="b1", picnic_id="s1", source="gtin"),
        ])
        await db.commit()

    if len(who) == 3:
        method, path, body = who
        answer = await rules_page.request(method, path, json=body)
        assert answer.is_success, answer.text
    else:
        answer = await link.execute(_cmd(*who))
        assert answer["ok"], answer
    await page_queue.idle()
    await link.restock_idle()

    asked = [name for name, _ in watched.held]
    assert [name for name in asked if name in asks] == asks, asked
    assert [entry for entry in watched.held if entry[1]] == []


async def test_an_answer_and_its_cart_card_hold_nothing_while_waiting_for_picnic(
    sessions, watched, rules_page, monkeypatch
):
    """The tools of a round share one session, and each may have changed something."""
    env = make_env(monkeypatch, sessions, os.environ["TEST_POSTGRES_URL"])
    env.picnic.use(watched)
    monkeypatch.setitem(app.dependency_overrides, get_session_factory, lambda: sessions)
    monkeypatch.setitem(app.dependency_overrides, get_assistant_picnic, lambda: env.picnic)
    watched.search_results["milch"] = [{"items": [{"id": "s1", "name": "Milch", "display_price": 109}]}]
    card = {"title": "Bestellung", "lines": [{"picnic_id": "s1", "count": 2, "reason": "leer"}]}
    tools = [
        ("search_picnic", {"query": "milch"}), ("propose_cart", card), ("get_delivery_history", {"count": 2}),
        ("get_cart", {}), ("search_picnic", {"query": "reis"}), ("propose_cart", card),
    ]
    calls = [tool_use(f"t{n}", name, given) for n, (name, given) in enumerate(tools)]
    turn = await env.ask(FakeStreamingAI([FakeResponse(calls, "tool_use"), FakeResponse([say("Da.")])]),
                         await env.thread())
    await env.readonly.dispose()
    assert turn.status == "done"
    results = [block for message in await env.messages(turn.thread_id) for block in message.content
               if block["type"] == "tool_result"]
    assert [block for block in results if block.get("is_error")] == []

    assert (await rules_page.post("/api/assistant/proposals/2/apply")).json()["status"] == "running"
    await asyncio.gather(*running_fills.values())

    assert watched.added_products == [("s1", 2)]
    assert [name for name, _ in watched.held] == [
        "search", "get_cart", "get_deliveries", "get_delivery", "get_delivery", "search",   # the answer
        "get_cart", "add_product", "get_cart",                                              # the card
    ]
    assert [entry for entry in watched.held if entry[1]] == []


async def test_a_name_a_person_is_just_giving_survives_relookup_all(sessions, page):
    async with sessions() as db:
        db.add(InventoryItem(barcode="b1", name=UNKNOWN_NAME, quantity=1))
        await db.commit()

    async def person(db) -> None:
        (await inventory_ops.item_for_update(db, "b1")).name = "Hafermilch"

    answer = await _at_the_same_time(sessions, person, page.post("/api/inventory/relookup-all"))
    assert answer.json()["updated"] == 0
    async with sessions() as db:
        assert await db.scalar(select(InventoryItem.name)) == "Hafermilch"


async def test_units_taken_out_in_one_act_are_counted_in_their_order(sessions):
    """They share one timestamp, and Postgres gives such lines in any order: here
    in the one they were stored in."""
    at = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=1)
    async with sessions() as db:
        for row in (2, 3, 1):
            db.add(InventoryLog(
                id=row, barcode="b1", action="scan-out", timestamp=at, quantity_before=6 - row, quantity_after=5 - row,
            ))
            await db.flush()
        await db.commit()
        detail = await get_product_detail(db, "b1", days=30)
    assert (detail.stats.total_consumed, detail.history[-1].quantity_after) == (3, 2)
