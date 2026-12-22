"""The assistant's endpoints: asking, following an answer, tapping its cards."""

import asyncio
import json
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app import main
from app.config import Settings
from app.main import app
from app.models.assistant import (
    AssistantMessage,
    AssistantProposal,
    AssistantThread,
    AssistantTurn,
)
from app.models.inventory import InventoryItem
from app.models.picnic import PicnicProduct
from app.models.tracked_product import TrackedProduct
from app.routers import assistant_threads
from app.services import plan_ops, restock_queue
from app.services.ai_json import get_ai_client
from app.services.assistant import cart_fill, hub as hub_module, loop, proposals
from app.services.assistant.hub import hub
from app.services.assistant.limits import THREAD_MAX_TOKENS, THREAD_WARN_TOKENS
from app.services.assistant.picnic_reads import get_assistant_picnic
from app.services.assistant.query import get_readonly_engine
from tests.assistant_fakes import (
    NOW,
    FakeResponse,
    FakeStreamingAI,
    assistant_env,  # noqa: F401
    text,
    thinking,
    tool_use,
)

API = "/api/assistant"
CART = {"title": "Bestellung", "lines": [{"picnic_id": "s1", "count": 2, "reason": "fast leer"},
                                         {"picnic_id": "s2", "count": 1, "reason": "leer"}]}


@pytest_asyncio.fixture(autouse=True)
async def env(assistant_env):  # noqa: F811
    """The app with this Picnic and this database, and a Claude that says nothing (see claude)."""
    swapped = {get_assistant_picnic: lambda: assistant_env.picnic,
               get_readonly_engine: lambda: assistant_env.readonly,
               get_ai_client: lambda: FakeStreamingAI([])}
    app.dependency_overrides |= swapped
    yield assistant_env
    await hub.close()
    await cart_fill.stop_fills()
    for each in swapped:
        app.dependency_overrides.pop(each)


def claude(*responses) -> FakeStreamingAI:
    ai = FakeStreamingAI(list(responses))
    app.dependency_overrides[get_ai_client] = lambda: ai
    return ai


def answer(t: str = "Ja, zwei Packungen.", **how) -> FakeResponse:
    return FakeResponse([text(t)], **how)


def calls(*uses: dict) -> FakeResponse:
    return FakeResponse(list(uses), "tool_use")


def propose(name: str = "propose_cart", **given) -> FakeResponse:
    return calls(tool_use("p", name, given or CART))


async def new_thread(client) -> int:
    response = await client.post(f"{API}/threads")
    assert response.status_code == 201
    return response.json()["id"]


async def ask(client, thread_id: int, question: str = "Haben wir noch Reis?", **how):
    return await client.post(f"{API}/threads/{thread_id}/messages", json={"text": question}, **how)


async def asked(client, *responses, thread_id: int | None = None) -> tuple[int, int]:
    """Ask and wait for the end of the answer; the ids of thread and turn."""
    claude(*responses)
    thread_id = thread_id or await new_thread(client)
    response = await ask(client, thread_id)
    assert response.status_code == 202, response.text
    turn_id = response.json()["turn_id"]
    async with asyncio.timeout(10):
        await hub.wait(turn_id)
    return thread_id, turn_id


async def add(env, *rows) -> None:
    async with env.sessions() as db:
        db.add_all(rows)
        await db.commit()


async def products(env) -> None:
    await add(env, PicnicProduct(picnic_id="s1", name="Milch", last_price_cents=109),
              PicnicProduct(picnic_id="s2", name="Tofu", last_price_cents=199))


async def change(env, model, id: int, **values) -> None:
    async with env.sessions() as db:
        row = await db.get_one(model, id)
        for name, value in values.items():
            setattr(row, name, value)
        await db.commit()


async def items(client, thread_id: int, type: str) -> list[dict]:
    thread = (await client.get(f"{API}/threads/{thread_id}")).json()
    return [item for item in thread["items"] if item["type"] == type]


async def cards(client, thread_id: int) -> list[dict]:
    return [item["card"] for item in await items(client, thread_id, "proposal")]


async def job_done() -> None:
    async with asyncio.timeout(10):
        await asyncio.gather(*cart_fill.running_fills.values())


def error(response) -> tuple[int, str]:
    detail = response.json()["detail"]
    assert set(detail) == {"error"}
    return response.status_code, detail["error"]


