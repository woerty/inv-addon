"""Groomer task „Inventar aufräumen“: names for unknown items, categories from one short list.

Claude is a fake (tests.groomer_fakes); the barcode databases are replaced
through app.services.groomer.inventory.lookup_barcode, for every test here.
Rows, log lines and the inventory history are real database rows.
"""

import json
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select, update

from app.models.groom import GroomLog
from app.models.inventory import InventoryItem
from app.models.log import InventoryLog
from app.models.picnic import PicnicEanLink, PicnicProduct
from app.services.ai_json import AIError
from app.services.barcode import FALLBACK
from app.services.groomer import base, equivalents, inventory, inventory_prompt
from app.services.groomer.base import TaskResult
from app.services.picnic.catalog import picnic_image_url
from tests.conftest import TestingSessionLocal
from tests.groomer_fakes import FakeAI

UNKNOWN = "Unbekanntes Produkt"
SOUP = "Pflanzliche Lebensmittel und Getränke, Pflanzliche Lebensmittel, Getreide und Kartoffeln, Brote"
EARLIER = datetime(2026, 12, 1, 8, 0)


def ean(n: int) -> str:
    return f"40000000001{n:02d}"


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _just_now(moment: datetime | None) -> bool:
    return moment is not None and abs(_now() - moment) < timedelta(minutes=1)


def row(barcode: str, name: str, category: str = "Unbekannt", *, quantity: int = 1,
        groomed_at: datetime | None = None, image_url: str | None = None,
        updated: datetime | None = None) -> InventoryItem:
    item = InventoryItem(barcode=barcode, name=name, category=category, quantity=quantity,
                         groomed_at=groomed_at, image_url=image_url)
    if updated is not None:
        item.updated_date = updated
    return item


def art(barcode: str, name: str, kategorie: str, *, sicher: bool = True) -> dict:
    return {"barcode": barcode, "name": name, "kategorie": kategorie, "name_sicher": sicher}


def answer(*items: dict) -> dict:
    return {"artikel": list(items)}


def found(name: str, category: str = "Unbekannt", image_url: str | None = None) -> dict:
    return {"name": name, "category": category, "image_url": image_url}


class Lookups:
    """Stands in for the barcode databases: answers from `results`, raises from `errors`,
    runs `meanwhile(barcode)` (other requests, committed) while it is being asked."""

    def __init__(self) -> None:
        self.results: dict[str, dict] = {}
        self.errors: dict[str, Exception] = {}
        self.meanwhile = None
        self.calls: list[str] = []

    async def __call__(self, barcode: str) -> dict:
        self.calls.append(barcode)
        if self.meanwhile is not None:
            await self.meanwhile(barcode)
        if barcode in self.errors:
            raise self.errors[barcode]
        return dict(self.results.get(barcode, FALLBACK))


@pytest.fixture(autouse=True)
def lookups(monkeypatch) -> Lookups:
    fake = Lookups()
    monkeypatch.setattr(inventory, "lookup_barcode", fake)
    return fake


async def _seed(*rows) -> None:
    async with TestingSessionLocal() as db:
        db.add_all(rows)
        await db.commit()


async def _tidy(ai, **kwargs) -> TaskResult:
    async with TestingSessionLocal() as db:
        return await inventory.tidy(db, ai, run_id="r1", **kwargs)


async def _name_unknown(**kwargs) -> TaskResult:
    async with TestingSessionLocal() as db:
        return await inventory.name_unknown(db, run_id="r1", **kwargs)


async def _row(db, barcode: str) -> InventoryItem | None:
    return (await db.execute(select(InventoryItem).where(InventoryItem.barcode == barcode))).scalar_one_or_none()


async def _item(barcode: str) -> InventoryItem | None:
    async with TestingSessionLocal() as db:
        return await _row(db, barcode)


async def _edit(barcode: str, **values) -> None:
    """A change made elsewhere (a person, an import): not through the groomer."""
    async with TestingSessionLocal() as db:
        await db.execute(update(InventoryItem).where(InventoryItem.barcode == barcode).values(**values))
        await db.commit()


async def _delete(barcode: str) -> None:
    async with TestingSessionLocal() as db:
        await db.execute(delete(InventoryItem).where(InventoryItem.barcode == barcode))
        await db.commit()


