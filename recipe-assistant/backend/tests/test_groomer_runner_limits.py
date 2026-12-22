"""The groomer's runner, its limits: Claude away is remembered, and the runs that
start by themselves leave Picnic alone while the search budget is used up.

The tasks are recorders (tests.groomer_fakes.FakeTasks) and the monotonic
clock of groomer.limits is moved by hand: nothing waits, nothing leaves the
machine.
"""

import asyncio
from datetime import date, datetime

import pytest

from app.models.inventory import InventoryItem
from app.models.meal_plan import Dish
from app.schemas.planner import DishIn, IngredientIn
from app.services.ai_json import AIError
from app.services.groomer import equivalents, ingredients, limits, runner
from app.services.groomer.base import TaskResult
from app.services.groomer.search import PicnicSearch
from app.services.meal_plan import apply_dish
from tests.conftest import TestingSessionLocal
from tests.groomer_fakes import FakeAI, FakePicnic, FakeTasks, reset_runner

TODAY = date(2026, 12, 21)
ALL = ["unknown", "entries", "ingredients", "equivalents", "inventory"]
WITHOUT_PICNIC = ["unknown", "entries", "inventory"]
AI = object()
HOURS_6 = 6 * 60 * 60
NO_KEY = "Kein Anthropic-API-Schlüssel hinterlegt. Bitte in den Add-on-Optionen eintragen."
REJECTED = "Der Anthropic-API-Schlüssel wurde abgelehnt. Bitte in den Add-on-Optionen prüfen."
REFUSED = "Claude hat die Anfrage nicht angenommen (400)."
BUSY = "Claude ist gerade ausgelastet. Bitte gleich noch einmal versuchen."
MORE = TaskResult(done=1, more=True)


class Clock:
    """The monotonic clock of groomer.limits, moved by hand."""

    def __init__(self) -> None:
        self.now = 10_000.0

    def __call__(self) -> float:
        return self.now


class StopLoop(BaseException):
    """Ends groom_forever in the test (it survives every Exception)."""


@pytest.fixture(autouse=True)
def fresh_runner():
    """Nothing kept from an earlier test."""
    reset_runner()
    yield
    reset_runner()


@pytest.fixture
def tasks(monkeypatch) -> FakeTasks:
    return FakeTasks(monkeypatch)


