"""Groomer task „Gilt als“: stock from other shops counts as the Picnic product it replaces.

Claude and Picnic are fakes (tests.groomer_fakes). The links are real
picnic_ean_links rows, read by the restock and the planner's need as they are.
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.main import app
from app.models.groom import GroomLog
from app.models.inventory import InventoryItem
from app.models.picnic import PicnicEanLink, PicnicProduct
from app.models.tracked_product import TrackedProduct
from app.services import plan_ops
from app.services.ai_json import AIError
from app.services.groomer import equivalent_prompt, equivalents
from app.services.groomer.base import TaskResult
from app.services.picnic.client import get_picnic_client
from app.services.picnic.ean_links import linked_quantity, rule_for_barcode, store_answer, stored_picnic_id
from tests.conftest import TestingSessionLocal
from tests.groomer_fakes import FakeAI, FakePicnic

REWE = "4388844006529"             # REWE Bio Möhren: Picnic's GTIN lookup does not know it
JA = "4337256114567"               # ja! Spaghetti
EIGEN = "EIGEN-0A1B2C3D4E5F"       # a product the household made up, no EAN
MONDAY = "2026-12-21"


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _just_now(moment: datetime | None) -> bool:
    return moment is not None and abs(_now() - moment) < timedelta(minutes=1)


def hit(picnic_id: str, name: str, unit: str = "1 kg", price: int = 199) -> dict:
    return {"id": picnic_id, "name": name, "unit_quantity": unit, "image_id": None,
            "display_price": price}


MOEHREN = hit("s-moehren", "Bio Möhren", "1 kg", 249)


def pick(ean: str, produkt_id: str = "", *, sicher: bool = True, grund: str = "Gleiche Ware.",
         neue_suche: str = "") -> dict:
    return {"ean": ean, "produkt_id": produkt_id, "sicher": sicher, "grund": grund,
            "neue_suche": neue_suche}


def answer(*picks: dict) -> dict:
    return {"zuordnungen": list(picks)}


def item(barcode: str, name: str, quantity: int = 1, category: str = "Gemüse") -> InventoryItem:
    return InventoryItem(barcode=barcode, name=name, quantity=quantity, category=category)


def miss(ean: str, *, days: int = 0, checked: datetime | None = None) -> PicnicEanLink:
    """Picnic's GTIN lookup did not know `ean`, `days` ago."""
    return PicnicEanLink(ean=ean, picnic_id=None, checked_at=_now() - timedelta(days=days),
                         equivalent_checked_at=checked)


def rule() -> TrackedProduct:
    return TrackedProduct(barcode="picnic:s-moehren", picnic_id="s-moehren", name="Bio Möhren",
                          min_quantity=1, target_quantity=3)


async def _promote(db, synthetic: str, barcode: str) -> None:
    """A person moves a `picnic:` restock rule onto `barcode`, as promote_barcode does."""
    old = await db.get(TrackedProduct, synthetic)
    await db.delete(old)
    await db.flush()
    db.add(TrackedProduct(barcode=barcode, picnic_id=old.picnic_id, name=old.name,
                          min_quantity=old.min_quantity, target_quantity=old.target_quantity))


@pytest.fixture(autouse=True)
def no_live_picnic():
    """The need is read without Picnic credentials; the client it is handed is a fake."""
    plan_ops.forget_live_cart()
    app.dependency_overrides[get_picnic_client] = lambda: FakePicnic()
    yield
    app.dependency_overrides.pop(get_picnic_client, None)
    plan_ops.forget_live_cart()


async def _seed(*rows) -> None:
    async with TestingSessionLocal() as db:
        db.add_all(rows)
        await db.commit()


async def _run(picnic, ai, **kwargs) -> TaskResult:
    async with TestingSessionLocal() as db:
        return await equivalents.run(db, picnic, ai, run_id="r1", pause_s=0, **kwargs)


async def _inventory(db, barcode: str) -> InventoryItem:
    return (await db.execute(select(InventoryItem).where(InventoryItem.barcode == barcode))).scalar_one()


async def _link(ean: str) -> PicnicEanLink | None:
    async with TestingSessionLocal() as db:
        return await db.get(PicnicEanLink, ean)