async def _log() -> list[GroomLog]:
    async with TestingSessionLocal() as db:
        return list((await db.execute(select(GroomLog).order_by(GroomLog.id))).scalars())


async def _names() -> list[GroomLog]:
    return [entry for entry in await _log() if entry.kind == "inventory_name"]


async def _history() -> list[InventoryLog]:
    async with TestingSessionLocal() as db:
        return list((await db.execute(select(InventoryLog).order_by(InventoryLog.id))).scalars())


async def _pending() -> int:
    async with TestingSessionLocal() as db:
        return await inventory.pending_count(db)


async def _unknown() -> int:
    async with TestingSessionLocal() as db:
        return await inventory.unknown_count(db)


def _sent(ai: FakeAI, index: int = 0) -> list[dict]:
    return json.loads(ai.requests[index]["messages"][0]["content"])


async def test_categories_are_normalised_and_logged_once_per_run():
    brot, apfelmus, bier = ean(1), ean(2), ean(3)
    long_soup = SOUP + ", " + ", ".join(f"Schlagwort {i}" for i in range(20))
    await _seed(row(brot, "Vollkornbrot", long_soup),
                row(apfelmus, "Apfelmus", "en:fruits-based-foods, Apfelmus, Desserts"),
                row(bier, "Tyskie", "Getränke, Alkoholische Getränke, Biere"))
    assert await _pending() == 3
    ai = FakeAI([answer(art(brot, "Vollkornbrot", "Brot & Backwaren"),
                        art(apfelmus, "Apfelmus", "Konserven & Fertiggerichte")),
                 answer(art(bier, "Tyskie", "Alkohol"))])

    result = await _tidy(ai, batch=2)

    assert result == TaskResult(done=3, changed=3)
    items = [await _item(barcode) for barcode in (brot, apfelmus, bier)]
    assert [(i.name, i.category, _just_now(i.groomed_at)) for i in items] == [
        ("Vollkornbrot", "Brot & Backwaren", True), ("Apfelmus", "Konserven & Fertiggerichte", True),
        ("Tyskie", "Alkohol", True)]
    [entry] = await _log()            # one row for the run, extended by the second batch
    assert (entry.kind, entry.target, entry.status, entry.unsure, entry.run_id) == (
        "inventory_categories", "run:r1", "applied", False, "r1")
    assert entry.before == {brot: long_soup, apfelmus: "en:fruits-based-foods, Apfelmus, Desserts",
                            bier: "Getränke, Alkoholische Getränke, Biere"}
    assert entry.after == {brot: "Brot & Backwaren", apfelmus: "Konserven & Fertiggerichte", bier: "Alkohol"}
    assert entry.summary == "3 Artikel in Kategorien einsortiert"
    assert await _history() == []     # no name changed
    request = ai.requests[0]
    assert request["system"] == inventory.TIDY_PROMPT
    assert request["output_config"] == {
        "effort": "low", "format": {"type": "json_schema", "schema": inventory.TIDY_SCHEMA}}
    assert _sent(ai) == [
        {"barcode": brot, "name": "Vollkornbrot", "eigen": False, "kategorie": long_soup[:160], "picnic_name": ""},
        {"barcode": apfelmus, "name": "Apfelmus", "eigen": False,
         "kategorie": "en:fruits-based-foods, Apfelmus, Desserts", "picnic_name": ""}]
    assert [a["barcode"] for a in _sent(ai, 1)] == [bier]
    assert await _pending() == 0


async def test_schema_offers_exactly_the_category_list():
    assert inventory.CATEGORIES == (
        "Obst & Gemüse", "Fleisch & Fisch", "Fleischersatz", "Milchprodukte & Eier", "Käse",
        "Brot & Backwaren", "Nudeln, Reis & Getreide", "Konserven & Fertiggerichte", "Saucen & Gewürze",
        "Backzutaten", "Süßes & Snacks", "Frühstück & Aufstriche", "Tiefkühl", "Getränke", "Alkohol",
        "Tierbedarf", "Haushalt & Drogerie", "Sonstiges")
    await _seed(row(ean(1), "Milch"))
    ai = FakeAI([answer(art(ean(1), "Milch", "Milchprodukte & Eier"))])

    await _tidy(ai)

    schema = ai.requests[0]["output_config"]["format"]["schema"]
    item = schema["properties"]["artikel"]["items"]
    assert item["properties"]["kategorie"] == {"type": "string", "enum": list(inventory.CATEGORIES)}
    for part, model in ((schema, inventory_prompt.Antwort), (item, inventory_prompt.Artikel)):
        assert set(part["required"]) == set(part["properties"]) == set(model.model_fields)
        assert part["additionalProperties"] is False
    for category in inventory.CATEGORIES:   # the prompt says what belongs where
        assert f"„{category}“" in inventory.TIDY_PROMPT


