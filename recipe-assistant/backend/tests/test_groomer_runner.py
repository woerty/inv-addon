"""The groomer's runner: order, failures, the loop, status, "run now", the switch, the triggers.

Where only the control flow is tested, the five tasks are replaced by
recorders; the end-to-end test runs the real ones against FakeAI and
FakePicnic. Nothing here really sleeps: the loop's waits are patched.
"""

import asyncio
import io
import json
from datetime import date, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app import main
from app.config import Settings, get_settings
from app.models.groom import GroomLog
from app.models.inventory import InventoryItem
from app.models.meal_plan import Dish, DishIngredient, MealPlanEntry
from app.models.picnic import PicnicEanLink
from app.schemas.planner import DishIn, IngredientIn
from app.services import ai_planner, restock, restock_schedule
from app.services.ai_json import AIError, get_ai_client
from app.services.groomer import entries, equivalents, ingredients, inventory, limits, log, runner
from app.services.groomer.base import TaskResult
from app.services.meal_plan import apply_dish
from app.services.picnic.client import PicnicNotConfigured, PicnicReauthRequired
from app.services.restock import ReconcileSummary
from tests.conftest import TestingSessionLocal
from tests.groomer_fakes import FakeAI, FakePicnic, FakeTasks, blocked_picnic, reset_runner

TODAY = date(2026, 12, 21)
TOMORROW = date(2026, 12, 22)
NAMES = ["unknown", "entries", "ingredients", "equivalents", "inventory"]
PICNIC = object()   # stands in for the Picnic client; the recorders only pass it on
AI = object()
NO_KEY = "Kein Anthropic-API-Schlüssel hinterlegt. Bitte in den Add-on-Optionen eintragen."


@pytest.fixture(autouse=True)
def fresh_runner():
    """Nothing kept from an earlier test."""
    reset_runner()
    yield
    reset_runner()


@pytest.fixture
def tasks(monkeypatch) -> FakeTasks:
    return FakeTasks(monkeypatch)


async def _run(picnic=PICNIC, ai=AI, **kwargs) -> runner.RunSummary:
    return await runner.run_once(TestingSessionLocal, lambda: picnic, lambda: ai, today=TODAY, **kwargs)


async def _logged() -> list[str]:
    """Targets of the log rows that were committed."""
    async with TestingSessionLocal() as db:
        return list((await db.execute(select(GroomLog.target).order_by(GroomLog.id))).scalars())


# --- One run ---


async def test_runs_the_tasks_in_order_and_commits_each(tasks: FakeTasks):
    summary = await _run()

    assert tasks.names == NAMES
    assert await _logged() == NAMES            # the recorders flush only: the runner committed
    run_id = summary.run_id
    assert run_id and all(kwargs["run_id"] == run_id for _, _, kwargs in tasks.calls)
    assert tasks.calls[1][1:] == ((AI,), {"run_id": run_id, "today": TODAY})
    assert tasks.calls[2][1] == (PICNIC, AI) and tasks.calls[3][1] == (PICNIC, AI)
    assert tasks.calls[4][1] == (AI,)
    assert set(summary.tasks) == set(NAMES) and summary.error is None
    assert summary.finished_at is not None and summary.started_at <= summary.finished_at
    assert runner.last_run() is summary


@pytest.mark.parametrize("kind", ["no_key", "auth"])
async def test_missing_api_key_ends_the_run_quietly(tasks: FakeTasks, kind: str):
    tasks.outcomes["entries"] = AIError(NO_KEY, 503, kind)

    summary = await _run()

    assert tasks.names == ["unknown", "entries"]   # no more Claude requests this run
    assert summary.error == NO_KEY
    assert summary.tasks["entries"].error == NO_KEY
    assert set(summary.tasks) == {"unknown", "entries"}
    assert await _logged() == ["unknown"]           # the failed task's writes are rolled back


@pytest.mark.parametrize("error, message", [
    (RuntimeError("kaputt"), runner.CRASHED),
    # an error about one request only; Claude being away ends the Claude tasks (limits tests)
    (AIError("Claude hat die Anfrage abgelehnt.", kind="refusal"), "Claude hat die Anfrage abgelehnt."),
])
async def test_a_crashing_task_does_not_stop_the_others(tasks: FakeTasks, error: Exception, message: str):
    tasks.outcomes["entries"] = error

    summary = await _run()

    assert tasks.names == NAMES
    assert summary.tasks["entries"] == TaskResult(error=message)
    assert summary.error == message
    assert await _logged() == ["unknown", "ingredients", "equivalents", "inventory"]