def parsed(stream: str) -> list[tuple[int, str, dict]]:
    """The events of a text/event-stream, as EventSource reads them."""
    assert stream == "" or stream.endswith("\n\n")
    events = []
    for block in stream.split("\n\n")[:-1]:
        fields = dict(line.split(": ", 1) for line in block.split("\n") if not line.startswith(":"))
        if fields:
            assert list(fields) == ["id", "event", "data"]
            events.append((int(fields["id"]), fields["event"], json.loads(fields["data"])))
    return events


class Page:
    """A page that follows a turn: a request to the app whose answer can be read while it
    is written, and which can go away. (The client of httpx only hands out a finished one.)"""

    def __init__(self, turn_id: int, *, after: str = "", last: str | None = None) -> None:
        self.status, self.headers = 0, {}
        self.body = ""
        self.news = asyncio.Event()
        self.gone = asyncio.Event()
        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
            "method": "GET", "scheme": "http", "path": f"{API}/turns/{turn_id}/events",
            "raw_path": b"", "root_path": "", "query_string": after.encode(), "client": ("test", 1),
            "server": ("test", 80), "headers": [] if last is None else [(b"last-event-id", last.encode())],
        }
        self.request = asyncio.create_task(app(scope, self._receive, self._send))

    async def _receive(self) -> dict:
        await self.gone.wait()
        return {"type": "http.disconnect"}

    async def _send(self, message: dict) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
            self.headers = {name.decode(): value.decode() for name, value in message["headers"]}
        else:
            self.body += message.get("body", b"").decode()
        self.news.set()

    @property
    def events(self) -> list[tuple[int, str, dict]]:
        return parsed(self.body)

    async def until(self, seen) -> None:
        async with asyncio.timeout(10):
            while not seen(self):
                self.news.clear()
                await self.news.wait()

    async def end(self) -> list[tuple[int, str, dict]]:
        async with asyncio.timeout(10):
            await self.request
        return self.events


# --- Status ---


async def test_status_says_when_the_key_is_missing(client):
    ai = claude()
    ai.api_key = None
    app.dependency_overrides[get_assistant_picnic] = lambda: None
    response = await client.get(f"{API}/status")
    assert response.status_code == 200 and response.json() == {
        "available": False, "picnic": False,
        "reason": "Der Assistent braucht einen Anthropic-API-Schlüssel. Bitte in den Add-on-Optionen eintragen.",
    }


async def test_status_is_available_with_a_key(client):
    claude()
    assert (await client.get(f"{API}/status")).json() == {"available": True, "reason": None, "picnic": True}


# --- Asking ---


async def test_ask_runs_a_turn_and_the_thread_shows_question_and_answer(client):
    thread_id, turn_id = await asked(
        client, calls(thinking("Ich sehe nach."), tool_use("a", "get_cart", {})), answer())

    thread = (await client.get(f"{API}/threads/{thread_id}")).json()

    assert {key: thread[key] for key in thread if key != "items"} == {
        "id": thread_id, "title": "Haben wir noch Reis?", "running_turn_id": None, "long": False,
        "closed": False}
    cost = thread["items"][0]["cost_usd_micros"]
    about = {"turn_id": turn_id, "status": "done", "cost_usd_micros": cost}
    assert cost > 0 and thread["items"] == [
        {**about, "type": "question", "text": "Haben wir noch Reis?", "author": ""},
        {**about, "type": "tools", "labels": ["Warenkorb"]},
        {**about, "type": "notes", "notes": ["Ich sehe nach."]},
        {**about, "type": "answer", "text": "Ja, zwei Packungen."},
    ]


async def test_a_question_is_trimmed(client):
    thread_id = await new_thread(client)
    ai = claude(answer())
    response = await ask(client, thread_id, "  \n Haben wir Reis? \n")
    await hub.wait(response.json()["turn_id"])
    assert (await items(client, thread_id, "question"))[0]["text"] == "Haben wir Reis?"
    assert ai.requests[0]["messages"][0]["content"][-1]["text"] == "Haben wir Reis?"


@pytest.mark.parametrize("question, sentence", [
    ("", "Bitte eine Frage eingeben."),
    (" \n\t ", "Bitte eine Frage eingeben."),
    ("\0", "Bitte eine Frage eingeben."),       # blank once the database can take it
    ("x" * 4001, "Die Frage ist zu lang (höchstens 4000 Zeichen)."),
])
async def test_a_question_that_is_none_is_refused(client, question, sentence):
    thread_id = await new_thread(client)
    claude()
    assert error(await ask(client, thread_id, question)) == (422, sentence)
    assert await items(client, thread_id, "question") == [] and hub.running_count() == 0
    # Nothing is left behind that would stop the next one.
    await asked(client, answer(), thread_id=thread_id)


