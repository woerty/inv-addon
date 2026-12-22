"""The add-on is stopped while all of its parts are at work, and Picnic does not answer."""

import asyncio

import httpx
from sqlalchemy import select

from app import main
from app.config import Settings
from app.main import app
from app.models.assistant import AssistantProposal, AssistantThread, AssistantTurn
from app.models.inventory import InventoryItem
from app.models.tracked_product import TrackedProduct
from app.routers.inventory import _opt_picnic_client
from app.services import image_backfill, restock_queue
from app.services.ass3_link import Ass3Link
from app.services.assistant.cart_fill import INTERRUPTED, start_fill
from app.services.assistant.loop import RESTARTED
from app.services.assistant.picnic_reads import AssistantPicnic
from app.services.groomer import runner
from app.services.picnic.pacing import PacedPicnic, pacer
from app.services.restock_schedule import run_reconcile_once
from tests.assistant_fakes import NOW, FakeResponse, FakeStreamingAI, assistant_env, tool_use  # noqa: F401
from tests.conftest import TestingSessionLocal
from tests.fixtures.picnic.fake_client import FakePicnicClient
from tests.test_ass3_link import Ass3Stub, _settings

#: supervisord kills the add-on 10 s after it has asked it to stop, and uvicorn may take
#: 3 of them for open connections before the lifespan gets to its end.
IN_TIME_S = 3


class Silent(FakePicnicClient):
    """Takes an addition and says nothing any more."""

    def __init__(self) -> None:
        super().__init__()
        self.deliveries_summary = []
        self.asked = asyncio.Event()

    async def add_product(self, picnic_id, count=1):
        self.asked.set()
        await asyncio.Event().wait()


async def _until(true) -> None:
    async with asyncio.timeout(5):
        while not true():
            await asyncio.sleep(0.005)


async def test_whatever_is_under_way_ends_with_the_add_on(
    client, assistant_env, page_queue, images, monkeypatch  # noqa: F811
):
    env, shop = assistant_env, Silent()
    env.picnic = AssistantPicnic(shop, pacer=pacer)
    seen = []                                       # what the database says when the rest is stopped

    async def forever(**_) -> None:
        await asyncio.Event().wait()

    def start_link(_) -> asyncio.Task:
        link = Ass3Link(_settings(), session_factory=TestingSessionLocal,
                        transport=httpx.MockTransport(Ass3Stub().handler),
                        picnic_factory=lambda: PacedPicnic(shop, "link"))
        return asyncio.create_task(link.run(), name="ass3_link")

    async def reconcile() -> None:
        await shop.asked.wait()
        await run_reconcile_once(TestingSessionLocal, lambda: PacedPicnic(shop, "restock"))

    async def statuses() -> list[str]:
        async with TestingSessionLocal() as db:
            return [*await db.scalars(select(AssistantTurn.status).order_by(AssistantTurn.id)),
                    *await db.scalars(select(AssistantProposal.status))]

    async def close_queue(close=page_queue.aclose) -> None:
        seen.extend(await statuses())
        await close()

    settings = Settings(database_url="postgresql+asyncpg://unused/unused", groomer_enabled=True,
                        picnic_email="me@example.com", picnic_password="pw")
    for where, name, value in [
        (main, "get_settings", lambda: settings), (main, "start_ass3_link", start_link),
        (main, "reconcile_forever", reconcile), (main, "groom_forever", forever), (runner, "run_once", forever),
        (pacer, "gap_s", 0), (restock_queue, "RESTOCK_SETTLE_S", 0), (page_queue, "aclose", close_queue),
        (image_backfill, "_backfill", images), (image_backfill, "ANSWER_WITHIN_S", 0.01),
    ]:
        monkeypatch.setattr(where, name, value)
    monkeypatch.setitem(app.dependency_overrides, _opt_picnic_client, lambda: PacedPicnic(shop, "page"))
    async with TestingSessionLocal() as db:
        db.add_all([
            InventoryItem(barcode="4014400900057", name="Milch", quantity=1),
            TrackedProduct(barcode="4014400900057", picnic_id="s1", name="Milch",
                           min_quantity=2, target_quantity=4),
            AssistantThread(id=1), AssistantTurn(id=1, thread_id=1, question="?", status="done"),
        ])
        await db.flush()
        db.add(AssistantProposal(
            id=1, thread_id=1, turn_id=1, tool_use_id="t", kind="cart", status="running",
            decided_at=NOW, expires_at=NOW,
            payload={"title": "Bestellung", "lines": [{"picnic_id": "s1", "count": 1, "in_cart_before": 0}]}))
        await db.commit()
    before = asyncio.all_tasks()

    async with main.lifespan(app):
        filling = start_fill(1, session_factory=TestingSessionLocal, picnic=env.picnic)
        await asyncio.wait_for(shop.asked.wait(), 5)        # it has the slot, all others wait for theirs
        writing = await env.start(FakeStreamingAI([FakeResponse([], hold=asyncio.Event())]), await env.thread())
        looking = await env.start(
            FakeStreamingAI([FakeResponse([tool_use("a", "search_picnic", {"query": "milch"})], "tool_use")]),
            await env.thread())
        page_queue.note("4014400900057")
        assert runner.start_run()
        assert (await client.post("/api/inventory/backfill-images")).status_code == 200
        # The snapshot of the link, the reconcile, the images and the second answer.
        await _until(lambda: len(pacer._lock._waiters or ()) == 4)
        assert [writing, looking] == [2, 3] and await statuses() == ["done", "running", "running", "running"]
        stopped_at = asyncio.get_running_loop().time()
    assert asyncio.get_running_loop().time() - stopped_at < IN_TIME_S

    # What is to be read later was written first, then came what a new start makes up for.
    assert seen == await statuses() == ["done", "failed", "failed", "failed"]
    assert {(await env.turn(id)).error for id in (writing, looking)} == {RESTARTED}
    async with TestingSessionLocal() as db:
        assert (await db.get_one(AssistantProposal, 1)).result["summary"] == INTERRUPTED
    assert filling.cancelled()
    # Only the request that is out goes on, with its slot.
    left = asyncio.all_tasks() - before - env.picnic._tasks
    assert left == set(), left
    for sent in list(env.picnic._tasks):
        sent.cancel()
    await asyncio.gather(*env.picnic._tasks, return_exceptions=True)