async def test_run_once_never_raises():
    def broken_session():
        raise RuntimeError("Datenbank weg")

    summary = await runner.run_once(broken_session, lambda: PICNIC, lambda: AI, today=TODAY)

    assert summary.error == runner.CRASHED
    assert summary.finished_at is not None
    assert runner.last_run() is summary


@pytest.mark.parametrize("error", [PicnicNotConfigured("not set"), PicnicReauthRequired("2FA")])
async def test_picnic_not_configured_runs_without_picnic(tasks: FakeTasks, error: Exception):
    def no_picnic():
        raise error

    summary = await runner.run_once(TestingSessionLocal, no_picnic, lambda: AI, today=TODAY)

    assert tasks.names == NAMES
    assert tasks.picnic("ingredients") is None and tasks.picnic("equivalents") is None
    assert summary.error is None


async def test_without_picnic_credentials_the_default_client_is_not_used(monkeypatch):
    monkeypatch.setattr(runner, "get_picnic_client", lambda: pytest.fail("Picnic must not be asked"))
    with pytest.raises(PicnicNotConfigured):
        runner.picnic_client()


async def test_a_picnic_error_disables_picnic_for_the_rest_of_the_run(tasks: FakeTasks):
    tasks.outcomes["ingredients"] = TaskResult(done=2, error=ingredients.PICNIC_FAILED)

    summary = await _run()

    assert tasks.names == NAMES
    assert tasks.picnic("ingredients") is PICNIC
    assert tasks.picnic("equivalents") is None
    assert summary.error == ingredients.PICNIC_FAILED


@pytest.mark.parametrize("name, outcome", [
    ("entries", TaskResult(error=ingredients.PICNIC_FAILED)),   # not a Picnic task, whatever it says
    ("entries", RuntimeError("kaputt")),
    ("ingredients", RuntimeError("kaputt")),                    # crashed is not "Picnic failed"
])
async def test_only_a_failed_picnic_search_switches_picnic_off(tasks: FakeTasks, name: str, outcome):
    tasks.outcomes[name] = outcome

    await _run()

    assert tasks.picnic("equivalents") is PICNIC


@pytest.mark.parametrize("name", NAMES)
def test_each_picnic_task_reports_its_own_failed_search(name: str):
    own = {"ingredients": ingredients.PICNIC_FAILED, "equivalents": equivalents.PICNIC_FAILED}
    for message in (ingredients.PICNIC_FAILED, equivalents.PICNIC_FAILED, "kaputt", None):
        expected = message is not None and own.get(name) == message
        assert runner._picnic_failed(name, TaskResult(error=message)) is expected


async def test_a_run_waits_for_a_running_reconcile(tasks: FakeTasks):
    async with restock.reconcile_lock:
        run = asyncio.create_task(_run())
        for _ in range(5):
            await asyncio.sleep(0)
        assert tasks.calls == []
        assert runner.is_running()
        runner.request_run("restock")          # the reconcile's own request, as it finishes
    summary = await run

    assert tasks.names == NAMES
    assert tasks.reconciling == [False] * 5    # the reconcile lock is not held during the run
    assert summary.error is None
    assert not runner._wake.is_set()           # this run covered it: no second run right after


async def test_a_change_during_the_run_asks_for_the_next_one(tasks: FakeTasks, monkeypatch):
    async def tidy(db, ai, **kwargs):
        runner.request_run("dish")             # someone saves a dish while the run goes on
        return TaskResult()

    monkeypatch.setattr(inventory, "tidy", tidy)
    await _run()

    assert runner._wake.is_set()