async def test_sure_rename_is_applied_with_an_inventory_log_line():
    chips, lang, leer, milch = ean(1), ean(2), ean(3), ean(4)
    await _seed(row(chips, "tortilla wild paprika", "Snacks"), row(lang, "Haferdrink", "Pflanzendrinks"),
                row(leer, "Kaffee", "Getränke"), row(milch, "Milch ", "Milchprodukte & Eier"))
    ai = FakeAI([answer(art(chips, "  Tortilla Chips Wild Paprika ", "Süßes & Snacks"),
                        art(lang, "H" * 81, "Milchprodukte & Eier"),     # too long: no rename
                        art(leer, "   ", "Getränke"),                     # empty: no rename
                        art(milch, "Milch", "Milchprodukte & Eier"))])    # only the space differs: no rename

    result = await _tidy(ai)

    assert result == TaskResult(done=4, changed=2)
    assert [(await _item(b)).name for b in (chips, lang, leer, milch)] == [
        "Tortilla Chips Wild Paprika", "Haferdrink", "Kaffee", "Milch "]
    [entry] = await _names()
    assert (entry.target, entry.status, entry.unsure, entry.run_id) == (
        f"inventory:{chips}", "applied", False, "r1")
    assert (entry.before, entry.after) == (
        {"name": "tortilla wild paprika"}, {"name": "Tortilla Chips Wild Paprika"})
    assert entry.summary == "„tortilla wild paprika“ heißt jetzt „Tortilla Chips Wild Paprika“"
    [line] = await _history()
    assert (line.barcode, line.action, line.details, line.name) == (
        chips, "update", "Pflege: tortilla wild paprika → Tortilla Chips Wild Paprika",
        "Tortilla Chips Wild Paprika")
    assert (line.quantity_before, line.quantity_after) == (None, None)


async def test_unsure_rename_is_only_suggested(client: AsyncClient):
    mix, spezi = ean(1), ean(2)
    await _seed(row(mix, "LIEBLINGS MIX 6X25G", "Snacks"), row(spezi, "KB SPEZIAL", "en:beverages"))
    ai = FakeAI([answer(art(mix, "Lieblings-Mix Schokoriegel", "Süßes & Snacks", sicher=False),
                        art(spezi, "Spezi", "Getränke", sicher=False))])

    result = await _tidy(ai)

    assert result == TaskResult(done=2, changed=2, suggested=2)     # changed: the categories
    for barcode, name in ((mix, "LIEBLINGS MIX 6X25G"), (spezi, "KB SPEZIAL")):
        item = await _item(barcode)
        assert (item.name, _just_now(item.groomed_at)) == (name, True)
    mix_entry, spezi_entry = await _names()
    assert (mix_entry.status, mix_entry.unsure, mix_entry.after) == (
        "suggested", True, {"name": "Lieblings-Mix Schokoriegel"})
    assert mix_entry.summary == "„LIEBLINGS MIX 6X25G“ umbenennen in „Lieblings-Mix Schokoriegel“"
    assert await _history() == []
    r = await client.get("/api/groomer/log", params={"open": "true"})
    assert {entry["id"] for entry in r.json()} == {mix_entry.id, spezi_entry.id}

    r = await client.post(f"/api/groomer/log/{mix_entry.id}/accept")
    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["unsure"]) == ("applied", False)
    assert (await _item(mix)).name == "Lieblings-Mix Schokoriegel"
    [line] = await _history()
    assert line.details == "Pflege: LIEBLINGS MIX 6X25G → Lieblings-Mix Schokoriegel"

    await _edit(spezi, name="Paulaner Spezi")
    r = await client.post(f"/api/groomer/log/{spezi_entry.id}/accept")
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "Der Artikel wurde inzwischen umbenannt."
    assert ((await _item(spezi)).name, (await _names())[1].status) == ("Paulaner Spezi", "suggested")