async def test_a_question_of_4000_characters_is_taken(client):
    thread_id = await new_thread(client)
    claude(answer())
    assert (await ask(client, thread_id, " " + "ä" * 4000 + " ")).status_code == 202


async def test_what_does_not_exist_is_not_found(client):
    claude()
    gone = (404, "Dieses Gespräch gibt es nicht mehr.")
    assert error(await ask(client, 99)) == gone
    assert error(await client.get(f"{API}/threads/99")) == gone
    assert error(await client.delete(f"{API}/threads/99")) == gone
    assert error(await client.get(f"{API}/turns/99/events")) == (404, "Diese Antwort gibt es nicht mehr.")


async def test_second_question_in_a_running_thread_conflicts(client):
    go, thread_id = asyncio.Event(), await new_thread(client)
    claude(answer(hold=go), answer())
    turn_id = (await ask(client, thread_id)).json()["turn_id"]
    assert (await client.get(f"{API}/threads/{thread_id}")).json()["running_turn_id"] == turn_id
    assert error(await ask(client, thread_id, "Und Nudeln?")) == (409, "Hier wird gerade noch geantwortet.")
    go.set()
    await hub.wait(turn_id)
    assert (await ask(client, thread_id, "Und Nudeln?")).status_code == 202


async def test_a_third_running_turn_is_refused(client):
    go = asyncio.Event()
    claude(*(answer(hold=go) for _ in range(3)))
    threads = [await new_thread(client) for _ in range(3)]
    first = await ask(client, threads[0])
    assert (await ask(client, threads[1])).status_code == 202
    busy = (429, "Der Assistent beantwortet gerade schon zwei Fragen. Bitte kurz warten.")
    assert error(await ask(client, threads[2])) == busy
    assert await items(client, threads[2], "question") == []
    await client.post(f"{API}/turns/{first.json()['turn_id']}/stop")
    assert (await ask(client, threads[2])).status_code == 202


@pytest.fixture
def slow_questions(monkeypatch):
    """Every question takes its time to be written, so that others come meanwhile."""
    add_question = loop.add_question

    async def slow(db, **question):
        turn = await add_question(db, **question)
        await asyncio.sleep(0.02)
        return turn
    monkeypatch.setattr(assistant_threads, "add_question", slow)


async def test_of_two_questions_at_once_one_is_asked(client, slow_questions):
    """A double tap, or two phones."""
    thread_id, ai = await new_thread(client), claude(*(answer(hold=asyncio.Event()) for _ in range(2)))
    both = await asyncio.gather(ask(client, thread_id, "Eins"), ask(client, thread_id, "Zwei"))
    assert sorted(response.status_code for response in both) == [202, 409]
    assert len(await items(client, thread_id, "question")) == 1 and len(ai.requests) <= 1


async def test_of_three_questions_at_once_two_are_asked(client, slow_questions):
    claude(*(answer(hold=asyncio.Event()) for _ in range(3)))
    threads = [await new_thread(client) for _ in range(3)]
    three = await asyncio.gather(*(ask(client, thread_id) for thread_id in threads))
    assert sorted(response.status_code for response in three) == [202, 202, 429]
    assert hub.running_count() == 2


async def test_closed_thread_refuses_new_questions(client, env):
    thread_id, _ = await asked(client, answer())
    for tokens, long, closed in ((THREAD_WARN_TOKENS - 1, False, False), (THREAD_WARN_TOKENS, True, False),
                                 (THREAD_MAX_TOKENS - 1, True, False), (THREAD_MAX_TOKENS, True, True)):
        await change(env, AssistantThread, thread_id, last_input_tokens=tokens)
        thread = (await client.get(f"{API}/threads/{thread_id}")).json()
        assert (thread["long"], thread["closed"]) == (long, closed)
    claude()
    assert error(await ask(client, thread_id)) == (
        409, "Dieses Gespräch ist lang. Bitte ein neues beginnen.")
    assert len(await items(client, thread_id, "question")) == 1


async def test_without_key_asking_says_so(client):
    thread_id = await new_thread(client)
    claude().api_key = None
    assert error(await ask(client, thread_id)) == (
        503, "Kein Anthropic-API-Schlüssel hinterlegt. Bitte in den Add-on-Optionen eintragen.")
    assert await items(client, thread_id, "question") == []