async def _log() -> list[GroomLog]:
    async with TestingSessionLocal() as db:
        return list((await db.execute(select(GroomLog).order_by(GroomLog.id))).scalars())


async def _pending() -> int:
    async with TestingSessionLocal() as db:
        return await equivalents.pending_count(db)


def _sent(ai: FakeAI, index: int = 0) -> list[dict]:
    return json.loads(ai.requests[index]["messages"][0]["content"])


async def _plan_soup(client: AsyncClient) -> None:
    """A soup for Monday that needs one pack of Picnic's carrots."""
    r = await client.post("/api/planner/dishes", json={"name": "Möhrensuppe", "servings": 2, "ingredients": [
        {"name": "Möhren", "amount": "1 kg", "picnic_id": "s-moehren", "picnic_name": "Bio Möhren", "packs": 1}]})
    assert r.status_code == 201, r.text
    r = await client.post("/api/planner/plan/entries",
                          json={"day": MONDAY, "slot": "abend", "dish_id": r.json()["id"]})
    assert r.status_code == 201, r.text


async def _carrots(client: AsyncClient) -> dict:
    r = await client.get("/api/planner/needs", params={"start": MONDAY, "end": MONDAY})
    assert r.status_code == 200, r.text
    (need,) = r.json()["items"]
    return need


async def test_sure_equivalent_writes_the_link_and_counts_as_stock(client: AsyncClient):
    await _seed(item(REWE, "REWE Bio Möhren"), miss(REWE))
    await _plan_soup(client)
    assert (await _carrots(client))["stock"] == 0
    picnic = FakePicnic({"REWE Bio Möhren": [MOEHREN, hit("s-moehren-2", "Bio Möhren", "2 kg", 449)]})
    ai = FakeAI([answer(pick(REWE, "s-moehren", grund="Gleiche Ware, gleiche Größe."))])

    result = await _run(picnic, ai)

    assert result == TaskResult(done=1, changed=1)
    link = await _link(REWE)
    assert (link.picnic_id, link.source) == ("s-moehren", "equivalent")
    assert _just_now(link.checked_at) and _just_now(link.equivalent_checked_at)
    [entry] = await _log()
    assert (entry.kind, entry.target, entry.status, entry.unsure, entry.run_id) == (
        "equivalent", f"ean:{REWE}", "applied", False, "r1")
    assert (entry.before, entry.after) == (
        {"picnic_id": None, "had_row": True}, {"picnic_id": "s-moehren", "picnic_name": "Bio Möhren"})
    assert entry.summary == "„REWE Bio Möhren“ gilt als Picnic „Bio Möhren 1 kg“"
    assert entry.reason == "Gleiche Ware, gleiche Größe."
    [request] = ai.requests
    assert request["system"] == equivalents.EQUIVALENT_PROMPT
    assert request["output_config"] == {
        "effort": "medium", "format": {"type": "json_schema", "schema": equivalents.EQUIVALENT_SCHEMA}}
    assert _sent(ai) == [{"ean": REWE, "artikel": "REWE Bio Möhren", "kategorie": "Gemüse", "kandidaten": [
        {"id": "s-moehren", "name": "Bio Möhren", "packung": "1 kg", "preis_cent": 249},
        {"id": "s-moehren-2", "name": "Bio Möhren", "packung": "2 kg", "preis_cent": 449}]}]
    carrots = await _carrots(client)
    assert (carrots["stock"], carrots["missing"]) == (1, 0)
    assert carrots["equivalent_stock"] == [{"name": "REWE Bio Möhren", "quantity": 1}]
    assert await _pending() == 0


async def test_equivalent_feeds_the_restock_rule():
    await _seed(item(REWE, "REWE Bio Möhren", 2), miss(REWE), rule())
    async with TestingSessionLocal() as db:
        assert await rule_for_barcode(db, REWE) is None

    await _run(FakePicnic({"REWE Bio Möhren": [MOEHREN]}), FakeAI([answer(pick(REWE, "s-moehren"))]))

    async with TestingSessionLocal() as db:
        found = await rule_for_barcode(db, REWE)
        assert found.barcode == "picnic:s-moehren"
        assert await linked_quantity(db, found) == 2