async def test_unanswered_and_unknown_barcodes():
    asked, unanswered, off_list, groomed = ean(1), ean(2), ean(3), ean(4)
    await _seed(row(asked, "Milch", "Milch"), row(unanswered, "Quark", "Quark"), row(off_list, "Senf", "Senf"),
                row(groomed, "Butter", "Butter", groomed_at=EARLIER))
    ai = FakeAI([answer(art(asked, "Milch", "Milchprodukte & Eier"),
                        art(off_list, "Senf", "Gewürze"),              # not a category of the list
                        art(groomed, "Margarine", "Sonstiges"),        # not asked
                        art("4999999999999", "Gouda", "Käse"))])       # no such row

    result = await _tidy(ai)

    assert result == TaskResult(done=1, changed=1)
    for barcode, category in ((unanswered, "Quark"), (off_list, "Senf")):
        item = await _item(barcode)
        assert (item.category, item.groomed_at) == (category, None)      # open for the next run
    item = await _item(groomed)
    assert (item.name, item.category, item.groomed_at) == ("Butter", "Butter", EARLIER)
    assert await _item("4999999999999") is None
    [entry] = await _log()
    assert entry.after == {asked: "Milchprodukte & Eier"}
    assert await _pending() == 2


async def test_groomed_rows_are_not_sent_again():
    await _seed(row(ean(1), "Milch", SOUP), row(ean(2), "Butter", groomed_at=EARLIER), row(ean(3), UNKNOWN))
    ai = FakeAI([answer(art(ean(1), "Milch", "Milchprodukte & Eier"))])

    await _tidy(ai)
    again = await _tidy(ai)

    assert [a["barcode"] for a in _sent(ai)] == [ean(1)]
    assert (again, len(ai.requests)) == (TaskResult(), 1)


async def test_limit_reports_more():
    codes = [ean(n) for n in range(1, 6)]
    await _seed(row(codes[0], "Leere Packung", quantity=0), *[row(c, f"Artikel {c}") for c in codes[1:]])
    ai = FakeAI([answer(*[art(c, f"Artikel {c}", "Sonstiges") for c in codes[1:3]])])

    result = await _tidy(ai, limit=2, batch=2)

    assert (result.done, result.more, len(ai.requests)) == (2, True, 1)
    assert [a["barcode"] for a in _sent(ai)] == codes[1:3]           # in stock first, then by id
    assert await _pending() == 3


async def test_a_run_that_settles_nothing_asks_for_no_follow_up():
    await _seed(*[row(ean(n), f"Artikel {n}") for n in range(1, 4)])

    result = await _tidy(FakeAI([answer()]), limit=2)

    assert (result.done, result.more) == (0, False)
    assert await _pending() == 3


async def test_a_category_from_the_list_is_kept():
    kaese, chips = ean(1), ean(2)
    await _seed(row(kaese, "GOUDA JUNG", "Käse"), row(chips, "Chips", "Snacks"))
    ai = FakeAI([answer(art(kaese, "Gouda jung", "Milchprodukte & Eier"),
                        art(chips, "Chips", "süßes & snacks"))])        # the case of an enum may differ

    result = await _tidy(ai)

    assert result == TaskResult(done=2, changed=2)
    item = await _item(kaese)
    assert (item.name, item.category, _just_now(item.groomed_at)) == ("Gouda jung", "Käse", True)
    assert (await _item(chips)).category == "Süßes & Snacks"
    [categories] = [entry for entry in await _log() if entry.kind == "inventory_categories"]
    assert (categories.before, categories.after) == ({chips: "Snacks"}, {chips: "Süßes & Snacks"})
    assert categories.summary == "1 Artikel in eine Kategorie einsortiert"


class MeanwhileAI(FakeAI):
    """Runs `meanwhile(n)` (other requests, committed) while Claude is asked for the n-th time."""

    def __init__(self, answers: list[dict], meanwhile) -> None:
        super().__init__(answers)
        self.meanwhile = meanwhile

    async def _create(self, **kwargs):
        await self.meanwhile(len(self.requests))
        return await super()._create(**kwargs)