@pytest.mark.parametrize("sent, author", [
    ("Sam".encode(), "Sam"),
    ("Jörg Müller".encode(), "Jörg Müller"),            # as Home Assistant sends it
    ("Jörg".encode("latin-1"), "Jörg"),                 # as HTTP would have it
    ("  Anna \t \x1b[31m\x7f‮Lena​ ".encode(), "Anna [31mLena"),
    (("Ä" * 59 + " Bcd").encode(), "Ä" * 59),
    (b"\xc2\x85\x01", ""),
])
async def test_author_comes_from_the_ingress_header(client, sent, author):
    thread_id = await new_thread(client)
    claude(answer())
    response = await ask(client, thread_id, headers={b"X-Remote-User-Display-Name": sent})
    assert response.status_code == 202
    assert (await items(client, thread_id, "question"))[0]["author"] == author


# --- The conversations ---


async def test_threads_are_listed_newest_first(client, env):
    await products(env)
    old, _ = await asked(client, propose(), answer())
    empty = await new_thread(client)
    claude(answer(hold=asyncio.Event()))
    running = await new_thread(client)
    await ask(client, running, "Was gibt es heute?")
    for minute, thread_id in enumerate((old, running, empty)):
        await change(env, AssistantThread, thread_id, updated_at=NOW + timedelta(minutes=minute))

    assert (await client.get(f"{API}/threads")).json() == [
        {"id": empty, "title": "", "updated_at": "2026-12-21T17:06:00Z", "running": False,
         "pending_proposals": 0},
        {"id": running, "title": "Was gibt es heute?", "updated_at": "2026-12-21T17:05:00Z",
         "running": True, "pending_proposals": 0},
        {"id": old, "title": "Haben wir noch Reis?", "updated_at": "2026-12-21T17:04:00Z",
         "running": False, "pending_proposals": 1},
    ]


async def test_a_card_whose_time_is_over_is_expired(client, env):
    await products(env)
    thread_id, _ = await asked(client, propose(), answer())
    await change(env, AssistantProposal, 1, expires_at=NOW - timedelta(days=9))
    assert (await client.get(f"{API}/threads")).json()[0]["pending_proposals"] == 0
    [card] = await cards(client, thread_id)
    assert (card["status"], card["result"]) == ("expired", None)
    async with env.sessions() as db:
        assert (await db.get(AssistantProposal, 1)).decided_at is None
    response = await client.post(f"{API}/proposals/1/apply")
    assert response.status_code == 410 and response.json()["detail"] == {
        "error": "Abgelaufen — frag einfach noch einmal.", "card": card}


async def test_reading_a_thread_ends_what_nobody_works_on(client, env):
    """The last run of the add-on left it so."""
    await products(env)
    thread_id, _ = await asked(client, propose(), answer())
    await change(env, AssistantProposal, 1, status="running", decided_at=NOW)
    await add(env, AssistantTurn(thread_id=thread_id, question="Und?", status="running"))

    thread = (await client.get(f"{API}/threads/{thread_id}")).json()

    assert thread["running_turn_id"] is None
    [card] = [item["card"] for item in thread["items"] if item["type"] == "proposal"]
    assert (card["status"], card["result"]["summary"]) == ("failed", "Unterbrochen — schau in den Korb")
    assert [item["text"] for item in thread["items"] if item["type"] == "error"] == [
        "Unterbrochen, weil das Add-on neu gestartet wurde."]


async def test_delete_is_refused_while_a_turn_runs(client):
    go, thread_id = asyncio.Event(), await new_thread(client)
    claude(answer(hold=go))
    turn_id = (await ask(client, thread_id)).json()["turn_id"]
    assert error(await client.delete(f"{API}/threads/{thread_id}")) == (409, "Hier läuft gerade noch etwas.")
    go.set()
    await hub.wait(turn_id)
    assert (await client.delete(f"{API}/threads/{thread_id}")).status_code == 204


async def test_delete_is_refused_while_a_cart_fill_runs(client, env, monkeypatch):
    await products(env)
    thread_id, _ = await asked(client, propose(), answer())
    go, add_product = asyncio.Event(), env.shop.add_product

    async def slow(picnic_id, count=1):
        await go.wait()
        return await add_product(picnic_id, count)
    monkeypatch.setattr(env.shop, "add_product", slow)
    assert (await client.post(f"{API}/proposals/1/apply")).json()["status"] == "running"
    assert error(await client.delete(f"{API}/threads/{thread_id}")) == (409, "Hier läuft gerade noch etwas.")
    go.set()
    await job_done()
    assert (await client.delete(f"{API}/threads/{thread_id}")).status_code == 204