async def test_custom_product_gets_an_equivalent_without_a_link_row():
    await _seed(item(EIGEN, "Äpfel vom Markt", 3, "Obst"))
    assert await _link(EIGEN) is None and await _pending() == 1

    await _run(FakePicnic({"Äpfel vom Markt": [hit("s-elstar", "Elstar Äpfel")]}),
               FakeAI([answer(pick(EIGEN, "s-elstar"))]))

    link = await _link(EIGEN)
    assert (link.picnic_id, link.source) == ("s-elstar", "equivalent")
    [entry] = await _log()
    assert entry.before == {"picnic_id": None, "had_row": False}
    async with TestingSessionLocal() as db:
        assert await stored_picnic_id(db, EIGEN) == (True, "s-elstar")


async def test_unsure_is_suggested_checked_and_not_linked(client: AsyncClient):
    await _seed(item(REWE, "REWE Bio Möhren"), miss(REWE), item(EIGEN, "Möhren lose"),
                item(JA, "ja! Spaghetti"), miss(JA))
    picnic = FakePicnic({"REWE Bio Möhren": [MOEHREN], "Möhren lose": [MOEHREN],
                         "ja! Spaghetti": [hit("s-spaghetti", "Spaghetti", "500 g")]})
    ai = FakeAI([answer(pick(REWE, "s-moehren", sicher=False, grund="Größe steht nicht dabei."),
                        pick(EIGEN, "s-moehren", sicher=False), pick(JA, "s-spaghetti", sicher=False))])

    result = await _run(picnic, ai)

    assert result == TaskResult(done=3, changed=0, suggested=3)
    for ean in (REWE, EIGEN, JA):   # EIGEN got a row to hold the mark
        link = await _link(ean)
        assert (link.picnic_id, link.source, _just_now(link.equivalent_checked_at)) == (None, "gtin", True)
    rewe, eigen, ja = await _log()
    assert (rewe.status, rewe.unsure, rewe.reason) == ("suggested", True, "Größe steht nicht dabei.")
    assert (rewe.before, rewe.after) == (
        {"picnic_id": None, "had_row": True}, {"picnic_id": "s-moehren", "picnic_name": "Bio Möhren"})
    assert eigen.before == {"picnic_id": None, "had_row": False}
    assert await _pending() == 0
    r = await client.get("/api/groomer/log", params={"open": "true"})
    assert {row["id"] for row in r.json()} == {rewe.id, eigen.id, ja.id}

    for entry in (rewe, eigen):
        r = await client.post(f"/api/groomer/log/{entry.id}/accept")
        assert r.status_code == 200, r.text
        assert (r.json()["status"], r.json()["unsure"]) == ("applied", False)
    for ean in (REWE, EIGEN):
        link = await _link(ean)
        assert (link.picnic_id, link.source) == ("s-moehren", "equivalent")

    # Picnic's GTIN lookup knows the spaghetti by now: the suggestion is out of date.
    async with TestingSessionLocal() as db:
        await store_answer(db, JA, "s-ja-spaghetti")
        await db.commit()
    r = await client.post(f"/api/groomer/log/{ja.id}/accept")
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "Der Artikel ist inzwischen einem Picnic-Produkt zugeordnet."
    assert ((await _link(JA)).picnic_id, (await _log())[2].status) == ("s-ja-spaghetti", "suggested")


async def test_no_match_is_marked_checked_and_not_asked_again():
    await _seed(item(REWE, "REWE Bio Möhren"), miss(REWE), item(EIGEN, "Omas Pflaumenmus", category="Aufstrich"))
    picnic = FakePicnic({"REWE Bio Möhren": [hit("s-saft", "Möhrensaft", "0,7 l")]})
    ai = FakeAI([answer(pick(REWE, grund="Saft ist kein Gemüse."), pick(EIGEN, grund="Selbst gekocht."))])

    assert await _run(picnic, ai) == TaskResult(done=2)

    for ean in (REWE, EIGEN):
        link = await _link(ean)
        assert (link.picnic_id, _just_now(link.equivalent_checked_at)) == (None, True)
    assert await _log() == []
    picnic, ai = FakePicnic(), FakeAI([])
    assert await _run(picnic, ai) == TaskResult()
    assert picnic.searches == [] and ai.requests == []


