"""Everybody who asks Picnic goes through the one pacer, also with the shared client."""

import asyncio
import inspect
import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import app as app_package
from app.config import Settings, get_settings
from app.main import app
from app.services import restock_queue, restock_schedule
from app.services.ass3_link import Ass3Link
from app.services.picnic import client as client_module
from app.services.picnic import login, pacing
from app.services.picnic.client import get_picnic_client
from app.services.picnic.pacing import GAP_S, NoSlot, PacedPicnic, PicnicPacer, SlotWait, picnic_for
from tests.conftest import TestingSessionLocal
from tests.fixtures.picnic.fake_client import FakePicnicClient

# The library warns on every read of the deliveries.
pytestmark = pytest.mark.filterwarnings("ignore:The option to show unsummarized deliveries")


class Recorded(PicnicPacer):
    """The pacer on a clock moved by hand; each request takes a second."""

    def __init__(self) -> None:
        self.now, self.sleeps = 100.0, []
        self.requests: list[tuple[str, float, float]] = []      # caller, start, end
        super().__init__(clock=lambda: self.now, sleep=self._sleep_on)

    async def _sleep_on(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)

    def slot(self, caller, **kwargs):
        slot = super().slot(caller, **kwargs)
        recorded = self

        class Slot:
            async def __aenter__(self):
                await slot.__aenter__()
                self.start = recorded.now
                recorded.now += 1

            async def __aexit__(self, *exc):
                recorded.requests.append((caller, self.start, recorded.now))
                return await slot.__aexit__(*exc)

        return Slot()

    @property
    def callers(self) -> list[str]:
        return [caller for caller, _, _ in self.requests]


@pytest.fixture
def pacer(monkeypatch) -> Recorded:
    recorded = Recorded()
    monkeypatch.setattr(pacing, "pacer", recorded)
    monkeypatch.setattr(login, "pacer", recorded)
    return recorded


async def test_two_users_of_the_client_keep_the_gap(pacer, picnic_wire):
    """The page, the apps' link and the page's restock queue, all with the real client."""
    page, link = pacing.page_picnic(get_picnic_client()), picnic_for("link")
    queue = restock_queue.configured_picnic()
    await page.get_cart()
    await link.add_product("s1", count=1)
    await queue.get_deliveries()
    await page.get_cart()

    assert picnic_wire.paths == ["/cart", "/cart/add_product", "/deliveries/summary", "/cart"]
    assert pacer.callers == ["page.get_cart", "link.add_product", "restock.get_deliveries", "page.get_cart"]
    assert pacer.sleeps == [GAP_S] * 3
    ends, starts = [end for _, _, end in pacer.requests], [start for _, start, _ in pacer.requests]
    assert all(start - end >= GAP_S for end, start in zip(ends, starts[1:]))


async def test_users_at_the_same_time_never_overlap(pacer):
    shop, going = FakePicnicClient(), []

    async def get_cart():
        going.append("in")
        assert going.count("in") - going.count("out") == 1
        await asyncio.sleep(0)
        going.append("out")

    shop.get_cart = get_cart
    await asyncio.gather(*(PacedPicnic(shop, caller).get_cart() for caller in ("page", "link", "restock")))

    requests = sorted(pacer.requests, key=lambda request: request[1])
    assert all(later[1] - earlier[2] >= GAP_S for earlier, later in zip(requests, requests[1:]))


class Till(FakePicnicClient):
    """Writes down every request, and lets the others run during each."""

    def __init__(self) -> None:
        super().__init__()
        self.asked: list[str] = []

    def __getattribute__(self, name):
        found = super().__getattribute__(name)
        if name.startswith("_") or not inspect.iscoroutinefunction(found):
            return found

        async def noted(*args, **kwargs):
            self.asked.append(name)
            await asyncio.sleep(0)
            return await found(*args, **kwargs)

        return noted


async def test_nothing_gets_between_the_steps_of_a_checkout(pacer, client, monkeypatch):
    monkeypatch.setenv("PICNIC_MAIL", "test@example.com")
    monkeypatch.setenv("PICNIC_PASSWORD", "x")
    get_settings.cache_clear()
    till = Till()
    till.checkout_start_results = [{"order_id": "o1", "total_price": 500}]
    till.status_sequence = ["FINISHED"]
    monkeypatch.setitem(app.dependency_overrides, get_picnic_client, lambda: till)
    waiting = []

    async def others_ask_meanwhile(*args, **kwargs):
        for caller in ("link", "restock", "groomer"):
            waiting.append(asyncio.create_task(PacedPicnic(till, caller).get_deliveries()))
        await asyncio.sleep(0)
        return await FakePicnicClient.checkout_start(till, *args, **kwargs)

    till.checkout_start = others_ask_meanwhile
    ordered = await client.post("/api/picnic/cart/checkout")
    await asyncio.gather(*waiting)

    assert ordered.json()["status"] == "FINISHED"
    assert till.asked == ["get_cart", "checkout_start", "initiate_payment", "get_checkout_status",
                          *["get_deliveries"] * 3]
    assert pacer.callers == [
        "page.checkout", "link.get_deliveries", "restock.get_deliveries", "groomer.get_deliveries",
    ]
    assert pacer.sleeps == [GAP_S] * 3


