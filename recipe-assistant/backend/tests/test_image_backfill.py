"""„Bilder nachschlagen": a series of Picnic requests, so with a brake, and in the background."""

import asyncio
import inspect

import pytest
import requests
from sqlalchemy import select

from app import main
from app.main import app
from app.models.inventory import InventoryItem
from app.models.picnic import PicnicProduct
from app.routers.inventory import _opt_picnic_client
from app.services import image_backfill
from app.services.picnic.client import PicnicAPIError, PicnicReauthRequired
from tests.conftest import TestingSessionLocal
from tests.fixtures.picnic.fake_client import FakePicnicClient

#: PAUSE_S and ANSWER_WITHIN_S; the `images` fixture has others.
IN_REAL_LIFE = image_backfill.PAUSE_S, image_backfill.ANSWER_WITHIN_S
BLOCK = PicnicAPIError("HTTP_429", "Too many requests", status_code=429)


class Shop(FakePicnicClient):
    """Knows every barcode as a product of its own; `failures`: what a request raises, by
    "gtin b1" or "search Ware 1"."""

    def __init__(self) -> None:
        super().__init__()
        self.asked: list[str] = []
        self.failures: dict[str, Exception] = {}

    async def _ask(self, what: str) -> None:
        self.asked.append(what)
        await asyncio.sleep(0)
        if what in self.failures:
            raise self.failures[what]

    async def gtin_picnic_id(self, ean):
        await self._ask(f"gtin {ean}")
        return ean.replace("b", "s")

    async def get_article_by_gtin(self, ean):  # hides a block at the first step, so not to be used
        await self._ask(f"gtin {ean}")
        return {"id": ean.replace("b", "s"), "name": ean.replace("b", "Ware ")}

    async def get_article(self, article_id):
        await self._ask(f"article {article_id}")
        return {"id": article_id, "name": article_id.replace("s", "Ware ")}

    async def search(self, query):
        await self._ask(f"search {query}")
        picnic_id = query.replace("Ware ", "s")
        return [{"items": [{"id": picnic_id, "image_id": f"img-{picnic_id}"}]}]

    @property
    def looked_up(self) -> list[str]:
        return [what.removeprefix("gtin ") for what in self.asked if what.startswith("gtin")]


@pytest.fixture
def shop(monkeypatch) -> Shop:
    shop = Shop()
    monkeypatch.setitem(app.dependency_overrides, _opt_picnic_client, lambda: shop)
    return shop


@pytest.fixture
async def press(client):
    async def press() -> dict:
        response = await client.post("/api/inventory/backfill-images")
        assert response.status_code == 200
        return response.json()

    return press


async def _stock(count: int) -> None:
    """b1, b2 ... in stock, the products known."""
    async with TestingSessionLocal() as db:
        for n in range(1, count + 1):
            db.add_all([InventoryItem(barcode=f"b{n}", name=f"Artikel {n}", quantity=1),
                        PicnicProduct(picnic_id=f"s{n}", name=f"Ware {n}", image_id="old")])
        await db.commit()


async def _with_image() -> list[str]:
    async with TestingSessionLocal() as db:
        return list(await db.scalars(select(InventoryItem.barcode).where(
            InventoryItem.image_url.is_not(None)).order_by(InventoryItem.id)))


@pytest.mark.parametrize("failure, reason", [
    (BLOCK, image_backfill.BLOCKED),
    (PicnicAPIError("NO_SEARCH_PAGE", "slow down"), image_backfill.BLOCKED),
    (PicnicReauthRequired("2FA"), image_backfill.NO_LOGIN),
    (requests.ReadTimeout("Read timed out."), image_backfill.UNREACHABLE),
], ids=["block", "no search page", "no login", "no answer"])
@pytest.mark.parametrize("request_", ["gtin b3", "search Ware 3"])
async def test_a_block_ends_the_run_and_the_next_press_goes_on(shop, press, request_, failure, reason):
    """A series that went on after a block has cost the household the account once."""
    await _stock(5)
    shop.failures = {request_: failure}

    stopped = await press()

    assert (shop.asked[-1], shop.looked_up) == (request_, ["b1", "b2", "b3"])
    assert stopped["message"].startswith(reason)
    assert "2 von 5 Produkten nachgeschlagen, 3 übrig" in stopped["message"]
    assert stopped["updated"] == 2
    assert await _with_image() == ["b1", "b2"]

    shop.failures, shop.asked = {}, []
    finished = await press()

    assert shop.looked_up == ["b4", "b5", "b3"]
    assert "5 Produkte nachgeschlagen" in finished["message"]
    assert (finished["updated"], finished["diagnostics"]["gtin_hit"]) == (5, 5)
    assert await _with_image() == ["b1", "b2", "b3", "b4", "b5"]