async def test_end_to_end_entry_becomes_dish_becomes_linked():
    async with TestingSessionLocal() as db:
        entry = MealPlanEntry(day=TOMORROW, slot="abend", title="Spaghetti Bolognese")
        db.add(entry)
        await db.commit()
        entry_id = entry.id
    ai = FakeAI([
        {"eintraege": [{"id": entry_id, "gericht_id": 0, "sicher": True, "grund": "Lässt sich kochen.",
                        "neues_gericht": {"name": "Spaghetti Bolognese", "portionen": 2,
                                          "zubereitung": "1. Kochen.",
                                          "zutaten": [{"name": "Spaghetti", "menge": "250 g",
                                                       "grundzutat": False}]}}]},
        {"zuordnungen": [{"schluessel": "spaghetti", "produkt_id": "s1",
                          "packungen": [{"menge": "250 g", "packungen": 0.5}], "sicher": True,
                          "grund": "Gängige 500-g-Packung.", "neue_suche": ""}]},
    ])
    picnic = FakePicnic({"Spaghetti": [{"id": "s1", "name": "Barilla Spaghetti", "unit_quantity": "500 g",
                                        "image_id": None, "display_price": 199}]})

    summary = await _run(picnic, ai)

    assert summary.error is None
    assert (summary.tasks["entries"].changed, summary.tasks["ingredients"].changed) == (1, 1)
    assert picnic.searches == ["Spaghetti"] and len(ai.requests) == 2
    async with TestingSessionLocal() as db:
        entry = await db.get(MealPlanEntry, entry_id)
        dish = await db.get(Dish, entry.dish_id)
        [row] = dish.ingredients
        assert (row.picnic_id, row.packs, row.link_state) == ("s1", 0.5, "auto")
        kinds = (await db.execute(select(GroomLog.kind, GroomLog.run_id).order_by(GroomLog.id))).all()
    assert kinds == [("entry_dish", summary.run_id), ("ingredient_link", summary.run_id)]


@pytest.mark.parametrize("status, body", [
    (429, {"error": {"code": "TOO_MANY_REQUESTS", "message": "Too many requests"}}),
    (403, {"message": "Forbidden"}),
])
async def test_a_blocked_picnic_gets_one_request_and_leaves_everything_open(monkeypatch, status, body):
    """The real Picnic client over a session that only says no: "blocked" must not read as "no hits"."""
    async def no_wait(seconds):
        pass

    monkeypatch.setattr(asyncio, "sleep", no_wait)
    eans = [f"400000000000{i}" for i in range(3)]
    async with TestingSessionLocal() as db:
        dish = Dish(name="Eintopf")
        await apply_dish(db, dish, DishIn(name="Eintopf", ingredients=[
            IngredientIn(name=name) for name in ("Linsen", "Lauch", "Sellerie", "Speck")]))
        db.add(dish)
        for ean in eans:
            db.add(InventoryItem(barcode=ean, name=f"Artikel {ean}", quantity=1, groomed_at=datetime(2026, 12, 1)))
            db.add(PicnicEanLink(ean=ean, picnic_id=None, checked_at=datetime(2026, 12, 1)))
        await db.commit()
    picnic, session = blocked_picnic(status, body)
    nothing = {"produkt_id": "", "packungen": [], "sicher": True, "grund": "Nichts gefunden.", "neue_suche": ""}
    ai = FakeAI([{"zuordnungen": [{"schluessel": name, **nothing} for name in ("linsen", "lauch", "sellerie", "speck")]},
                 {"zuordnungen": [{"ean": ean, **{k: v for k, v in nothing.items() if k != "packungen"}} for ean in eans]}])

    summary = await _run(picnic, ai)

    assert len(session.urls) == 1
    assert ai.requests == []
    assert summary.error == ingredients.PICNIC_FAILED
    async with TestingSessionLocal() as db:
        assert {row.link_state for row in (await db.execute(select(DishIngredient))).scalars()} == {"new"}
        assert {row.equivalent_checked_at for row in (await db.execute(select(PicnicEanLink))).scalars()} == {None}
    assert await _logged() == []


# --- The loop ---


class StopLoop(BaseException):
    """Ends groom_forever in the test (it survives every Exception)."""


def _summary(*results: TaskResult, error: str | None = None) -> runner.RunSummary:
    return runner.RunSummary(run_id="r", started_at=datetime(2026, 12, 21, 10), finished_at=None,
                             tasks=dict(zip(NAMES, results)), error=error)