async def test_delete_removes_the_thread(client, env):
    await products(env)
    other, _ = await asked(client, answer())
    thread_id, turn_id = await asked(client, propose(), answer())
    response = await client.delete(f"{API}/threads/{thread_id}")
    assert (response.status_code, response.content) == (204, b"")
    assert [thread["id"] for thread in (await client.get(f"{API}/threads")).json()] == [other]
    assert (await client.get(f"{API}/threads/{thread_id}")).status_code == 404
    async with env.sessions() as db:
        for model in (AssistantTurn, AssistantMessage, AssistantProposal):
            assert await db.scalar(
                select(func.count()).select_from(model).where(model.thread_id == thread_id)) == 0
    response = await client.post(f"{API}/proposals/1/apply")
    assert response.status_code == 410 and response.json()["detail"] == {
        "error": "Diese Karte gibt es nicht mehr.", "card": None}


# --- The event stream ---


async def test_events_replay_after_last_event_id_and_end_with_done(client):
    _, turn_id = await asked(client, calls(tool_use("a", "get_cart", {})), answer())

    response = await client.get(f"{API}/turns/{turn_id}/events", headers={"Last-Event-ID": "2"})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"
    events = parsed(response.text)
    assert events[0] == (3, "tool", {"name": "get_cart", "label": "Warenkorb", "phase": "end"})
    assert [number for number, _, _ in events] == list(range(3, 3 + len(events)))
    assert events[-1][1] == "done" and events[-1][2]["status"] == "done"


@pytest.mark.parametrize("after, last, first", [
    ("", None, 1), ("after=2", None, 3), ("after=2", "4", 5),   # the header is what came last
    ("after=x", None, 1), ("after=2", "", 3), ("", "abc", 1), ("", "-3", 1), ("", "9" * 40, 1), ("", "²", 1),
])
async def test_where_a_page_goes_on(client, after, last, first):
    _, turn_id = await asked(client, calls(tool_use("a", "get_cart", {})), answer())
    events = await Page(turn_id, after=after, last=last).end()
    assert events[0][0] == first and events[-1][1] == "done"


async def test_a_page_gets_the_events_as_they_happen(client):
    go, thread_id = asyncio.Event(), await new_thread(client)
    claude(answer("Zwei Packungen.", hold=go))
    page = Page((await ask(client, thread_id)).json()["turn_id"])
    await page.until(lambda page: len(page.events) == 2)
    assert "".join(data["text"] for _, _, data in page.events) == "Zwei Packungen."
    assert not page.request.done()
    go.set()
    assert [kind for _, kind, _ in await page.end()] == ["text", "text", "done"]


async def test_pages_come_and_go_and_miss_nothing(client):
    """The phone is locked, the network changes, two people look on."""
    go, thread_id = asyncio.Event(), await new_thread(client)
    claude(calls(text("Moment."), tool_use("a", "get_cart", {})), answer("Zwei Packungen.", hold=go))
    turn_id = (await ask(client, thread_id)).json()["turn_id"]
    stays, leaves = Page(turn_id), Page(turn_id)
    await leaves.until(lambda page: len(page.events) >= 3)
    leaves.gone.set()
    seen = await leaves.end()
    assert hub.running_in_thread(thread_id) == turn_id      # the answer goes on without it
    back = Page(turn_id, last=str(seen[-1][0]))
    go.set()
    whole = await stays.end()
    assert whole[-1][1] == "done" and seen + await back.end() == whole
    for place in range(len(whole)):                         # wherever it broke off
        assert await Page(turn_id, last=str(place)).end() == whole[place:]


async def test_nothing_keeps_running_for_a_page_that_went_away(client, monkeypatch):
    left, subscribe = [], hub.subscribe

    async def watched(*args, **how):
        try:
            async for event in subscribe(*args, **how):
                yield event
        finally:
            left.append(True)
    monkeypatch.setattr(hub, "subscribe", watched)
    thread_id = await new_thread(client)
    claude(answer(hold=asyncio.Event()))
    turn_id = (await ask(client, thread_id)).json()["turn_id"]
    before = asyncio.all_tasks()
    page = Page(turn_id)
    await page.until(lambda page: len(page.events) == 2)
    page.gone.set()
    await page.end()
    await asyncio.sleep(0)
    assert left == [True] and asyncio.all_tasks() <= before