async def test_rows_changed_while_claude_is_asked():
    renamed, recategorised, gone, kept, spaghetti = (ean(n) for n in range(1, 6))
    await _seed(row(renamed, "JACOBS KRÖNUNG", "Kaffee"), row(recategorised, "tortilla wild paprika", "Snacks"),
                row(gone, "Milch", "Milch"), row(kept, "TYSKIE", "Bier"),
                row(spaghetti, "Barilla Spaghetti", "Nudeln, Reis & Getreide", quantity=0, groomed_at=EARLIER))

    async def meanwhile(n: int):
        # A scan each time: it only goes through if the run holds no write of its own.
        async with TestingSessionLocal() as other:
            (await _row(other, spaghetti)).quantity += 1
            if n == 0:
                (await _row(other, renamed)).name = "Kaffee"
                (await _row(other, recategorised)).category = "Chips"
            else:
                await other.delete(await _row(other, gone))
            await other.commit()

    ai = MeanwhileAI([answer(art(renamed, "Jacobs Krönung", "Getränke"),
                             art(recategorised, "Tortilla Chips Wild Paprika", "Süßes & Snacks")),
                      answer(art(gone, "Milch", "Milchprodukte & Eier"), art(kept, "Tyskie", "Alkohol"))],
                     meanwhile)

    result = await _tidy(ai, batch=2)

    assert result == TaskResult(done=2, changed=2)
    # A person's new name stands; the category is still sorted in, and the row counts as groomed.
    for barcode, (name, category) in {renamed: ("Kaffee", "Getränke"), kept: ("Tyskie", "Alkohol")}.items():
        item = await _item(barcode)
        assert (item.name, item.category, _just_now(item.groomed_at)) == (name, category, True)
    # A new category stands too, and the row is asked about again with it.
    item = await _item(recategorised)
    assert (item.name, item.category, item.groomed_at) == ("tortilla wild paprika", "Chips", None)
    assert await _item(gone) is None
    assert [entry.target for entry in await _names()] == [f"inventory:{kept}"]
    [categories] = [entry for entry in await _log() if entry.kind == "inventory_categories"]
    assert categories.after == {renamed: "Getränke", kept: "Alkohol"}
    assert (await _item(spaghetti)).quantity == 2
    assert await _pending() == 1


async def test_a_row_recategorised_while_claude_is_asked_is_asked_again():
    first, second = ean(1), ean(2)
    await _seed(row(first, "tortilla wild paprika", "Snacks"), row(second, "Milch", SOUP))

    async def relookup(n: int):
        await _edit(first, category="Snacks, Chips, en:crisps")

    ai = MeanwhileAI([answer(art(first, "Tortilla Chips Wild Paprika", "Süßes & Snacks"))], relookup)

    result = await _tidy(ai, limit=1)

    assert (result.done, result.more) == (0, False)              # it settled nothing: no follow-up
    item = await _item(first)
    assert (item.name, item.category, item.groomed_at) == ("tortilla wild paprika", "Snacks, Chips, en:crisps", None)
    assert (await _log(), await _pending()) == ([], 2)

    ai = FakeAI([answer(art(first, "Tortilla Chips Wild Paprika", "Süßes & Snacks"))])
    await _tidy(ai, limit=1)

    assert _sent(ai)[0]["kategorie"] == "Snacks, Chips, en:crisps"
    item = await _item(first)
    assert (item.name, item.category) == ("Tortilla Chips Wild Paprika", "Süßes & Snacks")