async def test_loop_debounces_and_shortens_the_wait_only_when_more_is_left(monkeypatch):
    more = TaskResult(done=1, more=True)
    outcomes = [
        _summary(TaskResult()),           # 1: a change comes in meanwhile
        _summary(TaskResult(), more),     # 2: more left, no error: follow-up soon
        _summary(more, error=NO_KEY),     # 3: more left, but an error: no follow-up
        RuntimeError("kaputt"),           # 4: the loop survives it
        StopLoop(),
    ]
    runs: list[int] = []
    waits: list[tuple[str, float]] = []

    async def run_once():
        runner._wake.clear()                  # as the real one does before its tasks read anything
        runs.append(len(runs) + 1)
        if len(runs) == 1:
            runner.request_run("eins")
        outcome = outcomes[len(runs) - 1]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def pause(seconds: float) -> None:
        waits.append(("pause", seconds))
        if seconds == runner.DEBOUNCE_S:      # more changes in a row
            runner.request_run("zwei")
            runner.request_run("drei")
        await asyncio.sleep(0)

    async def woken_within(seconds: float) -> bool:
        waits.append(("wait", seconds))
        return runner._wake.is_set()          # no real waiting: woken, or the time is up

    monkeypatch.setattr(runner, "run_once", run_once)
    monkeypatch.setattr(runner, "_pause", pause)
    monkeypatch.setattr(runner, "_woken_within", woken_within)

    with pytest.raises(StopLoop):
        await runner.groom_forever()

    assert runs == [1, 2, 3, 4, 5]           # three wake-ups made one run (2)
    assert waits == [
        ("pause", runner.STARTUP_DELAY_S),
        ("wait", limits.INTERVAL_S),          # after 1: woken at once
        ("pause", runner.DEBOUNCE_S),
        ("wait", limits.FOLLOWUP_S),          # after 2: the signal was used up by run 2
        ("wait", limits.INTERVAL_S),          # after 3
        ("wait", limits.INTERVAL_S),          # after the crash
    ]
    assert (runner.STARTUP_DELAY_S, limits.INTERVAL_S, runner.DEBOUNCE_S, limits.FOLLOWUP_S) == (
        120, 6 * 60 * 60, 30, 600)


async def test_request_run_wakes_the_wait_and_is_harmless_without_a_loop():
    assert await runner._woken_within(0) is False
    runner.request_run("Test")               # no loop runs: nothing happens but the signal
    assert await runner._woken_within(0) is True


async def test_lifespan_starts_the_groomer_only_when_switched_on_and_stops_every_run(monkeypatch):
    started: list[bool] = []

    async def groom_forever():
        started.append(True)
        await asyncio.Event().wait()         # until the shutdown cancels it

    async def run_once(**kwargs):
        await asyncio.Event().wait()         # a run by hand that is still going at shutdown

    monkeypatch.setattr(main, "groom_forever", groom_forever)
    monkeypatch.setattr(runner, "run_once", run_once)
    for enabled in (True, False):
        settings = Settings(database_url="postgresql+asyncpg://unused/unused", groomer_enabled=enabled)
        monkeypatch.setattr(main, "get_settings", lambda: settings)
        async with main.lifespan(main.app):
            assert runner.start_run()
            [by_hand] = runner._background
            await asyncio.sleep(0)
        assert by_hand.cancelled() and not runner._background
    assert started == [True]


# --- Status, run now, the switch ---


async def test_backlog_counts_what_each_task_would_do(monkeypatch):
    asked: dict[str, tuple] = {}
    for module, attr, key in ((inventory, "unknown_count", "unknown"), (entries, "pending_count", "entries"),
                              (ingredients, "pending_count", "ingredients"),
                              (equivalents, "pending_count", "equivalents"),
                              (inventory, "pending_count", "inventory")):
        async def count(db, *args, key=key):
            asked[key] = args
            return NAMES.index(key) + 1
        monkeypatch.setattr(module, attr, count)

    async with TestingSessionLocal() as db:
        assert await runner.backlog(db, TODAY) == {
            "unknown": 1, "entries": 2, "ingredients": 3, "equivalents": 4, "inventory": 5}
    assert asked == {"unknown": (), "entries": (TODAY,), "ingredients": (), "equivalents": (),
                     "inventory": ()}