async def test_a_quiet_stream_is_kept_open_with_pings(client, monkeypatch):
    assert assistant_threads.PING_S == 15
    monkeypatch.setattr(assistant_threads, "PING_S", 0.01)
    go, thread_id = asyncio.Event(), await new_thread(client)
    claude(answer(hold=go))
    page = Page((await ask(client, thread_id)).json()["turn_id"])
    await page.until(lambda page: page.body.count(": ping\n\n") >= 3)
    go.set()
    assert [number for number, _, _ in await page.end()] == [1, 2, 3]


@pytest.mark.parametrize("last", [None, "17"])
async def test_a_turn_the_hub_has_forgotten_ends_at_once(client, env, last):
    """It ended long ago, or before the add-on was started again."""
    _, turn_id = await asked(client, answer())
    cost = (await env.turn(turn_id)).cost_usd_micros
    hub.reset()
    assert await Page(turn_id, last=last).end() == [
        (int(last or 0) + 1, "done", {"status": "done", "cost_usd_micros": cost})]


async def test_a_turn_cut_off_by_a_restart_ends_as_failed(client, env):
    thread_id = await new_thread(client)
    await add(env, AssistantTurn(thread_id=thread_id, question="Und?", status="running"))
    assert await Page(1).end() == [(1, "done", {"status": "failed", "cost_usd_micros": 0})]
    assert (await env.turn(1)).error == "Unterbrochen, weil das Add-on neu gestartet wurde."


async def test_a_page_that_has_seen_the_end_is_told_again(client):
    _, turn_id = await asked(client, answer())
    [*_, (last, _, ended)] = await Page(turn_id).end()
    assert await Page(turn_id, last=str(last)).end() == [(last + 1, "done", ended)]


async def test_an_answer_with_the_id_of_a_deleted_one_is_not_the_old_one(client):
    """SQLite gives the ids of deleted rows again."""
    thread_id, turn_id = await asked(client, answer("Ja, zwei Packungen."))
    await client.delete(f"{API}/threads/{thread_id}")
    _, again = await asked(client, answer("Nein, keine mehr."))
    assert again == turn_id
    events = await Page(again).end()
    assert "".join(data["text"] for _, kind, data in events if kind == "text") == "Nein, keine mehr."


async def test_a_page_that_follows_a_deleted_answer_is_let_go(client):
    thread_id, turn_id = await asked(client, answer())
    last = len(await Page(turn_id).end())
    assert (await client.delete(f"{API}/threads/{thread_id}")).status_code == 204
    assert await Page(turn_id, last=str(last)).end() == [
        (last + 1, "done", {"status": "failed", "cost_usd_micros": 0})]


async def test_a_page_that_was_told_to_wait_hears_of_the_end_after_the_hub_forgot(client, monkeypatch):
    monkeypatch.setattr(hub_module, "HUB_KEEP_S", 0)
    go, thread_id = asyncio.Event(), await new_thread(client)
    claude(answer(hold=go))
    page = Page((await ask(client, thread_id)).json()["turn_id"])
    await page.until(lambda page: page.events)
    go.set()
    assert (await page.end())[-1][1] == "done"


# --- Stop ---


async def test_stop_ends_a_running_turn(client):
    thread_id = await new_thread(client)
    claude(answer("Ich rechne noch", hold=asyncio.Event()))
    turn_id = (await ask(client, thread_id)).json()["turn_id"]
    page = Page(turn_id)
    await page.until(lambda page: len(page.events) == 2)

    response = await client.post(f"{API}/turns/{turn_id}/stop")

    assert (response.status_code, response.json()) == (200, {"stopped": True})
    thread = (await client.get(f"{API}/threads/{thread_id}")).json()
    assert thread["running_turn_id"] is None and thread["items"][-1] == {
        "type": "partial", "text": "Ich rechne noch", "turn_id": turn_id, "status": "stopped",
        "cost_usd_micros": 0}
    assert (await page.end())[-1][1:] == ("done", {"status": "stopped", "cost_usd_micros": 0})
    for ended in (turn_id, 99):
        response = await client.post(f"{API}/turns/{ended}/stop")
        assert (response.status_code, response.json()) == (200, {"stopped": False})


