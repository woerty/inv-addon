"""Groomer log: undo, accept and dismiss through the API.

The kind "probe" stands in for a groomer task; its handlers only note that
they were called, and raise a conflict on request.
"""

import pytest
from httpx import AsyncClient

from app.services.groomer import log
from app.services.groomer.log import GroomConflict, Handlers
from tests.conftest import TestingSessionLocal


class Probe:
    """Handlers for kind "probe": note each call; with `conflict` set, touch the entry and refuse."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []
        self.conflict: str | None = None

    async def _note(self, action: str, entry) -> None:
        self.calls.append((action, entry.id))
        if self.conflict is not None:
            entry.summary = "vom Handler halb geändert"
            raise GroomConflict(self.conflict)

    async def undo(self, db, entry) -> None:
        await self._note("undo", entry)

    async def accept(self, db, entry) -> None:
        await self._note("accept", entry)


@pytest.fixture
def probe() -> Probe:
    probe = Probe()
    log.register("probe", Handlers(undo=probe.undo, accept=probe.accept))
    return probe


async def _entry(status: str = "applied", unsure: bool = False, kind: str = "probe") -> int:
    async with TestingSessionLocal() as db:
        entry = await log.record(db, kind=kind, target="probe:1", summary="Probe", reason="weil",
                                 before={"wert": 1}, after={"wert": 2}, status=status,
                                 unsure=unsure, run_id="r1")
        assert entry.id is not None and entry.created_at is not None  # readable without a refresh
        await db.commit()
        return entry.id


async def _act(client: AsyncClient, entry_id: int, action: str):
    return await client.post(f"/api/groomer/log/{entry_id}/{action}")


async def _log(client: AsyncClient, **params) -> list[dict]:
    r = await client.get("/api/groomer/log", params=params)
    assert r.status_code == 200, r.text
    return r.json()


async def test_undo_marks_the_entry_and_calls_the_handler(client: AsyncClient, probe: Probe):
    entry_id = await _entry()
    r = await _act(client, entry_id, "undo")
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["id"], body["status"], body["can_undo"], body["can_accept"]) == (
        entry_id, "undone", False, False)
    assert probe.calls == [("undo", entry_id)]
    assert (await _log(client))[0]["status"] == "undone"


async def test_undo_twice_is_a_conflict(client: AsyncClient, probe: Probe):
    entry_id = await _entry()
    assert (await _act(client, entry_id, "undo")).status_code == 200
    r = await _act(client, entry_id, "undo")
    assert r.status_code == 409
    assert r.json() == {"detail": {"error": "Das ist schon erledigt."}}
    assert probe.calls == [("undo", entry_id)]


async def test_conflict_from_the_handler_changes_nothing(client: AsyncClient, probe: Probe):
    entry_id = await _entry()
    probe.conflict = "x"
    r = await _act(client, entry_id, "undo")
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "x"
    [row] = await _log(client)
    assert (row["status"], row["summary"], row["can_undo"]) == ("applied", "Probe", True)


async def test_accept_applies_a_suggestion_and_confirms_an_unsure_one(client: AsyncClient, probe: Probe):
    suggested = await _entry(status="suggested", unsure=True)
    unsure = await _entry(unsure=True)
    sure = await _entry()

    r = await _act(client, suggested, "accept")
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["status"], body["unsure"], body["can_undo"], body["can_accept"]) == (
        "applied", False, True, False)

    r = await _act(client, unsure, "accept")
    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["unsure"], r.json()["can_accept"]) == ("applied", False, False)

    r = await _act(client, sure, "accept")
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "Das ist schon erledigt."
    assert probe.calls == [("accept", suggested), ("accept", unsure)]


async def test_missing_handlers_are_a_conflict_not_a_crash(client: AsyncClient):
    async def undo(db, entry) -> None:
        pass

    log.register("probe-without-accept", Handlers(undo=undo, accept=None))
    unsure = await _entry(unsure=True, kind="probe-without-accept")
    suggested = await _entry(status="suggested", unsure=True, kind="probe-without-accept")
    unknown = await _entry(kind="no-such-kind")

    r = await _act(client, unsure, "accept")  # confirming needs no handler
    assert (r.status_code, r.json()["unsure"]) == (200, False)
    r = await _act(client, suggested, "accept")
    assert (r.status_code, r.json()["detail"]["error"]) == (409, "Das kann der Pfleger nicht übernehmen.")
    r = await _act(client, unknown, "undo")
    assert (r.status_code, r.json()["detail"]["error"]) == (409, "Diese Art Eintrag kennt der Pfleger nicht.")


async def test_dismiss_only_for_suggestions(client: AsyncClient, probe: Probe):
    suggested = await _entry(status="suggested", unsure=True)
    unsure = await _entry(unsure=True)

    r = await _act(client, suggested, "dismiss")
    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["can_undo"], r.json()["can_accept"]) == ("dismissed", False, False)

    assert (await _act(client, suggested, "dismiss")).status_code == 409
    assert (await _act(client, suggested, "accept")).status_code == 409
    r = await _act(client, unsure, "dismiss")
    assert (r.status_code, r.json()["detail"]["error"]) == (409, "Das ist schon erledigt.")
    assert probe.calls == []


async def test_log_lists_newest_first_and_open_only(client: AsyncClient, probe: Probe):
    sure = await _entry()
    unsure = await _entry(unsure=True)
    suggested = await _entry(status="suggested", unsure=True)
    dismissed = await _entry(status="suggested", unsure=True)
    undone = await _entry(unsure=True)
    assert (await _act(client, dismissed, "dismiss")).status_code == 200
    assert (await _act(client, undone, "undo")).status_code == 200

    rows = await _log(client)
    assert [row["id"] for row in rows] == [undone, dismissed, suggested, unsure, sure]
    assert set(rows[0]) == {"id", "created_at", "kind", "target", "summary", "reason", "status",
                            "unsure", "can_undo", "can_accept"}
    assert (rows[0]["kind"], rows[0]["target"], rows[0]["reason"]) == ("probe", "probe:1", "weil")

    assert [row["id"] for row in await _log(client, open="true")] == [suggested, unsure]
    assert [row["id"] for row in await _log(client, limit=2, offset=1)] == [dismissed, suggested]


async def test_unknown_entry_is_404(client: AsyncClient):
    for action in ("undo", "accept", "dismiss"):
        assert (await _act(client, 999, action)).status_code == 404