async def test_a_search_is_noted_when_it_goes_out(pacer):
    """Not when it only waits: it may give up."""
    async with pacer.slot("groomer.search"):
        waiting = asyncio.create_task(PacedPicnic(FakePicnicClient(), "page").search("milch"))
        await asyncio.sleep(0)
        assert not pacer.searches
    await waiting
    assert [note.caller for note in pacer.searches] == ["page.search"]


# --- Who does not wait for long ---


async def test_a_limited_wait_ends_without_a_request(pacer):
    shop = Till()
    wait = SlotWait(0.02)
    async with pacer.slot("groomer.search"):
        with pytest.raises(NoSlot):
            await PacedPicnic(shop, "link").within(wait).get_cart()
    assert shop.asked == []
    await PacedPicnic(shop, "link").get_cart()  # nobody kept the slot


async def test_the_waits_of_one_errand_count_together(pacer):
    shop, wait = Till(), SlotWait(0.8)
    picnic = PacedPicnic(shop, "link").within(wait)

    async def hold(seconds: float) -> None:
        async with pacer.slot("groomer.search"):
            await asyncio.sleep(seconds)

    for ends in (0.5, 5):
        holding = asyncio.create_task(hold(ends))
        await asyncio.sleep(0)
        if ends < 1:
            await picnic.get_cart()
        else:
            asked = asyncio.get_running_loop().time()
            with pytest.raises(NoSlot):
                await picnic.get_deliveries()
            assert asyncio.get_running_loop().time() - asked < 0.6      # what was left, not 0.8
        holding.cancel()
    assert shop.asked == ["get_cart"]


async def test_what_is_wanted_no_more_is_not_sent(pacer):
    shop = Till()
    wait = SlotWait(1, still_wanted=lambda: False)
    with pytest.raises(NoSlot):
        await PacedPicnic(shop, "link").within(wait).add_product("s1", count=1)
    assert shop.asked == []


async def test_a_free_slot_needs_no_wait(pacer):
    """Also when an earlier command has used up the time."""
    shop = Till()
    await PacedPicnic(shop, "link").within(SlotWait(0)).get_cart()
    assert shop.asked == ["get_cart"]


async def test_the_page_goes_through_the_pacer(pacer, client, monkeypatch):
    monkeypatch.setenv("PICNIC_MAIL", "test@example.com")
    monkeypatch.setenv("PICNIC_PASSWORD", "x")
    get_settings.cache_clear()
    monkeypatch.setitem(app.dependency_overrides, get_picnic_client, FakePicnicClient)
    line = {"picnic_id": "s1", "count": 1}
    assert (await client.post("/api/picnic/cart/add", json=line)).status_code == 200
    today = datetime.now().date()
    needs = {"start": today.isoformat(), "end": (today + timedelta(days=1)).isoformat()}
    assert (await client.get("/api/planner/needs", params=needs)).status_code == 200
    assert (await client.get("/api/picnic/search", params={"q": "milch"})).status_code == 200

    assert pacer.callers == [
        "page.add_product", "page.get_cart", "page.get_cart", "page.get_deliveries", "page.search",
    ]
    assert pacer.sleeps == []                   # a person is waiting
    assert [note.caller for note in pacer.searches] == ["page.search"]


async def test_whoever_works_by_themselves_has_the_paced_client(monkeypatch, picnic_wire):
    settings = Settings(database_url="sqlite+aiosqlite://", ass3_url="https://ass3.invalid", ass3_token="x",
                        picnic_email="test@example.com", picnic_password="x")
    link = Ass3Link(settings)
    clients = []

    async def reconcile(db, client, **kwargs):
        clients.append(client)

    monkeypatch.setattr(restock_schedule, "reconcile_all", reconcile)
    monkeypatch.setattr(restock_schedule.runner, "request_run", lambda reason: None)
    await restock_schedule.run_reconcile_once(TestingSessionLocal)
    clients += [link._picnic_factory(), link._restock._picnic_factory(), restock_queue.configured_picnic()]
    await link.aclose()

    assert [(type(c), c._caller) for c in clients] == [
        (PacedPicnic, "restock"), (PacedPicnic, "link"), (PacedPicnic, "link"), (PacedPicnic, "restock"),
    ]
    assert {c._client for c in clients} == {get_picnic_client()}


def test_nobody_takes_the_client_past_the_pacer():
    """Who names get_picnic_client makes slots of their own, or hands it on paced."""
    root = Path(app_package.__file__).parent
    users = {
        str(path.relative_to(root)) for path in root.rglob("*.py")
        if re.search(r"get_picnic_client\(\)|(\(|= )get_picnic_client\b", path.read_text(encoding="utf-8"))
    }
    assert users == {
        "services/picnic/client.py", "services/picnic/pacing.py", "services/groomer/runner.py",
        "routers/inventory.py",
    }


async def test_the_sign_in_has_slots_too(pacer, picnic_wire):
    client_module.reset_picnic_client()
    assert await login.PicnicLoginSession().start() == "ok"
    assert picnic_wire.paths == ["/user/login"]
    assert pacer.callers == ["page.login"]