async def test_a_barcode_lookup_that_is_blocked_is_no_miss(press, picnic_wire):
    """With the real client: the library says None for a 429 there."""
    await _stock(3)
    for n in (1, 2, 3):
        picnic_wire.pages[f"/de/qr/gtin/b{n}"] = (429, "slow down")
    stopped = await press()
    assert picnic_wire.paths == ["/de/qr/gtin/b1"]
    assert "0 von 3 Produkten nachgeschlagen, 3 übrig" in stopped["message"]


async def test_a_press_is_answered_at_once_and_the_work_goes_on(shop, press, images, monkeypatch):
    """A few hundred products take most of an hour. A press meanwhile only says how far it is,
    and so does one after the end: looking must not start everything again."""
    monkeypatch.setattr(image_backfill, "ANSWER_WITHIN_S", 0.05)
    await _stock(4)
    arrived, gate, search = asyncio.Event(), asyncio.Event(), shop.search

    async def slow(query):
        if query == "Ware 3":
            arrived.set()
            await gate.wait()
        return await search(query)

    shop.search = slow
    async with asyncio.timeout(5):
        assert (await press())["message"].startswith("Läuft im Hintergrund: ")
    await arrived.wait()
    async with asyncio.timeout(5):
        running = await press()
    assert running["message"].startswith("Läuft im Hintergrund: 2 von 4 Produkten nachgeschlagen, 2 übrig.")
    assert running["updated"] == 2  # the page fetches the list again

    gate.set()
    await images._task
    ended = await press()
    assert ended["message"] == "4 Produkte nachgeschlagen: 4 Bilder aktualisiert (Inventar: 4, Picnic-Produkte: 0)."
    assert shop.looked_up == ["b1", "b2", "b3", "b4"]

    gate.clear()                            # or it may be over within the first answer
    await press()
    gate.set()
    await images._task
    assert (await press())["updated"] == 0  # the same pictures
    assert shop.looked_up == ["b1", "b2", "b3", "b4"] * 2


async def test_two_presses_at_once_are_one_run(shop, press):
    await _stock(3)
    assert (await asyncio.gather(press(), press()))[1]["updated"] == 3
    assert shop.looked_up == ["b1", "b2", "b3"]


def test_the_usual_gap_and_a_quick_answer():
    assert IN_REAL_LIFE == (2.5, 3.0)


async def test_there_is_a_pause_between_two_products(shop, press, monkeypatch):
    """Also between the last one before a block and the first one after it. None before
    what is not looked up."""
    monkeypatch.setattr(image_backfill, "PAUSE_S", 0.2)
    await _stock(3)
    async with TestingSessionLocal() as db:
        db.add_all([InventoryItem(barcode=code, name="Apfel", quantity=1) for code in ("EIGEN-1", "picnic:s1")])
        await db.commit()
    times, ask = [], shop._ask

    async def timed(what):
        times.append((what, asyncio.get_running_loop().time()))
        await ask(what)

    shop._ask = timed
    shop.failures = {"gtin b2": BLOCK}
    await press()
    await press()
    assert [what for what, _ in times] == [
        "gtin b1", "search Ware 1", "gtin b2", "gtin b3", "search Ware 3", "gtin b2",
    ]
    between = [after - before for (_, before), (_, after) in zip(times, times[1:])]
    assert min(between[1], between[2], between[4]) >= 0.2  # the others are inside one product


async def test_what_can_never_be_looked_up_does_not_stop_the_rest(shop, press):
    """Nor keep the run from ending, so that nobody could start a new one."""
    await _stock(3)
    shop.failures = {"search Ware 2": PicnicAPIError("HTTP_500", "", status_code=500)}
    assert "1 von 3 Produkten nachgeschlagen, 2 übrig" in (await press())["message"]
    assert "2 von 3 Produkten nachgeschlagen, 1 übrig" not in (await press())["message"]
    assert shop.looked_up == ["b1", "b2", "b3", "b2"]
    shop.failures = {}
    assert (await press())["updated"] == 1
    assert await _with_image() == ["b1", "b2", "b3"]