async def test_status_reports_backlog_open_and_last_run(client: AsyncClient, tasks: FakeTasks):
    r = await client.get("/api/groomer/status")
    assert r.status_code == 200, r.text
    has_key = r.json().pop("has_key")
    assert isinstance(has_key, bool)
    assert r.json() == {"enabled": True, "has_key": has_key, "running": False, "last_run": None, "open": 0,
                        "backlog": dict.fromkeys(NAMES, 0)}

    async with TestingSessionLocal() as db:
        db.add_all([
            InventoryItem(barcode="4000000000001", name="Unbekanntes Produkt", quantity=1),
            InventoryItem(barcode="4000000000002", name="Milch", quantity=1),
            InventoryItem(barcode="EIGEN-0A1B2C3D4E5F", name="Apfelmus", quantity=1),
            MealPlanEntry(day=runner.local_today() + timedelta(days=1), slot="abend", title="Pizza"),
        ])
        await log.record(db, kind="probe", target="a", summary="Vorschlag", before={}, after={},
                         status="suggested", unsure=True)
        await log.record(db, kind="probe", target="b", summary="Sicher", before={}, after={})
        await db.commit()
    await client.post("/api/planner/dishes", json={"name": "Bolognese", "ingredients": [{"name": "Hack"}]})
    tasks.outcomes["inventory"] = TaskResult(done=3, changed=2, suggested=1, more=True)
    await _run()

    body = (await client.get("/api/groomer/status")).json()
    assert body["backlog"] == {"unknown": 1, "entries": 1, "ingredients": 1, "equivalents": 1,
                               "inventory": 2}
    assert body["open"] == 1
    run = body["last_run"]
    assert set(run) == {"started_at", "finished_at", "error", "tasks", "picnic_waiting"}
    assert run["error"] is None and list(run["tasks"]) == NAMES
    assert run["picnic_waiting"] is False
    assert run["tasks"]["inventory"] == {"done": 3, "changed": 2, "suggested": 1, "more": True,
                                         "error": None}
    for stamp in (run["started_at"], run["finished_at"]):
        assert datetime.fromisoformat(stamp).utcoffset() == timedelta(0)

    tasks.outcomes["ingredients"] = TaskResult(waiting=True)     # the search ceiling stopped it
    await _run(by_hand=True)
    assert (await client.get("/api/groomer/status")).json()["last_run"]["picnic_waiting"] is True


@pytest.mark.parametrize("key", ["test", None])
async def test_status_says_whether_there_is_a_key(client: AsyncClient, key: str | None):
    """Without one nothing is linked by itself, and the pages must not promise it."""
    main.app.dependency_overrides[get_ai_client] = lambda: FakeAI([], api_key=key)
    try:
        assert (await client.get("/api/groomer/status")).json()["has_key"] is (key is not None)
    finally:
        del main.app.dependency_overrides[get_ai_client]


async def test_log_times_carry_an_offset(client: AsyncClient):
    async with TestingSessionLocal() as db:
        await log.record(db, kind="probe", target="a", summary="Sicher", before={}, after={})
        await db.commit()

    [entry] = (await client.get("/api/groomer/log")).json()

    assert datetime.fromisoformat(entry["created_at"]).utcoffset() == timedelta(0)


async def test_run_endpoint_starts_once_and_reports_a_running_groomer(client: AsyncClient, monkeypatch):
    release = asyncio.Event()
    runs: list[int] = []

    async def run_once(**kwargs):
        runs.append(1)
        await release.wait()

    monkeypatch.setattr(runner, "run_once", run_once)

    r = await client.post("/api/groomer/run")
    assert (r.status_code, r.json()) == (202, {"started": True})
    await asyncio.sleep(0)
    assert (await client.get("/api/groomer/status")).json()["running"] is True
    r = await client.post("/api/groomer/run")
    assert (r.status_code, r.json()) == (200, {"started": False, "message": "Die Pflege läuft bereits."})

    release.set()
    await asyncio.gather(*runner._background)
    assert runs == [1]
    assert (await client.get("/api/groomer/status")).json()["running"] is False

    async with runner.groom_lock:            # the loop's own run
        r = await client.post("/api/groomer/run")
    assert (r.status_code, r.json()) == (200, {"started": False, "message": "Die Pflege läuft bereits."})
    assert runs == [1]


async def test_run_endpoint_respects_the_switch(client: AsyncClient, monkeypatch):
    monkeypatch.setattr(runner, "run_once", lambda: pytest.fail("the groomer is switched off"))
    monkeypatch.setenv("GROOMER_ENABLED", "false")
    get_settings.cache_clear()

    r = await client.post("/api/groomer/run")

    assert (r.status_code, r.json()) == (
        200, {"started": False, "message": "Die Pflege ist in den Add-on-Optionen abgeschaltet."})
    assert (await client.get("/api/groomer/status")).json()["enabled"] is False


# --- What asks for a run ---


@pytest.fixture
def run_requests(monkeypatch) -> list[str]:
    reasons: list[str] = []
    monkeypatch.setattr(runner, "request_run", lambda reason="": reasons.append(reason))
    return reasons