@pytest.fixture
def clock(monkeypatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(limits, "_clock", clock)
    return clock


async def _run(tasks: FakeTasks, *, picnic: bool = False, by_hand: bool = False) -> tuple[list[str], runner.RunSummary]:
    """One run, by default without Picnic: the names of the tasks it called, and its summary."""
    tasks.calls.clear()
    client = FakePicnic() if picnic else None
    extra = {"by_hand": True} if by_hand else {}
    summary = await runner.run_once(TestingSessionLocal, lambda: client, lambda: AI, today=TODAY, **extra)
    return tasks.names, summary


def _searches(clock: Clock, count: int, *, then: float = 0) -> None:
    """`count` Picnic searches made now (by anyone), then `then` seconds pass."""
    for _ in range(count):
        limits.note_picnic_search()
    clock.now += then


def test_retry_times_and_the_picnic_budget():
    assert (limits.KEY_RETRY_S, limits.TASK_RETRY_S, limits.CLAUDE_RETRY_S) == (HOURS_6, HOURS_6, 600)
    assert (limits.PICNIC_WINDOW_S, limits.PICNIC_BUDGET, limits.PICNIC_CEILING) == (1800, 40, 120)
    assert limits.KEY_RETRY_S == limits.INTERVAL_S


# --- Claude away ---


@pytest.mark.parametrize("kind, message", [
    ("rate_limit", BUSY),
    ("status", "Claude hat die Anfrage nicht angenommen (529)."),
    ("connection", "Claude ist nicht erreichbar. Besteht eine Internetverbindung?"),
])
async def test_a_service_error_ends_the_claude_tasks_of_the_run(tasks: FakeTasks, clock: Clock, kind, message):
    tasks.outcomes["entries"] = AIError(message, kind=kind)

    called, summary = await _run(tasks)

    assert called == ["unknown", "entries"]     # no Picnic searches for answers nobody can get
    assert summary.error == message
    assert set(summary.tasks) == {"unknown", "entries"}


async def test_an_unreadable_answer_is_not_remembered(tasks: FakeTasks, clock: Clock):
    tasks.outcomes["entries"] = AIError("Die Antwort von Claude war nicht lesbar.", kind="empty")

    called, summary = await _run(tasks)
    assert called == ALL                        # the next task runs, as before

    del tasks.outcomes["entries"]
    clock.now += 1
    called, summary = await _run(tasks)
    assert called == ALL and summary.error is None


@pytest.mark.parametrize("kind, message", [
    ("bad_request", REFUSED),
    ("rejected", "Claude hat die Anfrage nicht angenommen (413)."),
    ("refusal", "Claude hat die Anfrage abgelehnt."),
    ("max_tokens", "Die Antwort wurde zu lang."),
])
async def test_an_error_about_one_request_holds_back_only_its_task(tasks: FakeTasks, clock: Clock, kind, message):
    tasks.outcomes["ingredients"] = AIError(message, kind=kind)
    tasks.searches["ingredients"] = 15          # what it spends before it can ask

    called, summary = await _run(tasks, picnic=True)
    assert called == ALL                        # the tasks after it run
    assert summary.error == message

    # The same request would be refused again: every dish saved meanwhile
    # must not cost its Picnic searches once more.
    others = [name for name in ALL if name != "ingredients"]
    for _ in range(5):
        clock.now += 60
        called, summary = await _run(tasks, picnic=True)
        assert called == others
        assert summary.tasks["ingredients"] == TaskResult(error=message)    # the page says why it waits
        assert summary.error is None            # nothing went wrong in this run
    assert limits.picnic_searches() == 15

    clock.now += HOURS_6 - 5 * 60 - 1
    assert (await _run(tasks, picnic=True))[0] == others
    clock.now += 1
    del tasks.outcomes["ingredients"]
    called, summary = await _run(tasks, picnic=True)
    assert called == ALL and summary.error is None


async def test_a_run_by_hand_tries_a_held_back_task_again(tasks: FakeTasks, clock: Clock):
    tasks.outcomes["entries"] = AIError(REFUSED, kind="bad_request")
    await _run(tasks)
    del tasks.outcomes["entries"]
    clock.now += 60
    assert (await _run(tasks))[0] == ["unknown", "ingredients", "equivalents", "inventory"]

    called, summary = await _run(tasks, by_hand=True)

    assert called == ALL and summary.error is None
    assert (await _run(tasks))[0] == ALL        # nothing is remembered any more


async def test_a_second_400_in_the_same_run_means_claude_is_away(tasks: FakeTasks, clock: Clock):
    """An account whose own spend limit is reached answers every request with 400."""
    tasks.outcomes.update(entries=AIError(REFUSED, kind="bad_request"),
                          ingredients=AIError(REFUSED, kind="bad_request"))

    called, summary = await _run(tasks)
    assert called == ["unknown", "entries", "ingredients"]
    assert summary.error == REFUSED

    tasks.outcomes.clear()
    clock.now += HOURS_6 - 1
    called, summary = await _run(tasks)
    assert called == ["unknown"] and summary.error == REFUSED
    clock.now += 1
    assert (await _run(tasks))[0] == ALL


@pytest.mark.parametrize("first, second", [("refusal", "refusal"), ("bad_request", "rejected"),
                                           ("max_tokens", "bad_request")])
async def test_other_refusals_of_two_tasks_do_not_mean_claude_is_away(tasks: FakeTasks, clock: Clock, first, second):
    tasks.outcomes.update(entries=AIError(REFUSED, kind=first), ingredients=AIError(REFUSED, kind=second))

    assert (await _run(tasks))[0] == ALL
    clock.now += 1
    assert (await _run(tasks))[0] == ["unknown", "equivalents", "inventory"]


async def test_400s_from_two_runs_do_not_mean_claude_is_away(tasks: FakeTasks, clock: Clock):
    tasks.outcomes["entries"] = AIError(REFUSED, kind="bad_request")
    await _run(tasks)
    tasks.outcomes["ingredients"] = AIError(REFUSED, kind="bad_request")
    clock.now += 60

    assert (await _run(tasks))[0] == ["unknown", "ingredients", "equivalents", "inventory"]


@pytest.mark.parametrize("kind, message, retry", [
    ("no_key", NO_KEY, HOURS_6),
    ("auth", REJECTED, HOURS_6),
    ("account", "Claude nimmt mit diesem Schlüssel keine Anfragen an (402).", HOURS_6),
    ("rate_limit", BUSY, 600),
    ("status", "Claude hat die Anfrage nicht angenommen (529).", 600),
    ("connection", "Claude ist nicht erreichbar. Besteht eine Internetverbindung?", 600),
])
async def test_claude_away_is_remembered_for_a_while(tasks: FakeTasks, clock: Clock, kind, message, retry):
    tasks.outcomes["entries"] = AIError(message, kind=kind)
    await _run(tasks)
    del tasks.outcomes["entries"]

    clock.now += retry - 1
    called, summary = await _run(tasks)
    assert called == ["unknown"]                # Claude is not even asked
    assert summary.error == message
    assert set(summary.tasks) == {"unknown"}

    clock.now += 1
    called, summary = await _run(tasks)
    assert called == ALL and summary.error is None     # time is up: tried again, and it went through

    clock.now += 1
    assert (await _run(tasks))[0] == ALL        # nothing is remembered after a run that went through


async def test_a_run_by_hand_asks_claude_anyway(tasks: FakeTasks, clock: Clock):
    tasks.outcomes["entries"] = AIError(NO_KEY, 503, "no_key")
    await _run(tasks)
    del tasks.outcomes["entries"]

    called, summary = await _run(tasks, by_hand=True)

    assert called == ALL and summary.error is None
    assert (await _run(tasks))[0] == ALL        # it went through: nothing remembered any more


async def test_a_run_by_hand_that_fails_again_is_remembered_again(tasks: FakeTasks, clock: Clock):
    tasks.outcomes["entries"] = AIError(BUSY, kind="rate_limit")
    await _run(tasks)
    clock.now += 300

    assert (await _run(tasks, by_hand=True))[0] == ["unknown", "entries"]
    clock.now += 599
    assert (await _run(tasks))[0] == ["unknown"]   # ten minutes from the run by hand


async def test_the_button_starts_a_run_by_hand(monkeypatch):
    seen: list[dict] = []

    async def run_once(**kwargs):
        seen.append(kwargs)

    monkeypatch.setattr(runner, "run_once", run_once)

    assert runner.start_run()
    await asyncio.gather(*runner._background)

    assert seen == [{"by_hand": True}]


# --- Picnic: a budget of searches per half hour ---


def test_the_budget_counts_the_searches_of_the_last_half_hour(clock: Clock):
    start = clock.now
    for _ in range(39):
        _searches(clock, 1, then=10)            # one every ten seconds
    assert (limits.picnic_searches(), limits.picnic_free_in()) == (39, 0)

    _searches(clock, 1)                         # the 40th, at start + 390
    assert (limits.picnic_searches(), limits.picnic_free_in()) == (40, 1410)   # the first leaves at start + 1800
    assert limits.picnic_free_in(budget=41) == 0

    clock.now = start + 1799
    assert limits.picnic_free_in() == 1
    clock.now = start + 1800
    assert (limits.picnic_searches(), limits.picnic_free_in()) == (39, 0)
    clock.now = start + 1800 + 390
    assert limits.picnic_searches() == 0
    assert not limits._picnic_searches          # old notes are dropped, not kept for ever


async def test_every_picnic_search_is_noted_failed_ones_too(clock: Clock):
    async with TestingSessionLocal() as db:
        search = PicnicSearch(db, FakePicnic(fail_after=3), 0, hits=8)
        assert await search("Mehl") == []
        assert await search("Zucker") == []
        assert await search("Hefe") is None     # Picnic refused this one

    assert limits.picnic_searches() == 3


async def test_a_few_searches_never_hold_the_next_run_back(tasks: FakeTasks, clock: Clock):
    """Five dishes saved within twenty minutes, each with a few new ingredients."""
    tasks.searches.update(ingredients=5, equivalents=2)

    for _ in range(5):
        called, summary = await _run(tasks, picnic=True)
        assert called == ALL and summary.picnic_waiting is False
        clock.now += 4 * 60

    assert limits.picnic_searches() == 35


async def test_a_run_that_used_the_budget_holds_the_next_runs_back(tasks: FakeTasks, clock: Clock):
    start = clock.now
    tasks.searches["ingredients"] = 30
    assert (await _run(tasks, picnic=True))[0] == ALL
    clock.now = start + 600
    assert (await _run(tasks, picnic=True))[0] == ALL       # 30 inside: let in, and it takes its usual 30

    clock.now = start + 660
    called, summary = await _run(tasks, picnic=True)
    assert called == WITHOUT_PICNIC                         # 60 inside; the rest of the run goes on
    assert set(summary.tasks) == set(WITHOUT_PICNIC) and summary.error is None
    clock.now = start + 1799
    assert (await _run(tasks, picnic=True))[0] == WITHOUT_PICNIC
    clock.now = start + 1800
    assert (await _run(tasks, picnic=True))[0] == ALL       # the first run's 30 have left


async def test_a_run_by_hand_gets_picnic_at_once_and_its_searches_count(tasks: FakeTasks, clock: Clock):
    start = clock.now
    tasks.searches["ingredients"] = 38
    await _run(tasks, picnic=True)
    tasks.searches["ingredients"] = 5

    clock.now = start + 10
    assert (await _run(tasks, picnic=True, by_hand=True))[0] == ALL     # 43 inside now
    clock.now = start + 20
    assert (await _run(tasks, picnic=True))[0] == WITHOUT_PICNIC        # the 38 alone would have let it in
    clock.now = start + 30
    assert (await _run(tasks, picnic=True, by_hand=True))[0] == ALL     # used up: by hand all the same
    clock.now = start + 1800
    assert (await _run(tasks, picnic=True))[0] == ALL                   # 10 left inside


async def test_no_search_goes_beyond_the_ceiling(clock: Clock):
    start = clock.now
    _searches(clock, limits.PICNIC_CEILING - 1)
    picnic = FakePicnic()
    async with TestingSessionLocal() as db:
        search = PicnicSearch(db, picnic, 0, hits=8)
        assert await search("Mehl") == []
        assert (search.available, search.capped) == (True, False)
        assert await search("Zucker") is None
        assert (search.available, search.capped, search.failed) == (False, True, False)
    assert picnic.searches == ["Mehl"]          # the second was never sent, nor counted
    assert limits.picnic_searches() == limits.PICNIC_CEILING

    clock.now = start + limits.PICNIC_WINDOW_S  # all have left the window
    async with TestingSessionLocal() as db:
        assert await PicnicSearch(db, picnic, 0, hits=8)("Zucker") == []


async def test_a_run_by_hand_stops_at_the_ceiling_and_says_the_rest_waits(clock: Clock, monkeypatch):
    """The button again and again on a full backlog: no more than 120 searches in half an hour."""
    async with TestingSessionLocal() as db:
        dish = Dish(name="Eintopf")
        await apply_dish(db, dish, DishIn(name="Eintopf", ingredients=[
            IngredientIn(name=name) for name in ("Linsen", "Lauch", "Sellerie")]))
        db.add(dish)
        db.add(InventoryItem(barcode="EIGEN-0A1B2C3D4E5F", name="Apfelmus", quantity=1,
                             groomed_at=datetime(2026, 12, 1)))
        await db.commit()
    _searches(clock, limits.PICNIC_CEILING - 1)
    picnic = FakePicnic({"Linsen": [{"id": "l1", "name": "Tellerlinsen", "unit_quantity": "500 g"}]})
    ai = FakeAI([{"zuordnungen": [{"schluessel": "linsen", "produkt_id": "l1", "sicher": True,
                                   "packungen": [{"menge": "", "packungen": 1}], "grund": "Passt.",
                                   "neue_suche": ""}]}])

    summary = await runner.run_once(TestingSessionLocal, lambda: picnic, lambda: ai, today=TODAY, by_hand=True)

    assert picnic.searches == ["Linsen"] and limits.picnic_searches() == limits.PICNIC_CEILING
    assert summary.tasks["ingredients"] == TaskResult(done=1, changed=1, waiting=True)
    assert summary.tasks["equivalents"] == TaskResult(waiting=True)
    assert summary.error is None                # nothing went wrong
    assert summary.picnic_waiting is True       # what the page says
    # The loop takes over: held back by its own budget, it comes back when that lets it.
    assert runner._wake.is_set()
    assert runner._next_pause(summary) == limits.PICNIC_WINDOW_S
    async with TestingSessionLocal() as db:
        assert await ingredients.pending_count(db) == 2


async def test_without_picnic_the_budget_holds_nothing_back(tasks: FakeTasks, clock: Clock):
    _searches(clock, limits.PICNIC_BUDGET)

    assert (await _run(tasks))[0] == ALL
    assert tasks.picnic("ingredients") is None


async def test_a_held_back_run_tells_whether_picnic_work_waits(tasks: FakeTasks, clock: Clock, monkeypatch):
    waiting = {"ingredients": 0, "equivalents": 2}
    for module, name in ((ingredients, "ingredients"), (equivalents, "equivalents")):
        async def count(db, name=name):
            return waiting[name]
        monkeypatch.setattr(module, "pending_count", count)

    assert (await _run(tasks, picnic=True))[1].picnic_waiting is False  # not held back
    _searches(clock, limits.PICNIC_BUDGET)
    assert (await _run(tasks, picnic=True))[1].picnic_waiting is True
    waiting["equivalents"] = 0
    assert (await _run(tasks, picnic=True))[1].picnic_waiting is False  # held back, nothing waits


@pytest.mark.parametrize("results, waiting, error, used_up_since, pause", [
    ({}, False, None, None, HOURS_6),                       # nothing left
    ({"entries": MORE}, False, None, None, 600),            # more without Picnic: follow-up
    ({"ingredients": MORE}, False, None, None, 600),        # more Picnic work, budget left: follow-up
    ({"ingredients": MORE}, False, None, 100, 1700),        # the run used the budget: when enough have left
    ({}, True, None, 100, 1700),                            # held back, and work waits
    ({}, True, None, 1500, 600),                            # free again before a follow-up would come
    ({"inventory": MORE}, True, None, 100, 600),            # the sooner of the two
    ({"entries": MORE}, True, BUSY, 100, HOURS_6),          # an error: no early run
])
def test_the_loop_comes_back_when_work_waits(clock: Clock, results, waiting, error, used_up_since, pause):
    if used_up_since is not None:
        _searches(clock, limits.PICNIC_BUDGET, then=used_up_since)
    summary = runner.RunSummary(run_id="r", started_at=datetime(2026, 12, 21, 10), tasks=results,
                                error=error, picnic_waiting=waiting)

    assert runner._next_pause(summary) == pause


#: What the ingredients task takes in one run (its default limit).
INGREDIENTS_LIMIT = 30


async def _an_hour_of_changes(monkeypatch, clock: Clock, *, backlog: int) -> tuple[list[tuple[float, int | None]], int]:
    """A change every two minutes for an hour, then quiet, through the real loop
    and run_once; the first wait that begins after three hours ends it.

    Each change brings three new ingredient names. The ingredients task
    searches each waiting name once, at most INGREDIENTS_LIMIT per run, and
    reports `more` while names are left; `backlog` names wait from the start.
    The clock stands still inside a run. Returns, per run, (seconds since the
    start, searches, or None when held back), and the names still waiting.
    """
    start = clock.now
    changes = [start + 120 * i for i in range(1, 31)]
    state = {"waiting": backlog, "changes": 0}
    runs: list[tuple[float, int | None]] = []

    def advance(to: float) -> None:
        while state["changes"] < len(changes) and changes[state["changes"]] <= to:
            state["waiting"] += 3
            state["changes"] += 1
        clock.now = to

    async def ingredients_run(db, picnic, ai, *, run_id):
        names = min(state["waiting"], INGREDIENTS_LIMIT)
        search = PicnicSearch(db, picnic, 0, hits=1)
        for i in range(names):
            await search(f"Zutat {i}")
        state["waiting"] -= names
        return TaskResult(done=names, changed=names, more=state["waiting"] > 0)

    async def pending_count(db):
        return state["waiting"]

    real_run_once = runner.run_once

    async def run_once(**kwargs):
        summary = await real_run_once(TestingSessionLocal, FakePicnic, lambda: AI, today=TODAY, **kwargs)
        result = summary.tasks.get("ingredients")
        runs.append((clock.now - start, None if result is None else result.done))
        return summary

    async def pause(seconds: float) -> None:
        advance(clock.now + seconds)

    async def woken_within(seconds: float) -> bool:
        if clock.now - start > 3 * 3600:
            raise StopLoop
        upcoming = changes[state["changes"]] if state["changes"] < len(changes) else None
        if upcoming is not None and upcoming - clock.now <= seconds:
            advance(upcoming)
            return True
        advance(clock.now + seconds)
        return False

    monkeypatch.setattr(ingredients, "run", ingredients_run)
    monkeypatch.setattr(ingredients, "pending_count", pending_count)
    monkeypatch.setattr(runner, "run_once", run_once)
    monkeypatch.setattr(runner, "_pause", pause)
    monkeypatch.setattr(runner, "_woken_within", woken_within)

    with pytest.raises(StopLoop):
        await runner.groom_forever()
    return runs, state["waiting"]


def _check_the_budget(runs: list[tuple[float, int | None]]) -> None:
    """Held back exactly while PICNIC_BUDGET searches lie inside the window, and so
    never more than PICNIC_BUDGET - 1 plus one run's searches in any half hour."""
    for i, (when, searched) in enumerate(runs):
        inside = sum(s or 0 for w, s in runs[:i] if when - w < limits.PICNIC_WINDOW_S)
        assert (searched is None) == (inside >= limits.PICNIC_BUDGET), (when, inside)
        window = sum(s or 0 for w, s in runs if 0 <= w - when < limits.PICNIC_WINDOW_S)
        assert window <= limits.PICNIC_BUDGET - 1 + INGREDIENTS_LIMIT


async def test_an_hour_of_changes(tasks: FakeTasks, clock: Clock, monkeypatch):
    runs, left = await _an_hour_of_changes(monkeypatch, clock, backlog=0)

    _check_the_budget(runs)
    assert len(runs) == 32                      # every change got its run, as before
    # Three searches a run until 14 runs made 42; from then on every other run
    # waits, and the next one searches both changes' names.
    assert [when for when, searched in runs if searched is None] == [
        1830, 2070, 2310, 2550, 2790, 3030, 3270, 3510, 3630]
    assert sum(searched or 0 for when, searched in runs if when <= 3630) == 84     # the hour
    assert runs[-2:] == [(4230, 6), (4230 + HOURS_6, 0)]   # back by itself after the last change's run
    assert left == 0


async def test_an_hour_of_changes_after_a_heavy_backlog(tasks: FakeTasks, clock: Clock, monkeypatch):
    runs, left = await _an_hour_of_changes(monkeypatch, clock, backlog=200)

    _check_the_budget(runs)
    assert len(runs) == 37
    # Two runs take their 30 each, then the runs wait until the first 30 have
    # left the window; once the changes stop, the loop comes back by itself
    # when the budget lets it (or after FOLLOWUP_S), until all 290 names are done.
    assert [(when, searched) for when, searched in runs if searched] == [
        (120, 30), (270, 30), (1950, 30), (2070, 30),                   # the hour: 120
        (4230, 30), (4830, 30), (6030, 30), (6630, 30), (7830, 30), (8430, 20)]
    assert left == 0
