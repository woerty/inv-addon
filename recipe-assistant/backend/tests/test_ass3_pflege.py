"""The groomer's list and the cats' foods over the ass3 link: what the apps get and may do.
The acts themselves are covered in test_groomer_log.py and test_cats.py."""

import pytest
from sqlalchemy import select

from app.models.cat import CatFeeding, CatFood
from app.models.groom import GroomLog
from app.services import cat_log
from app.services.groomer import acts, entries, runner
from app.services.link_snapshot import build_snapshot
from tests.conftest import TestingSessionLocal
from tests.test_ass3_link import _cmd, _food, fake_picnic, link, stub  # noqa: F401 - fixtures
from tests.test_ass3_picnic import _data, _error
from tests.test_groomer_log import _entry, probe  # noqa: F401 - fixture

NASS = {"name": "Nass", "unit": "Beutel", "amounts": [0.5, 1.0]}


async def _act(link, entry_id: int, action: str) -> dict:
    return await _data(link, "groom_log_action", {"id": entry_id, "action": action})


async def test_groom_log_get_lists_open_ones_with_the_state(link, probe):
    await _entry()
    unsure = await _entry(unsure=True)
    suggested = await _entry(status="suggested", unsure=True)
    data = await _data(link, "groom_log_get", {"open": True, "limit": 50, "offset": 0})
    assert [e["id"] for e in data["entries"]] == [suggested, unsure]
    assert set(data["entries"][0]) == {
        "id", "created_at", "kind", "summary", "reason", "status", "unsure", "can_undo", "can_accept"}
    assert data["entries"][0]["created_at"].endswith("+00:00")
    assert set(data["status"]) == {
        "enabled", "has_key", "running", "finished_at", "error", "picnic_waiting", "backlog", "open"}
    assert set(data["status"]["backlog"]) == {"unknown", "entries", "ingredients", "equivalents", "inventory"}
    assert data["status"]["open"] == 2
    rest = await _data(link, "groom_log_get", {"open": False, "limit": 1, "offset": 1})
    assert [e["id"] for e in rest["entries"]] == [unsure]


async def test_groom_log_action_accepts_dismisses_undoes(link, probe, monkeypatch):
    woken = []
    monkeypatch.setattr(runner, "request_run", woken.append)
    monkeypatch.setattr(entries, "KIND", "probe")
    first, second = await _entry(status="suggested", unsure=True), await _entry(status="suggested", unsure=True)
    done = await _act(link, first, "accept")
    assert (done["entry"]["status"], done["entry"]["can_undo"], done["open"]) == ("applied", True, 1)
    assert woken == ["accept"]
    done = await _act(link, second, "dismiss")
    assert (done["entry"]["status"], done["open"]) == ("dismissed", 0)
    assert (await _act(link, first, "undo"))["entry"]["status"] == "undone"
    assert probe.calls == [("accept", first), ("undo", first)]
    assert await _error(link, "groom_log_action", {"id": 999, "action": "undo"}) == "not_found"


async def test_a_done_entry_says_so(link, probe):
    entry = await _entry(status="suggested", unsure=True)
    await _act(link, entry, "accept")
    again = await _error(link, "groom_log_action", {"id": entry, "action": "accept"})
    assert again == "groom_conflict: Das ist schon erledigt."
    assert probe.calls == [("accept", entry)]


async def test_a_conflict_leaves_nothing_behind(link, probe):
    entry = await _entry()
    probe.conflict = "ü" * 300
    says = await _error(link, "groom_log_action", {"id": entry, "action": "undo"})
    assert says == "groom_conflict: " + "ü" * 200
    async with TestingSessionLocal() as db:
        row = await db.get(GroomLog, entry)
        assert (row.summary, row.status) == ("Probe", "applied")


async def test_groom_run_starts_or_says_why_not(link, monkeypatch):
    starts = iter([True, False])
    monkeypatch.setattr(runner, "start_run", lambda: next(starts))
    monkeypatch.setattr(acts, "get_settings", lambda: type("S", (), {"groomer_enabled": True}))
    assert await _data(link, "groom_run") == {"started": True, "message": None}
    assert await _data(link, "groom_run") == {"started": False, "message": "Die Pflege läuft bereits."}
    monkeypatch.setattr(acts, "get_settings", lambda: type("S", (), {"groomer_enabled": False}))
    assert await _data(link, "groom_run") == {
        "started": False, "message": "Die Pflege ist in den Add-on-Optionen abgeschaltet."}


async def test_cat_food_put_and_delete(link):
    new = NASS | {"name": " Nass ", "amounts": [1, 0.5, 1], "id": None, "seen": None}
    food = (await _data(link, "cat_food_put", new))["food"]
    assert food == NASS | {"id": food["id"]}
    assert await _data(link, "cat_food_put", new) == {"food": food, "foods": [food]}    # sent twice
    assert await _error(link, "cat_food_put", new | {"name": "nass"}) == "food_exists"
    async with TestingSessionLocal() as db:
        await cat_log.record_feeding(db, await db.get(CatFood, food["id"]), 1)

    renamed = NASS | {"id": food["id"], "name": "Nassfutter", "seen": NASS}
    assert (await _data(link, "cat_food_put", renamed))["foods"] == [food | {"name": "Nassfutter"}]
    await _data(link, "cat_food_put", renamed)      # so already
    assert await _error(link, "cat_food_put", renamed | {"name": "Dose"}) == "changed_meanwhile"
    assert await _error(link, "cat_food_delete", {"id": food["id"], "seen": NASS}) == "changed_meanwhile"
    delete = {"id": food["id"], "seen": NASS | {"name": "Nassfutter"}}
    assert await _data(link, "cat_food_delete", delete) == {"foods": []}
    assert await _error(link, "cat_food_delete", delete) == "not_found"
    async with TestingSessionLocal() as db:
        assert [f.food for f in await db.scalars(select(CatFeeding))] == ["Nass"]


async def test_snapshot_and_fingerprint_carry_groomer_open(link, stub, probe):
    entry = await _entry(status="suggested", unsure=True)
    async with TestingSessionLocal() as db:
        assert (await build_snapshot(db))["groomer_open"] == 1
    before = await link._fingerprint()
    stub.commands = [_cmd("groom_log_action", {"id": entry, "action": "dismiss"})]
    await link.poll_once()
    assert await link._fingerprint() != before
    assert stub.snapshots[-1]["groomer_open"] == 0