async def test_saving_a_dish_requests_a_run(client: AsyncClient, run_requests: list[str]):
    dish = (await client.post("/api/planner/dishes", json={"name": "Bolognese"})).json()
    await client.put(f"/api/planner/dishes/{dish['id']}", json={"name": "Bolognese",
                                                                "ingredients": [{"name": "Hack"}]})
    assert run_requests == ["dish", "dish"]

    day = {"day": TOMORROW.isoformat(), "slot": "abend"}
    await client.post("/api/planner/plan/entries", json={**day, "dish_id": dish["id"]})
    assert run_requests == ["dish", "dish"]          # an entry with a dish leaves the groomer nothing
    typed = (await client.post("/api/planner/plan/entries", json={**day, "title": "Pizza"})).json()
    await client.put(f"/api/planner/plan/entries/{typed['id']}", json={"note": "mit Salat"})
    assert run_requests[2:] == ["entry"]              # a note is no new question
    await client.put(f"/api/planner/plan/entries/{typed['id']}", json={"title": "Pizza Margherita"})
    assert run_requests[2:] == ["entry", "entry"]
    copy = {"day": (TOMORROW + timedelta(days=1)).isoformat(), "slot": "abend"}
    with_dish = (await client.get("/api/planner/plan", params={"start": day["day"], "end": day["day"]})).json()[0]
    await client.post(f"/api/planner/plan/entries/{with_dish['id']}/copy", json=copy)
    assert run_requests[2:] == ["entry", "entry"]     # a copy with its dish needs nothing
    await client.post(f"/api/planner/plan/entries/{typed['id']}/copy", json=copy)
    assert run_requests[2:] == ["entry", "entry", "entry"]
    async with TestingSessionLocal() as db:
        (await db.get(MealPlanEntry, typed["id"])).groomed_at = datetime(2026, 12, 20)
        await db.commit()
    await client.post(f"/api/planner/plan/entries/{typed['id']}/copy", json=copy)
    assert run_requests[2:] == ["entry", "entry", "entry"]     # looked at: the copy is too

    week = {"start": TODAY.isoformat(), "end": (TODAY + timedelta(days=6)).isoformat()}
    ai = FakeAI([{"antwort": "Nichts zu tun.", "neue_gerichte": [], "eintraege": [], "entfernen": []}])
    main.app.dependency_overrides[ai_planner.get_planner_ai] = lambda: ai
    try:
        assert (await client.post("/api/planner/assistant", json={**week, "message": "Plane"})).status_code == 200
    finally:
        main.app.dependency_overrides.pop(ai_planner.get_planner_ai, None)
    await client.post("/api/planner/plan/proposals/accept", json=week)
    assert run_requests[5:] == ["assistant", "proposals"]


async def test_linking_by_hand_requests_a_run(client: AsyncClient, run_requests: list[str]):
    """Same-named ingredients with another amount wait for their packs then."""
    dish = (await client.post("/api/planner/dishes", json={"name": "Suppe", "ingredients": [
        {"name": "Lauch", "amount": "1 Stange"}, {"name": "Lauch", "amount": "3 Stangen"}]})).json()
    run_requests.clear()
    url = f"/api/planner/ingredients/{dish['ingredients'][0]['id']}/link"

    await client.put(url, json={"picnic_id": "s7", "picnic_name": "Bio Lauch", "packs": 0.5, "same_name": False})
    assert run_requests == []
    await client.put(url, json={"picnic_id": "s7", "picnic_name": "Bio Lauch", "packs": 0.5, "same_name": True})
    assert run_requests == ["link"]


async def test_log_actions_that_leave_work_request_a_run(client: AsyncClient, run_requests: list[str]):
    async with TestingSessionLocal() as db:
        entry = MealPlanEntry(day=TOMORROW, slot="abend", title="Linsensuppe")
        db.add(entry)
        await db.flush()
        dish = DishIn(name="Linsensuppe", ingredients=[IngredientIn(name="Linsen")]).model_dump()
        suggested = await log.record(db, kind="entry_dish", target=f"entry:{entry.id}", summary="Gericht",
                                     before={"dish_id": None, "title": "Linsensuppe"},
                                     after={"dish": dish, "created": True}, status="suggested", unsure=True)
        nothing = await log.record(db, kind="ingredient_link", target="zutat:safran", summary="nichts gefunden",
                                   before={"key": "safran", "picnic_id": None},
                                   after={"key": "safran", "picnic_id": None})
        linked = await log.record(db, kind="ingredient_link", target="zutat:lauch", summary="Lauch", unsure=True,
                                  before={"key": "lauch", "picnic_id": None},
                                  after={"key": "lauch", "picnic_id": "s7"})
        await db.commit()

    async def act(row: GroomLog, action: str) -> None:
        r = await client.post(f"/api/groomer/log/{row.id}/{action}")
        assert r.status_code == 200, r.text

    await act(linked, "accept")
    await act(linked, "undo")
    assert run_requests == []             # settled by a person: nothing to do
    await act(suggested, "accept")        # the new dish's ingredients want products
    assert run_requests == ["accept"]
    await act(nothing, "undo")            # "no product found": look again
    assert run_requests == ["accept", "undo"]
    assert (await client.post(f"/api/groomer/log/{nothing.id}/undo")).status_code == 409
    assert run_requests == ["accept", "undo"]