async def test_a_second_search_with_the_models_term():
    await _seed(item(JA, "ja! Spaghetti Nr. 5"), miss(JA), item(REWE, "REWE Bio Möhren"), miss(REWE))
    picnic = FakePicnic({"ja! Spaghetti Nr. 5": [hit("s-vk", "Vollkorn Spaghetti", "500 g")],
                         "Spaghetti": [hit("s-spaghetti", "Spaghetti", "500 g")]})
    ai = FakeAI([answer(pick(JA, neue_suche="Spaghetti"), pick(REWE, neue_suche="Möhren")),
                 answer(pick(JA, "s-spaghetti"), pick(REWE, neue_suche="Karotten"))])

    result = await _run(picnic, ai)

    assert picnic.searches == ["ja! Spaghetti Nr. 5", "REWE Bio Möhren", "Spaghetti", "Möhren"]
    assert [c["id"] for c in _sent(ai, 1)[0]["kandidaten"]] == ["s-spaghetti", "s-vk"]
    assert (await _link(JA)).picnic_id == "s-spaghetti"
    link = await _link(REWE)          # nothing in round two either; no third round
    assert (link.picnic_id, _just_now(link.equivalent_checked_at)) == (None, True)
    assert result == TaskResult(done=2, changed=1)


async def test_search_failure_leaves_the_case_open():
    erbsen = "4000000000006"
    await _seed(item(REWE, "REWE Bio Möhren"), miss(REWE), item(JA, "ja! Spaghetti"), miss(JA),
                item(EIGEN, "Äpfel vom Markt"), item(erbsen, "Gut & Günstig Erbsen"), miss(erbsen))
    picnic = FakePicnic({"REWE Bio Möhren": [MOEHREN]}, fail_after=3)
    ai = FakeAI([answer(pick(REWE, "s-moehren"), pick(JA, neue_suche="Spaghetti"))])

    result = await _run(picnic, ai)

    # None after the failure, also not the better term for the spaghetti.
    assert picnic.searches == ["REWE Bio Möhren", "ja! Spaghetti", "Äpfel vom Markt"]
    assert (result.error, result.done) == (equivalents.PICNIC_FAILED, 1)
    assert [case["ean"] for case in _sent(ai)] == [REWE, JA]
    assert (await _link(REWE)).picnic_id == "s-moehren"
    for ean in (JA, erbsen):
        assert (await _link(ean)).equivalent_checked_at is None
    assert await _link(EIGEN) is None
    assert await _pending() == 3


async def test_answers_outside_the_batch_are_ignored():
    await _seed(item(REWE, "REWE Bio Möhren"), miss(REWE), item(JA, "ja! Spaghetti"), miss(JA))
    ai = FakeAI([answer(pick(REWE, "s-anderes"),           # not among its candidates
                        pick(JA, "s-moehren"),               # beyond the limit: not asked
                        pick("4000000000000", "s-moehren"))])

    result = await _run(FakePicnic({"REWE Bio Möhren": [MOEHREN]}), ai, limit=1)

    assert (result.done, result.more) == (0, False)          # settled nothing: no follow-up
    assert [case["ean"] for case in _sent(ai)] == [REWE]
    for ean in (REWE, JA):
        link = await _link(ean)
        assert (link.picnic_id, link.equivalent_checked_at) == (None, None)
    assert await _link("4000000000000") is None and await _log() == []
    assert await _pending() == 2


async def test_limit_caps_the_cases_and_reports_more():
    await _seed(item(REWE, "REWE Bio Möhren"), miss(REWE), item(JA, "ja! Spaghetti"), miss(JA))

    result = await _run(FakePicnic({"REWE Bio Möhren": [MOEHREN]}),
                        FakeAI([answer(pick(REWE, "s-moehren"))]), limit=1)

    assert (result.done, result.more) == (1, True)
    assert await _pending() == 1