async def test_stop_answers_when_the_answer_has_tidied_up(client):
    """So that the page can ask the next question at once."""
    async def turn():
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.05)
    hub.start(7, 1, turn())
    assert (await client.post(f"{API}/turns/7/stop")).json() == {"stopped": True}
    assert hub.running_count() == 0


# --- Cards ---


async def test_the_page_gets_the_card_and_a_tap_fills_the_cart(client, env):
    await products(env)
    thread_id, turn_id = await asked(client, propose(), answer())
    [card] = await cards(client, thread_id)
    assert [data for _, kind, data in await Page(turn_id).end() if kind == "proposal"] == [card]
    assert (card["id"], card["kind"], card["status"], card["button"]) == (
        1, "cart", "pending", "In den Warenkorb")

    response = await client.post(f"{API}/proposals/1/apply")

    assert response.status_code == 200 and response.json() == {**card, "status": "running"}
    await job_done()
    [card] = await cards(client, thread_id)
    assert card["status"] == "done" and all(line["ok"] for line in card["result"]["lines"])


async def test_two_taps_on_one_card_add_once(client, env):
    await products(env)
    thread_id, _ = await asked(client, propose(), answer())
    both = await asyncio.gather(*(client.post(f"{API}/proposals/1/apply") for _ in range(2)))
    assert sorted(response.status_code for response in both) == [200, 409]
    [late] = [response.json()["detail"] for response in both if response.status_code == 409]
    assert late["error"] == "Schon erledigt." and late["card"]["status"] in ("running", "done")
    await job_done()
    assert sorted(env.shop.added_products) == [("s1", 2), ("s2", 1)]
    response = await client.post(f"{API}/proposals/1/dismiss")
    assert response.status_code == 409 and response.json()["detail"] == {
        "error": "Schon erledigt.", "card": (await cards(client, thread_id))[0]}
    assert response.json()["detail"]["card"]["status"] == "done"


@pytest.mark.parametrize("first", ["apply", "delete"])
async def test_a_tap_and_a_delete_at_once(client, env, first):
    """Never a cart that is filled from a card nobody can see any more."""
    await products(env)
    thread_id, _ = await asked(client, propose(), answer())
    both = [client.post(f"{API}/proposals/1/apply"), client.delete(f"{API}/threads/{thread_id}")]
    if first == "delete":
        both.reverse()
    ended = [response.status_code for response in await asyncio.gather(*both)]
    await job_done()
    assert (sorted(ended), env.shop.added_products) in (
        ([200, 409], [("s1", 2), ("s2", 1)]), ([204, 410], []))


async def test_a_page_from_elsewhere_cannot_tap_a_card(client, env):
    await products(env)
    thread_id, _ = await asked(client, propose(), answer())
    foreign = {"Origin": "https://boese.example"}
    for path in ("proposals/1/apply", "proposals/1/dismiss", f"threads/{thread_id}/messages"):
        assert error(await client.post(f"{API}/{path}", headers=foreign)) == (
            403, "Von einer fremden Seite aus lässt sich hier nichts ändern.")
    assert (await cards(client, thread_id))[0]["status"] == "pending"
    assert env.shop.added_products == [] and cart_fill.running_fills == {}
    own = {"Origin": "http://test"}
    assert (await client.post(f"{API}/proposals/1/apply", headers=own)).status_code == 200


async def test_dismissing_a_card(client, env):
    await products(env)
    thread_id, _ = await asked(client, propose(), answer())
    response = await client.post(f"{API}/proposals/1/dismiss")
    assert (response.status_code, response.json()["status"]) == (200, "dismissed")
    assert [response.json()] == await cards(client, thread_id)
    response = await client.post(f"{API}/proposals/1/apply")
    assert (response.status_code, response.json()["detail"]["card"]["status"]) == (409, "dismissed")
    assert (await client.post(f"{API}/proposals/99/dismiss")).status_code == 410
    assert env.shop.added_products == []


async def test_a_card_that_still_waits_says_so_in_the_conflict(client, env, monkeypatch):
    """Somebody else is just changing the same rows: the page can offer the tap again."""
    await products(env)
    await asked(client, propose(), answer())

    async def locked(db, proposal_id):
        raise proposals.ProposalConflict("Daran ändert sich gerade etwas. Tipp gleich noch einmal.")
    monkeypatch.setattr(proposals, "_claim", locked)
    detail = (await client.post(f"{API}/proposals/1/apply")).json()["detail"]
    assert detail["error"].startswith("Daran ändert sich") and detail["card"]["status"] == "pending"