async def test_a_new_barcode_requests_a_run(client: AsyncClient, run_requests: list[str]):
    await client.post("/api/inventory/barcode", json={"barcode": "4000000000001"})
    assert run_requests == ["barcode"]
    await client.post("/api/inventory/barcode", json={"barcode": "4000000000001"})
    await client.post("/api/inventory/scan-in", json={"barcode": "4000000000001"})
    assert run_requests == ["barcode"]               # one more of a known row: nothing new
    r = await client.post("/api/inventory/scan-in", json={"barcode": "4000000000002"})
    assert r.json()["created"] is True
    assert run_requests == ["barcode", "barcode"]


async def _groomed(*barcodes: str) -> None:
    async with TestingSessionLocal() as db:
        for barcode in barcodes:
            db.add(InventoryItem(barcode=barcode, name="Unbekanntes Produkt", category="Sonstiges",
                                 quantity=1, groomed_at=datetime(2026, 12, 1)))
        await db.commit()


async def _groomed_at(barcode: str) -> datetime | None:
    async with TestingSessionLocal() as db:
        item = (await db.execute(select(InventoryItem).where(InventoryItem.barcode == barcode))).scalar_one()
        return item.groomed_at


async def test_relookup_and_import_reset_groomed_at_and_request_a_run(
        client: AsyncClient, run_requests: list[str], monkeypatch):
    await _groomed("4000000000001", "4000000000002", "4000000000003", "4000000000004", "4000000000005")

    assert (await client.post("/api/inventory/relookup/4000000000001")).json()["updated"] is True
    assert await _groomed_at("4000000000001") is None
    assert run_requests == ["relookup"]

    assert (await client.post("/api/inventory/relookup-all")).json()["updated"] == 4
    assert await _groomed_at("4000000000002") is None
    assert run_requests == ["relookup", "relookup"]

    async def no_picnic():
        return None

    monkeypatch.setattr("app.routers.inventory._opt_picnic_client", no_picnic)
    await _groomed("4000000000006", "4000000000007")
    backup = {"inventory": [
        {"barcode": "4000000000006", "name": "Milch", "category": "Sonstiges", "quantity": 2},
        {"barcode": "4000000000007", "name": "Unbekanntes Produkt", "category": "Sonstiges", "quantity": 3},
        {"barcode": "4000000000008", "name": "Brot", "quantity": 1},
    ]}
    files = {"file": ("backup.json", io.BytesIO(json.dumps(backup).encode()), "application/json")}
    assert (await client.post("/api/inventory/import", files=files)).status_code == 200

    assert await _groomed_at("4000000000006") is None            # renamed by the file: sort it in again
    assert await _groomed_at("4000000000007") == datetime(2026, 12, 1)   # same name and category
    assert await _groomed_at("4000000000008") is None
    assert run_requests == ["relookup", "relookup", "import"]


async def test_a_successful_reconcile_requests_a_run(run_requests: list[str], monkeypatch):
    async def reconcile(db, client):
        return ReconcileSummary()

    monkeypatch.setattr(restock_schedule, "reconcile_all", reconcile)
    assert await restock_schedule.run_reconcile_once(TestingSessionLocal, lambda: PICNIC) is not None
    assert run_requests == ["restock"]

    async def failing(db, client):
        raise RuntimeError("Picnic weg")

    monkeypatch.setattr(restock_schedule, "reconcile_all", failing)
    assert await restock_schedule.run_reconcile_once(TestingSessionLocal, lambda: PICNIC) is None
    assert run_requests == ["restock"]