async def test_rows_with_a_product_zero_stock_or_placeholder_barcode_are_not_pending():
    await _seed(
        item("8000270013122", "Barilla Spaghetti"), PicnicEanLink(ean="8000270013122", picnic_id="s200"),
        item("4000000000001", "Quark"),
        PicnicEanLink(ean="4000000000001", picnic_id="s201", source="equivalent"),
        item(REWE, "REWE Bio Möhren", quantity=0), miss(REWE),
        item("picnic:s300", "Hafermilch"), miss("picnic:s300"),
        item("4000000000002", "Tofu"),                                     # waits for the EAN reconcile
        item("4000000000003", "Tempeh"), miss("4000000000003", checked=_now()),
        item("4000000000004", "Sahne"), miss("4000000000004", days=31),   # the catalog pairs it
        PicnicProduct(picnic_id="s400", ean="4000000000004", name="Schlagsahne"),
        item("4000000000005", "Unbekanntes Produkt"), miss("4000000000005"),
        item(JA, "ja! Spaghetti"), miss(JA),
    )
    assert await _pending() == 1
    picnic = FakePicnic()

    await _run(picnic, FakeAI([answer()]))

    assert picnic.searches == ["ja! Spaghetti"]


async def test_rows_a_rule_or_the_catalog_already_counts_are_not_pending():
    """A person's restock rule on the barcode or the catalog's EAN pairing makes the row count
    already; the groomer must not count it as something else."""
    paired = "4000000000007"
    await _seed(item(REWE, "REWE Bio Möhren"), miss(REWE), item(EIGEN, "Möhren vom Hof"),
                item(paired, "Schlagsahne"), miss(paired))
    assert await _pending() == 3
    await _seed(TrackedProduct(barcode=REWE, picnic_id="s-rewe", name="Möhren", min_quantity=1,
                               target_quantity=2),
                TrackedProduct(barcode=EIGEN, picnic_id="s-hof", name="Möhren", min_quantity=1,
                               target_quantity=2),
                PicnicProduct(picnic_id="s-sahne", ean=paired, name="Schlagsahne"))

    assert await _pending() == 0
    picnic, ai = FakePicnic(), FakeAI([])
    assert await _run(picnic, ai) == TaskResult()
    assert picnic.searches == [] and ai.requests == []


class MeanwhileAI(FakeAI):
    """Runs `meanwhile` (other requests, committed) while Claude is being asked."""

    def __init__(self, answers: list[dict], meanwhile) -> None:
        super().__init__(answers)
        self.meanwhile = meanwhile

    async def _create(self, **kwargs):
        await self.meanwhile()
        return await super()._create(**kwargs)


async def test_items_changed_while_claude_is_asked_are_left_alone():
    found, paired, used_up, gone, renamed, promoted = (f"40000000000{n}" for n in range(11, 17))
    rows = [(found, 0), (paired, 31), (used_up, 0), (gone, 0), (renamed, 0), (promoted, 0), (REWE, 0)]
    await _seed(*[row for ean, days in rows for row in (item(ean, "REWE Bio Möhren"), miss(ean, days=days))],
                TrackedProduct(barcode="picnic:s-rewe", picnic_id="s-rewe", name="Möhren",
                               min_quantity=1, target_quantity=2))

    async def meanwhile():
        # These writes only go through if the run holds no write of its own.
        async with TestingSessionLocal() as other:
            await store_answer(other, found, "s-gefunden")                          # the reconcile found it
            other.add(PicnicProduct(picnic_id="s-gepaart", ean=paired, name="Möhren"))
            (await _inventory(other, used_up)).quantity = 0
            await other.delete(await _inventory(other, gone))
            (await _inventory(other, renamed)).name = "Pastinaken"
            await _promote(other, "picnic:s-rewe", promoted)
            await other.commit()

    ai = MeanwhileAI([answer(*[pick(ean, "s-moehren") for ean, _ in rows])], meanwhile)

    result = await _run(FakePicnic({"REWE Bio Möhren": [MOEHREN]}), ai)

    assert result == TaskResult(done=1, changed=1)
    assert [entry.target for entry in await _log()] == [f"ean:{REWE}"]
    assert ((await _link(found)).picnic_id, (await _link(REWE)).picnic_id) == ("s-gefunden", "s-moehren")
    for ean in (paired, used_up, gone, renamed, promoted):
        link = await _link(ean)
        assert (link.picnic_id, link.equivalent_checked_at) == (None, None)