@pytest.fixture
def restock(page_queue, env, monkeypatch):
    """The restock queue of the page, without its waits, on the cart of `env.shop`."""
    monkeypatch.setattr(proposals, "get_assistant_picnic", lambda: env.picnic)
    for wait in ("RESTOCK_SETTLE_S", "RESTOCK_PAUSE_S", "RESTOCK_BUSY_PAUSE_S"):
        monkeypatch.setattr(restock_queue, wait, 0)
    monkeypatch.setattr(page_queue, "_picnic_factory", lambda: env.shop)
    plan_ops.forget_live_cart()
    yield page_queue
    plan_ops.forget_live_cart()


@pytest.mark.parametrize("tool, given", [
    ("propose_stock_change", {"summary": "Milch ist leer", "changes": [
        {"barcode": "401", "new_quantity": 0, "reason": "leer"}]}),
    ("propose_restock_rule", {"barcode": "401", "min_quantity": 4, "target_quantity": 5, "reason": "oft leer"}),
])
async def test_after_a_stock_or_rule_card_everybody_reads_the_cart_anew(client, env, restock, tool, given):
    """As after the same change on the page: planner, ass3 and the assistant."""
    await add(env, InventoryItem(barcode="401", name="Milch", quantity=3),
              TrackedProduct(barcode="401", picnic_id="s1", name="Milch", min_quantity=2, target_quantity=4))

    async def in_cart() -> dict[str, int]:
        async with env.sessions() as db:
            return (await plan_ops.cart_and_orders(db, env.shop, enabled=True))[0]
    await asked(client, calls(tool_use("p", tool, given)), answer())
    assert await in_cart() == {} and plan_ops.live_cart_fresh()

    response = await client.post(f"{API}/proposals/1/apply")

    assert (response.status_code, response.json()["status"]) == (200, "done"), response.text
    await restock.idle()
    [(picnic_id, packs)] = env.shop.added_products
    assert picnic_id == "s1" and packs > 0
    assert not plan_ops.live_cart_fresh()
    assert await in_cart() == {"s1": packs}


async def test_whole_flow_never_orders(client, env):
    await products(env)
    thread_id, _ = await asked(
        client, calls(tool_use("a", "get_cart", {})), propose(), answer("Die Karte liegt bereit."))
    assert env.shop.added_products == []        # nothing before the tap
    assert (await client.post(f"{API}/proposals/1/apply")).status_code == 200
    await job_done()
    assert (await cards(client, thread_id))[0]["status"] == "done"
    assert sorted(env.shop.added_products) == [("s1", 2), ("s2", 1)]
    assert env.shop.set_slot_calls == env.shop.checkout_start_calls == env.shop.initiate_payment_calls == []


# --- The add-on around it ---


async def test_the_addon_ends_turns_at_its_start_and_at_its_shutdown(client, env, monkeypatch):
    settings = Settings(database_url="postgresql+asyncpg://unused/unused", groomer_enabled=False)
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    thread_id = await new_thread(client)
    await add(env, AssistantTurn(thread_id=thread_id, question="Und?", status="running"))
    async with main.lifespan(app):
        async with asyncio.timeout(5):
            while (await env.turn(1)).status == "running":
                await asyncio.sleep(0.005)
        claude(answer(hold=asyncio.Event()))
        turn_id = (await ask(client, thread_id)).json()["turn_id"]
    assert hub.running_count() == 0
    turn = await env.turn(turn_id)
    assert (turn.status, turn.error) == ("failed", "Unterbrochen, weil das Add-on neu gestartet wurde.")


async def test_old_chat_endpoints_are_gone(client):
    # 405 where the built page is there: its catch-all route takes every GET.
    assert (await client.post(f"{API}/chat", json={"message": "Hallo"})).status_code in (404, 405)
    assert not [path for path in app.openapi()["paths"] if path.startswith(f"{API}/chat")]


async def test_recipes_and_recipe_image_stay(client):
    paths = app.openapi()["paths"]
    # Not by GET: a call costs money, and a page of another address can send one.
    assert list(paths[f"{API}/recipes"]) == ["post"] and "post" in paths[f"{API}/recipe-image"]
    assert (await client.post(f"{API}/recipes", json={})).status_code == 400  # nothing in stock
    response = await client.post(f"{API}/recipe-image", json={"name": "Suppe", "generate_image": False})
    assert (response.status_code, response.json()) == (200, {"image_url": None})