async def test_a_custom_products_name_is_kept():
    pesto, brot, milch = "EIGEN-0A1B2C3D4E5F", "EIGEN-1A1B2C3D4E5F", ean(1)
    await _seed(row(pesto, "PESTO ROSSO (OMA)", "Eigene Produkte"),
                row(brot, "brot vom bäcker", "Eigene Produkte"), row(milch, "MILCH", "Milch"))
    ai = FakeAI([answer(art(pesto, "Pesto Rosso (Oma)", "Saucen & Gewürze"),
                        art(brot, "Brot vom Bäcker", "Brot & Backwaren", sicher=False),
                        art(milch, "Milch", "Milchprodukte & Eier"))])

    result = await _tidy(ai)

    assert result == TaskResult(done=3, changed=3)
    expected = {pesto: ("PESTO ROSSO (OMA)", "Saucen & Gewürze"), brot: ("brot vom bäcker", "Brot & Backwaren"),
                milch: ("Milch", "Milchprodukte & Eier")}
    for barcode, (name, category) in expected.items():
        item = await _item(barcode)
        assert (item.name, item.category, _just_now(item.groomed_at)) == (name, category, True)
    # The household typed those names: neither a rename nor a suggestion, whatever Claude says.
    assert [entry.target for entry in await _names()] == [f"inventory:{milch}"]
    assert [(a["barcode"], a["eigen"]) for a in _sent(ai)] == [(pesto, True), (brot, True), (milch, False)]
    assert "„eigen“" in inventory.TIDY_PROMPT


@pytest.mark.parametrize("second", [None, {"artikel": [{"barcode": 3}]}], ids=["no answer", "unreadable"])
async def test_an_error_in_the_second_batch_keeps_the_first(second):
    codes = [ean(n) for n in range(1, 4)]
    await _seed(*[row(c, f"Artikel {c}", SOUP) for c in codes])
    ai = FakeAI([answer(*[art(c, f"Artikel {c}", "Sonstiges") for c in codes[:2]])] + ([second] if second else []))

    with pytest.raises(AIError):
        await _tidy(ai, batch=2)

    assert len(ai.requests) == 2
    assert [(await _item(c)).groomed_at is not None for c in codes] == [True, True, False]
    [entry] = await _log()
    assert entry.after == {codes[0]: "Sonstiges", codes[1]: "Sonstiges"}
    assert await _pending() == 1


async def test_a_rename_or_category_change_moves_updated_date(client: AsyncClient):
    old = datetime(2026, 1, 1)
    renamed, sorted_in = ean(1), ean(2)
    await _seed(row(renamed, "tortilla", "Süßes & Snacks", updated=old), row(sorted_in, "Milch", SOUP, updated=old))

    await _tidy(FakeAI([answer(art(renamed, "Tortilla Chips", "Süßes & Snacks"),
                               art(sorted_in, "Milch", "Milchprodukte & Eier"))]))

    assert [(await _item(b)).updated_date > old for b in (renamed, sorted_in)] == [True, True]
    # Undo writes the name and the category back: a change too.
    for barcode in (renamed, sorted_in):
        await _edit(barcode, updated_date=old)
    for entry in await _log():
        r = await client.post(f"/api/groomer/log/{entry.id}/undo")
        assert r.status_code == 200, r.text
    assert [((i := await _item(b)).name, i.category, i.updated_date > old) for b in (renamed, sorted_in)] == [
        ("tortilla", "Süßes & Snacks", True), ("Milch", SOUP, True)]


async def test_pending_and_unknown_counts():
    now = _now()
    await _seed(row(ean(1), "Milch"), row(ean(2), "Butter", groomed_at=now), row(ean(3), "Quark", quantity=0),
                row(ean(4), UNKNOWN), row(ean(5), UNKNOWN, groomed_at=now - timedelta(days=8)),
                row(ean(6), UNKNOWN, groomed_at=now - timedelta(days=1)))

    assert (await _pending(), await _unknown()) == (2, 2)
    assert base.UNKNOWN_NAME == inventory.UNKNOWN_NAME == equivalents.UNKNOWN_NAME == UNKNOWN
    assert inventory.UNKNOWN_RETRY == timedelta(days=7)