async def _scan_spaghetti() -> None:
    """A person scanning a pack meanwhile; blocks, then fails, while the run holds a write."""
    async with TestingSessionLocal() as other:
        (await _inventory(other, "8000270013122")).quantity += 1
        await other.commit()


class ScanningPicnic(FakePicnic):
    async def search(self, query):
        await _scan_spaghetti()
        return await super().search(query)


class ScanningAI(FakeAI):
    async def _create(self, **kwargs):
        await _scan_spaghetti()
        return await super()._create(**kwargs)


async def test_nothing_is_held_uncommitted_while_waiting_on_picnic_or_claude():
    await _seed(item("8000270013122", "Barilla Spaghetti", 0), PicnicEanLink(ean="8000270013122", picnic_id="s200"),
                item(REWE, "REWE Bio Möhren"), miss(REWE), item(JA, "ja! Spaghetti"), miss(JA),
                item(EIGEN, "Omas Pflaumenmus"))
    picnic = ScanningPicnic({"REWE Bio Möhren": [MOEHREN], "Spaghetti": [hit("s-spaghetti", "Spaghetti", "500 g")]})
    ai = ScanningAI([answer(pick(REWE, "s-moehren"), pick(JA, neue_suche="Spaghetti"), pick(EIGEN)),
                     answer(pick(JA, "s-spaghetti", sicher=False))])

    result = await _run(picnic, ai)

    assert result == TaskResult(done=3, changed=1, suggested=1)
    assert len(picnic.searches) == 4 and len(ai.requests) == 2
    async with TestingSessionLocal() as db:
        assert (await _inventory(db, "8000270013122")).quantity == 6      # every scan went through at once


async def test_an_ai_error_propagates_and_marks_nothing():
    await _seed(item(REWE, "REWE Bio Möhren"), miss(REWE))

    with pytest.raises(AIError):
        await _run(FakePicnic({"REWE Bio Möhren": [MOEHREN]}), FakeAI([]))

    link = await _link(REWE)
    assert (link.picnic_id, link.equivalent_checked_at) == (None, None)
    assert await _log() == [] and await _pending() == 1


async def test_without_an_api_key_picnic_is_not_searched():
    await _seed(item(REWE, "REWE Bio Möhren"), miss(REWE))
    picnic, ai = FakePicnic({"REWE Bio Möhren": [MOEHREN]}), FakeAI([], api_key=None)

    with pytest.raises(AIError) as caught:
        await _run(picnic, ai)

    assert caught.value.kind == "no_key"
    assert (picnic.searches, ai.requests) == ([], [])


async def test_without_picnic_nothing_is_done():
    await _seed(item(REWE, "REWE Bio Möhren"), miss(REWE))
    ai = FakeAI([])

    assert await _run(None, ai) == TaskResult()
    assert ai.requests == []


async def test_undo_removes_the_link_and_refuses_after_a_change(client: AsyncClient):
    await _seed(item(REWE, "REWE Bio Möhren", 2), miss(REWE), item(JA, "ja! Spaghetti"), miss(JA), rule())
    await _plan_soup(client)
    picnic = FakePicnic({"REWE Bio Möhren": [MOEHREN], "ja! Spaghetti": [hit("s-spaghetti", "Spaghetti", "500 g")]})
    await _run(picnic, FakeAI([answer(pick(REWE, "s-moehren"), pick(JA, "s-spaghetti"))]))
    carrots, spaghetti = await _log()
    assert (await _carrots(client))["stock"] == 2

    r = await client.post(f"/api/groomer/log/{carrots.id}/undo")
    assert r.status_code == 200, r.text
    link = await _link(REWE)
    assert (link.picnic_id, link.source, _just_now(link.checked_at)) == (None, "gtin", True)
    assert link.equivalent_checked_at is not None and await _pending() == 0   # not suggested again
    # Neither the restock nor the need counts the carrots any more.
    async with TestingSessionLocal() as db:
        assert await rule_for_barcode(db, REWE) is None
        assert await linked_quantity(db, await db.get(TrackedProduct, "picnic:s-moehren")) == 0
    need = await _carrots(client)
    assert (need["stock"], need["equivalent_stock"]) == (0, [])

    # Picnic's GTIN lookup knows the spaghetti by now: undo must not take that link away.
    async with TestingSessionLocal() as db:
        await store_answer(db, JA, "s-ja-spaghetti")
        await db.commit()
    r = await client.post(f"/api/groomer/log/{spaghetti.id}/undo")
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "Die Zuordnung wurde inzwischen geändert."
    link = await _link(JA)
    assert (link.picnic_id, link.source, (await _log())[1].status) == ("s-ja-spaghetti", "gtin", "applied")


