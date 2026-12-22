"""The groomer and the chat assistant share one Picnic pacer: one log of
searches that the groomer's budget reads, and the gap between their requests.

The tasks are recorders (tests.groomer_fakes.FakeTasks); where time matters,
the clocks are moved by hand. Nothing waits, nothing leaves the machine.
"""

from datetime import date

import pytest

from app.services.groomer import limits, runner, search
from app.services.groomer.search import PicnicSearch
from app.services.picnic import catalog
from app.services.picnic.pacing import PicnicPacer, pacer
from tests.conftest import TestingSessionLocal
from tests.fixtures.picnic.fake_client import FakePicnicClient
from tests.groomer_fakes import FakePicnic, FakeTasks, reset_runner

TODAY = date(2026, 12, 21)
ALL = ["unknown", "entries", "ingredients", "equivalents", "inventory"]
WITHOUT_PICNIC = ["unknown", "entries", "inventory"]
AI = object()


@pytest.fixture(autouse=True)
def fresh_runner():
    """Nothing kept from an earlier test."""
    reset_runner()
    yield
    reset_runner()


def test_limits_reads_the_one_log():
    assert limits._picnic_searches is pacer.searches

    limits.note_picnic_search()

    assert pacer.search_count(caller_prefix="groomer") == 1


async def test_assistant_searches_hold_back_a_groomer_run(monkeypatch):
    now = 10_000.0
    monkeypatch.setattr(limits, "_clock", lambda: now)
    tasks = FakeTasks(monkeypatch)

    async def run(*, by_hand: bool = False) -> list[str]:
        tasks.calls.clear()
        await runner.run_once(TestingSessionLocal, FakePicnic, lambda: AI, today=TODAY, by_hand=by_hand)
        return tasks.names

    for _ in range(limits.PICNIC_BUDGET - 1):
        pacer.note_search("assistant.search", now=now)
    assert limits.picnic_free_in() == 0
    assert await run() == ALL                   # 39 inside: let in

    pacer.note_search("assistant.search", now=now)
    assert limits.picnic_free_in() > 0
    assert await run() == WITHOUT_PICNIC        # 40, all the assistant's: the Picnic tasks wait
    assert await run(by_hand=True) == ALL       # a run by hand searches all the same


async def test_groomer_searches_count_for_everyone():
    async with TestingSessionLocal() as db:
        searches = PicnicSearch(db, FakePicnic(), 0, hits=8)
        assert await searches("Mehl") == []
        assert await searches("Zucker") == []

    assert pacer.search_count() == 2
    assert pacer.search_count(caller_prefix="groomer") == 2
    assert pacer.search_count(caller_prefix="assistant") == 0


async def test_groomer_waits_for_a_recent_assistant_request(monkeypatch):
    clock = [100.0]
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    shared = PicnicPacer(clock=lambda: clock[0], sleep=sleep)
    monkeypatch.setattr(search, "pacer", shared)
    async with shared.slot("assistant.search"):
        pass                                    # the assistant's request has just ended

    async with TestingSessionLocal() as db:
        searches = PicnicSearch(db, FakePicnic(), 2.5, hits=8)
        await searches("Mehl")
        assert sleeps == [2.5]                  # the first of a run has no pause, but the gap holds
        await searches("Zucker")
        assert sleeps == [2.5, 2.5]             # its own pause, slept once


async def test_the_groomer_writes_its_hits_after_the_slot(monkeypatch):
    """A row may be locked by somebody who is waiting for a slot: an import, a backfill
    of images. Waiting for that row in the slot, both would wait forever."""
    in_slot = []
    write = catalog.upsert_product

    async def upsert(*args, **kwargs):
        in_slot.append(pacer._lock.locked())
        return await write(*args, **kwargs)

    monkeypatch.setattr(catalog, "upsert_product", upsert)
    async with TestingSessionLocal() as db:
        assert await PicnicSearch(db, FakePicnicClient(), 0, hits=8)("milch")
    assert in_slot and not any(in_slot)