async def test_unknown_gets_the_picnic_name_then_a_category(lookups: Lookups):
    code = ean(1)
    await _seed(row(code, UNKNOWN), PicnicEanLink(ean=code, picnic_id="s-chips"),
                PicnicProduct(picnic_id="s-chips", name="Tortilla Chips Wild Paprika", image_id="img-chips"))
    assert (await _unknown(), await _pending()) == (1, 0)

    result = await _name_unknown()

    assert result == TaskResult(done=1, changed=1)
    assert lookups.calls == []                      # the catalog knew it: no barcode database asked
    item = await _item(code)
    assert (item.name, item.category, item.image_url, item.groomed_at) == (
        "Tortilla Chips Wild Paprika", "Unbekannt", picnic_image_url("img-chips"), None)
    [entry] = await _log()
    assert (entry.kind, entry.target, entry.status, entry.unsure, entry.run_id) == (
        "inventory_name", f"inventory:{code}", "applied", False, "r1")
    assert (entry.before, entry.after) == ({"name": UNKNOWN}, {"name": "Tortilla Chips Wild Paprika"})
    assert entry.summary == f"Unbekannter Artikel {code} heißt jetzt „Tortilla Chips Wild Paprika“"
    assert entry.reason == "Name aus dem Picnic-Katalog."
    [line] = await _history()
    assert (line.action, line.details, line.name) == (
        "update", f"Pflege: {UNKNOWN} → Tortilla Chips Wild Paprika", "Tortilla Chips Wild Paprika")
    assert (await _unknown(), await _pending()) == (0, 1)

    ai = FakeAI([answer(art(code, "Tortilla Chips Wild Paprika", "Süßes & Snacks"))])
    await _tidy(ai)

    assert _sent(ai) == [{"barcode": code, "name": "Tortilla Chips Wild Paprika", "eigen": False,
                          "kategorie": "Unbekannt", "picnic_name": "Tortilla Chips Wild Paprika"}]
    item = await _item(code)
    assert (item.category, _just_now(item.groomed_at)) == ("Süßes & Snacks", True)


async def test_unknown_falls_back_to_the_barcode_lookup_and_retries_weekly(lookups: Lookups):
    chips, chosen, eigen = ean(1), ean(2), "EIGEN-0A1B2C3D4E5F"
    await _seed(row(chips, UNKNOWN), row(chosen, UNKNOWN, "Getränke", image_url="https://bild/eigenes.jpg"),
                row(eigen, UNKNOWN))

    result = await _name_unknown()                  # nobody knows them yet

    assert result == TaskResult(done=3)
    assert lookups.calls == [chips, chosen]         # no database knows the household's own products
    for barcode in (chips, chosen, eigen):
        item = await _item(barcode)
        assert (item.name, _just_now(item.groomed_at)) == (UNKNOWN, True)
    assert (await _log(), await _history(), await _unknown()) == ([], [], 0)
    assert await _name_unknown() == TaskResult() and len(lookups.calls) == 2   # not again this week

    lookups.results = {chips: found("Tortilla Chips", "Snacks, Chips", "https://bild/chips.jpg"),
                       chosen: found("Spezi", "Getränke, Limonaden", "https://bild/spezi.jpg")}
    for barcode in (chips, chosen, eigen):
        await _edit(barcode, groomed_at=_now() - timedelta(days=8))
    assert await _unknown() == 3

    result = await _name_unknown()

    assert result == TaskResult(done=3, changed=2)
    item = await _item(chips)
    assert (item.name, item.category, item.image_url, item.groomed_at) == (
        "Tortilla Chips", "Snacks, Chips", "https://bild/chips.jpg", None)   # tidy sorts it in next
    item = await _item(chosen)                      # a person's category and picture stay
    assert (item.name, item.category, item.image_url, item.groomed_at) == (
        "Spezi", "Getränke", "https://bild/eigenes.jpg", None)
    assert [(e.target, e.reason) for e in await _log()] == [
        (f"inventory:{chips}", "Name aus einer Barcode-Datenbank."),
        (f"inventory:{chosen}", "Name aus einer Barcode-Datenbank.")]
    assert [line.details for line in await _history()] == [
        f"Pflege: {UNKNOWN} → Tortilla Chips", f"Pflege: {UNKNOWN} → Spezi"]
    assert await _pending() == 2


async def test_a_lookup_that_could_not_be_made_marks_nothing(lookups: Lookups):
    broken, known, later = ean(1), ean(2), ean(3)
    lookups.errors = {broken: ValueError("Expecting value")}   # an error page instead of JSON
    lookups.results = {known: found("Spezi")}
    await _seed(row(broken, UNKNOWN), row(known, UNKNOWN), row(later, UNKNOWN))

    assert await _name_unknown(limit=1) == TaskResult()         # no progress: no follow-up
    result = await _name_unknown(limit=2)

    assert (result.done, result.changed, result.more) == (1, 1, True)
    item = await _item(broken)
    assert (item.name, item.groomed_at) == (UNKNOWN, None)
    assert (await _item(known)).name == "Spezi"
    assert await _unknown() == 2