async def test_accept_refuses_after_a_rule_was_put_on_the_barcode(client: AsyncClient):
    await _seed(item(EIGEN, "Möhren vom Hof"), TrackedProduct(
        barcode="picnic:s-hof", picnic_id="s-hof", name="Möhren", min_quantity=1, target_quantity=2))
    await _run(FakePicnic({"Möhren vom Hof": [MOEHREN]}),
               FakeAI([answer(pick(EIGEN, "s-moehren", sicher=False))]))
    [entry] = await _log()
    async with TestingSessionLocal() as db:
        await _promote(db, "picnic:s-hof", EIGEN)
        await db.commit()

    r = await client.post(f"/api/groomer/log/{entry.id}/accept")

    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "Der Artikel ist inzwischen einem Picnic-Produkt zugeordnet."
    assert ((await _link(EIGEN)).picnic_id, (await _log())[0].status) == (None, "suggested")


async def test_the_groomer_never_touches_the_cart():
    """FakePicnic raises on anything but a search; with a rule far below its minimum the run still completes."""
    await _seed(item(REWE, "REWE Bio Möhren"), miss(REWE),
                TrackedProduct(barcode="picnic:s-moehren", picnic_id="s-moehren", name="Bio Möhren",
                               min_quantity=5, target_quantity=6))

    result = await _run(FakePicnic({"REWE Bio Möhren": [MOEHREN]}), FakeAI([answer(pick(REWE, "s-moehren"))]))

    assert result == TaskResult(done=1, changed=1)


async def test_pause_between_picnic_searches(monkeypatch):
    events: list[tuple] = []

    async def sleep(seconds):
        events.append(("sleep", seconds))

    class RecordingPicnic(FakePicnic):
        async def search(self, query):
            events.append(("search", query))
            return await super().search(query)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    await _seed(item(REWE, "REWE Bio Möhren"), miss(REWE), item(JA, "ja! Spaghetti"), miss(JA))
    ai = FakeAI([answer(pick(REWE, neue_suche="Möhren"), pick(JA)), answer(pick(REWE))])

    async with TestingSessionLocal() as db:
        await equivalents.run(db, RecordingPicnic(), ai, run_id="r1", pause_s=2.5)

    assert events == [("search", "REWE Bio Möhren"), ("sleep", 2.5), ("search", "ja! Spaghetti"),
                      ("sleep", 2.5), ("search", "Möhren")]


def test_the_schema_matches_what_the_app_parses():
    """EQUIVALENT_SCHEMA is what Claude is held to; the answer models are what the app reads."""
    item_schema = equivalents.EQUIVALENT_SCHEMA["properties"]["zuordnungen"]["items"]
    assert set(item_schema["required"]) == set(item_schema["properties"]) == set(
        equivalent_prompt.Zuordnung.model_fields) == {"ean", "produkt_id", "sicher", "grund", "neue_suche"}
    assert item_schema["additionalProperties"] is False


def test_the_prompt_is_unsure_when_the_size_is_open():
    """A pack in the house counts as a whole pack, so a guessed size must not be applied by itself."""
    prompt = equivalent_prompt.EQUIVALENT_PROMPT
    assert "Setze sicher auf false, wenn die Packungsgröße offen ist" in prompt
    assert "ja! Spaghetti" not in prompt            # read like an exclamation


def test_the_prompt_asks_the_shopping_list_question():
    assert ("Würde jemand, der das Picnic-Produkt auf dem Einkaufszettel hat, es streichen, weil "
            "dieser Artikel im Haus ist?") in equivalents.EQUIVALENT_PROMPT