async def test_a_run_that_stops_at_its_last_product_again_says_so(shop, press):
    """Nothing is left, but it did not get through, and nobody would know."""
    await _stock(2)
    shop.failures = {"search Ware 2": BLOCK}
    assert "1 von 2 Produkten nachgeschlagen, 1 übrig." in (await press())["message"]

    ended = (await press())["message"]
    assert ended.startswith(f"{image_backfill.BLOCKED} 1 von 2 Produkten nachgeschlagen, 0 übrig, 1 aufgegeben.")
    assert ended.endswith("Noch einmal drücken fängt von vorn an.")

    shop.failures, shop.asked = {}, []
    assert (await press())["message"].startswith("2 Produkte nachgeschlagen: ")
    assert shop.looked_up == ["b1", "b2"]


async def test_what_was_given_up_on_the_way_is_no_success(shop, press):
    await _stock(3)
    shop.failures = {"gtin b1": BLOCK, "gtin b3": BLOCK}
    said = [(await press())["message"] for _ in range(3)]
    assert shop.looked_up == ["b1", "b2", "b3", "b1"]
    assert "1 von 3 Produkten nachgeschlagen, 1 übrig, 1 aufgegeben." in said[-1]
    shop.failures = {}
    assert (await press())["message"].startswith("2 von 3 Produkten nachgeschlagen, 1 aufgegeben: 2 Bilder")


async def test_a_stop_in_the_background_is_told_with_the_next_press(shop, press, images, monkeypatch):
    """That press goes on, so it is the only one that can say it."""
    monkeypatch.setattr(image_backfill, "ANSWER_WITHIN_S", 0.05)
    await _stock(4)
    gate, search = asyncio.Event(), shop.search

    async def slow(query):
        if query in ("Ware 2", "Ware 4"):
            await gate.wait()
        return await search(query)

    shop.search = slow
    shop.failures = {"search Ware 2": BLOCK}
    assert (await press())["message"].startswith("Läuft im Hintergrund: 1 von 4")
    gate.set()
    await images._task
    gate.clear()

    shop.failures = {}
    goes_on = (await press())["message"]
    assert goes_on.startswith(f"Hatte angehalten: {image_backfill.BLOCKED} Dieser Druck macht weiter. "
                              "Läuft im Hintergrund: 2 von 4")
    assert shop.looked_up == ["b1", "b2", "b3", "b4"]
    assert "Hatte angehalten" not in (await press())["message"]         # told once
    gate.set()
    await images._task
    assert (await press())["message"].startswith("4 Produkte nachgeschlagen: ")


async def test_a_product_picnic_refuses_is_skipped(shop, press, monkeypatch):
    """The next may be asked about. What the open databases know, fills the gap."""

    async def lookup(barcode):
        return {"image_url": f"https://off.test/{barcode}.jpg"}

    monkeypatch.setattr(image_backfill, "lookup_barcode", lookup)
    await _stock(3)
    shop.failures = {
        "gtin b1": PicnicAPIError("HTTP_404", "", status_code=404),
        "search Ware 2": PicnicAPIError("ODD", "no such term"),
    }
    answer = await press()
    assert (answer["updated"], shop.looked_up) == (3, ["b1", "b2", "b3"])
    counts = answer["diagnostics"]
    assert (counts["gtin_err"], counts["search_err"], counts["off_hit"], counts["gtin_hit"]) == (1, 1, 2, 2)


async def test_without_picnic_the_open_databases_are_asked(press, monkeypatch):
    """The real client has no account here. Only for what has no picture yet."""
    asked = []

    async def lookup(barcode):
        asked.append(barcode)
        return {"image_url": f"https://off.test/{barcode}.jpg"}

    monkeypatch.setattr(image_backfill, "lookup_barcode", lookup)
    await _stock(2)
    async with TestingSessionLocal() as db:
        db.add_all([InventoryItem(barcode="b3", name="Senf", quantity=1, image_url="https://off.test/old.jpg"),
                    PicnicProduct(picnic_id="s9", name="Quark")])
        await db.commit()
    answer = await press()
    assert (asked, answer["updated"]) == (["b1", "b2"], 2)
    assert "4 Produkte nachgeschlagen" in answer["message"]


async def test_the_end_of_the_add_on_ends_the_run(shop, press, images, monkeypatch):
    monkeypatch.setattr(image_backfill, "ANSWER_WITHIN_S", 0.05)
    await _stock(1)
    shop.search = lambda query: asyncio.sleep(60)
    await press()
    async with asyncio.timeout(5):
        await images.aclose()
    assert images._task.cancelled()


def test_the_add_on_ends_it_at_its_shutdown():
    assert "get_image_backfill().aclose()" in inspect.getsource(main.lifespan)