async def test_unknown_rows_changed_during_the_lookup_are_left_alone(lookups: Lookups):
    named, renamed, gone, spaghetti = ean(1), ean(2), ean(3), ean(4)   # named first: its write comes first
    await _seed(row(named, UNKNOWN), row(renamed, UNKNOWN), row(gone, UNKNOWN),
                row(spaghetti, "Barilla Spaghetti", "Nudeln, Reis & Getreide", quantity=0, groomed_at=EARLIER))

    async def meanwhile(barcode: str):
        # A scan each time: it only goes through if the run holds no write of its own.
        async with TestingSessionLocal() as other:
            (await _row(other, spaghetti)).quantity += 1
            if barcode == renamed:
                (await _row(other, renamed)).name = "Paulaner Spezi"
            if barcode == gone:
                await other.delete(await _row(other, gone))
            await other.commit()

    lookups.meanwhile = meanwhile
    lookups.results = {barcode: found("Spezi") for barcode in (renamed, gone, named)}

    result = await _name_unknown()

    assert result == TaskResult(done=1, changed=1)
    item = await _item(renamed)
    assert (item.name, item.groomed_at) == ("Paulaner Spezi", None)
    assert await _item(gone) is None
    assert [entry.target for entry in await _log()] == [f"inventory:{named}"]
    assert (await _item(spaghetti)).quantity == 3


async def test_undo_rename_and_undo_categories_skip_what_changed_since(client: AsyncClient):
    chips, kaffee, milch, tofu = (ean(n) for n in range(1, 5))
    await _seed(row(chips, "tortilla wild paprika", "Snacks"), row(kaffee, "JACOBS KRÖNUNG", "Kaffee, Getränke"),
                row(milch, "Milch", "Milch, Milchprodukte"), row(tofu, "TOFU NATUR", "Tofu"))
    await _tidy(FakeAI([answer(art(chips, "Tortilla Chips Wild Paprika", "Süßes & Snacks"),
                               art(kaffee, "Jacobs Krönung", "Getränke"),
                               art(milch, "Milch", "Milchprodukte & Eier"),
                               art(tofu, "Tofu Natur", "Fleischersatz"))]))
    entries = {entry.target: entry for entry in await _log()}

    r = await client.post(f"/api/groomer/log/{entries[f'inventory:{chips}'].id}/undo")
    assert r.status_code == 200, r.text
    assert (await _item(chips)).name == "tortilla wild paprika"
    assert (await _history())[-1].details == "Pflege rückgängig: Tortilla Chips Wild Paprika → tortilla wild paprika"

    await _edit(kaffee, name="Kaffee")
    r = await client.post(f"/api/groomer/log/{entries[f'inventory:{kaffee}'].id}/undo")
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "Der Artikel wurde inzwischen umbenannt."
    assert (await _item(kaffee)).name == "Kaffee"

    await _delete(tofu)
    r = await client.post(f"/api/groomer/log/{entries[f'inventory:{tofu}'].id}/undo")
    assert r.status_code == 200, r.text            # nothing left to put back

    await _edit(milch, category="Käse")             # a person's choice since
    r = await client.post(f"/api/groomer/log/{entries['run:r1'].id}/undo")
    assert r.status_code == 200, r.text
    assert [(await _item(b)).category for b in (chips, kaffee, milch)] == ["Snacks", "Kaffee, Getränke", "Käse"]
    assert await _pending() == 0                    # the groomer does not sort them in again


async def test_an_undone_name_for_an_unknown_item_is_not_looked_up_again(client: AsyncClient, lookups: Lookups):
    code = ean(1)
    lookups.results = {code: found("Spezi", "Getränke")}
    await _seed(row(code, UNKNOWN))
    await _name_unknown()
    [entry] = await _log()

    r = await client.post(f"/api/groomer/log/{entry.id}/undo")

    assert r.status_code == 200, r.text
    assert (await _item(code)).name == UNKNOWN
    assert (await _unknown(), await _pending()) == (0, 0)
    assert await _name_unknown() == TaskResult() and lookups.calls == [code]
