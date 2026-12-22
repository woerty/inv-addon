"""One answer of the assistant: rounds, tools, limits, how it ends, and what is kept of it."""

import asyncio
import json
import re
from datetime import datetime, timedelta

import anthropic
import httpx2
import pytest
from sqlalchemy import select, text as sql
from sqlalchemy.exc import InterfaceError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import Base
from app.models.assistant import AssistantProposal, AssistantTurn
from app.models.inventory import InventoryItem, StorageLocation
from app.models.person import Person
from app.models.picnic import PicnicProduct
from app.models.views import schema_text
from app.services.ai_json import to_ai_error
from app.services.assistant import cart_fill, hub as hub_module, loop, proposals, tools
from app.services.assistant.context import ToolError
from app.services.assistant.hub import TurnHub, hub
from app.services.assistant.limits import (
    HARD_LIMIT_S,
    MAX_ROUNDS,
    MAX_SELECTS_PER_TURN,
    OUTPUT_BUDGET,
    PRICE_CACHE_READ,
    PRICE_CACHE_WRITE_1H,
    PRICE_CACHE_WRITE_5M,
    PRICE_INPUT,
    PRICE_OUTPUT,
    SOFT_LIMIT_S,
)
from app.services.assistant.prompt import SYSTEM_PROMPT, context_text
from app.services.assistant.transcript import (
    append_message,
    apply_fallback_rules,
    display_items,
    load_transcript,
)
from tests.assistant_fakes import (
    MODEL,
    NOW,
    FakeResponse,
    FakeStreamingAI,
    assistant_env,  # noqa: F401
    fallback,
    status_error,
    text,
    thinking,
    tool_use,
)
from tests.conftest import TestingSessionLocal

BUSY = "Claude ist gerade ausgelastet. Bitte gleich noch einmal versuchen."
NO_ANSWER = "Claude hat keine Antwort geliefert. Bitte noch einmal versuchen."
UNEXPECTED = "Unerwarteter Fehler; Einzelheiten stehen im Protokoll des Add-ons."
LAST_TOOLS = ("Es bleibt noch eine Runde mit Werkzeugen: Lege jetzt die Karte vor, falls eine nötig ist.")
LIMIT = "Grenze erreicht: Bitte antworte jetzt mit dem, was du hast."
CUT_SHORT = ("Die letzte Antwort wurde abgebrochen. Was dort über Grenzen und Runden stand, "
             "gilt nicht mehr.")
INTERRUPTED = "This part of the response was interrupted before it finished."

SELECT = {"sql": "SELECT count(*) FROM v_persons", "purpose": "zählen"}


def answer(t: str = "Ja, zwei Packungen.", **how) -> FakeResponse:
    return FakeResponse([text(t)], **how)


def calls(*uses: dict, **how) -> FakeResponse:
    return FakeResponse(list(uses), "tool_use", **how)


def results(message: dict) -> list[dict]:
    return [block for block in message["content"] if block["type"] == "tool_result"]


def said(events: list[tuple[int, str, dict]]) -> str:
    """The text of the answer as a page has it in the end: `text` adds, `reset` replaces."""
    live = ""
    for _, kind, data in events:
        if kind in ("text", "reset"):
            live = data["text"] if kind == "reset" else live + data["text"]
    return live


def assert_sendable(messages: list[dict]) -> None:
    """What the API demands: roles take turns, a user has the last word, no text is
    blank, and every tool_use is answered at the top of the very next message."""
    assert [m["role"] for m in messages] == ["user", "assistant"] * (len(messages) // 2) + ["user"]
    assert all(m["content"] for m in messages)
    assert all(block["text"].strip() for m in messages for block in m["content"] if block["type"] == "text")
    for asked, answered in zip(messages[1::2], messages[2::2]):
        ids = [block["id"] for block in asked["content"] if block["type"] == "tool_use"]
        assert [block.get("tool_use_id") for block in answered["content"][:len(ids)]] == ids
        assert len(results(answered)) == len(ids)


async def transcript(env, thread_id: int) -> list[dict]:
    async with env.sessions() as db:
        return await load_transcript(db, thread_id)


async def shown(env, thread_id: int) -> list[dict]:
    async with env.sessions() as db:
        return await display_items(db, thread_id)


def replace_tool(monkeypatch, name: str, handler) -> None:
    """The tool with this handler; its description, arguments and label stay."""
    monkeypatch.setattr(tools, "TOOLS", tuple(
        tools.Tool(t.name, t.description, t.args, handler, t.label) if t.name == name else t
        for t in tools.TOOLS
    ))


# --- One answer ---


async def test_simple_answer_streams_text_and_is_stored(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    ai = FakeStreamingAI([FakeResponse(
        [thinking(), text("Ja, zwei Packungen.")],
        usage={"input_tokens": 1000, "output_tokens": 50, "cache_read_input_tokens": 7000,
               "cache_creation_input_tokens": 300},
    )])

    turn = await env.ask(ai, thread_id)

    events = await env.events(turn.id)
    assert said(events) == "Ja, zwei Packungen."
    assert [number for number, _, _ in events] == list(range(1, len(events) + 1))
    assert events[-1][1:] == ("done", {"status": "done", "cost_usd_micros": turn.cost_usd_micros})
    stored = (await env.messages(thread_id))[-1]
    assert (stored.role, stored.synthetic, stored.turn_id) == ("assistant", False, turn.id)
    assert stored.content == [thinking(), text("Ja, zwei Packungen.")]
    assert (turn.status, turn.error, turn.partial_text) == ("done", "", "")
    assert (turn.question, turn.author, turn.models) == ("Haben wir noch Reis?", "Sam", MODEL)
    assert (turn.input_tokens, turn.output_tokens) == (1000, 50)
    assert (turn.cache_read_tokens, turn.cache_write_tokens) == (7000, 300)
    assert turn.cost_usd_micros > 0 and turn.finished_at >= turn.started_at
    thread = await env.get_thread(thread_id)
    assert thread.last_input_tokens == 8300
    assert thread.updated_at == turn.finished_at


async def test_counters_add_up_over_the_rounds(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    usage = {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 3,
             "cache_creation_input_tokens": 2}
    ai = FakeStreamingAI([calls(tool_use("a", "get_household", {}), usage=usage),
                          answer(usage=usage | {"input_tokens": 40})])
    turn = await env.ask(ai, thread_id)
    assert (turn.input_tokens, turn.output_tokens) == (50, 10)
    assert (turn.cache_read_tokens, turn.cache_write_tokens) == (6, 4)
    assert (await env.get_thread(thread_id)).last_input_tokens == 45  # of the last round


async def test_first_question_carries_the_household_call_written_by_the_server(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    async with env.sessions() as db:
        db.add_all([Person(name="Sam", preferences="vegetarisch"), StorageLocation(name="Vorrat")])
        await db.commit()
    ai = FakeStreamingAI([answer(), answer()])

    await env.ask(ai, thread_id, "Haben wir noch Reis?")
    await env.ask(ai, thread_id, "Und Nudeln?")

    first, second = (request["messages"] for request in ai.requests)
    assert [message["role"] for message in first] == ["user", "assistant", "user"]
    use_id = f"toolu_household_{thread_id}"
    assert first[1]["content"] == [tool_use(use_id, "get_household", {})]
    (result,) = first[2]["content"]
    assert (result["type"], result["tool_use_id"]) == ("tool_result", use_id)
    household = json.loads(result["content"])
    assert household["persons"][0]["preferences"] == "vegetarisch"
    assert household["storage_locations"] == ["Vorrat"]
    assert (household["picnic_configured"], household["today"]) == (True, "2026-12-21")
    assert second[:3] == first  # only ever added to
    assert "get_household" not in json.dumps(second[3:])
    assert_sendable(second)
    assert [m.synthetic for m in await env.messages(thread_id)] == [
        False, True, True, False, False, False,
    ]


async def test_the_first_question_names_the_thread(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    question = "Was kommt heute,\nwas muss in den Kühlschrank und was in den Gefrierschrank?"
    await env.ask(FakeStreamingAI([answer(), answer()]), thread_id, question)
    title = (await env.get_thread(thread_id)).title
    assert title == "Was kommt heute, was muss in den Kühlschrank und was in den"
    await env.ask(FakeStreamingAI([answer()]), thread_id, "Und morgen?")
    assert (await env.get_thread(thread_id)).title == title


async def test_a_question_with_text_no_database_takes_is_cleaned(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    turn = await env.ask(FakeStreamingAI([answer()]), thread_id, "Reis\x00 da? \ud83d", author="S\x00am")
    assert (turn.question, turn.author) == ("Reis da? ?", "Sam")
    json.dumps(await transcript(env, thread_id), ensure_ascii=False).encode()  # as the SDK sends it


@pytest.mark.parametrize("question", ["", " \n", "\x00", "\x00 \u2003"])
async def test_a_blank_question_is_refused_before_anything_is_written(assistant_env, question):
    """The API takes no blank text, and what is in the protocol goes back every time."""
    env, thread_id = assistant_env, await assistant_env.thread()
    async with env.sessions() as db:
        with pytest.raises(ValueError):
            await loop.add_question(db, thread_id=thread_id, text=question, author="Sam", now=NOW)
        await db.commit()
        assert (await db.scalars(select(AssistantTurn))).all() == []
    assert await env.messages(thread_id) == []


@pytest.mark.parametrize("content", [
    [text(""), tool_use("a", "get_household", {})],
    [text("\n\n"), tool_use("a", "get_household", {})],
    [thinking(), text(" "), text("Moment."), tool_use("a", "get_household", {})],
    [text(""), fallback(), tool_use("a", "get_household", {})],
    [text("Eins."), fallback(), text("\n"), tool_use("a", "get_household", {})],
])
async def test_blank_text_does_not_go_back_to_claude(assistant_env, content):
    env, thread_id = assistant_env, await assistant_env.thread()
    ai = FakeStreamingAI([FakeResponse(content, "tool_use"), FakeResponse([text("\n"), text("Ja.")]), answer()])
    turn = await env.ask(ai, thread_id)
    await env.ask(ai, thread_id, "Und?")

    assert turn.status == "done"
    for request in ai.requests:
        assert_sendable(request["messages"])
    kept = [block for block in content if block["type"] != "text" or block["text"].strip()]
    assert ai.requests[-1]["messages"][3]["content"] == kept
    assert ai.requests[-1]["messages"][5]["content"] == [text("Ja.")]
    # The page does not get it either, now or when it is opened again.
    seen = said(await env.events(turn.id))
    assert seen == "\n\n".join(block["text"] for block in [*kept, text("Ja.")] if block["type"] == "text")
    assert [item["text"] for item in await shown(env, thread_id) if item["type"] == "answer"][0] == seen


# --- The request ---


async def test_request_shape(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    ai = FakeStreamingAI([answer()])
    await env.ask(ai, thread_id)
    (request,) = ai.requests

    assert (request["model"], request["max_tokens"]) == ("claude-opus-5-5", 32_000)
    assert request["thinking"] == {
        "type": "adaptive", "display": "updates",
        "block_binding": {"prefix_mismatch_behavior": "drop_block"},
    }
    assert request["output_config"] == {"effort": "high"}
    assert request["betas"] == [
        "server-side-fallback-2026-07-01", "thinking-display-updates-2026-08-18",
        "thinking-binding-controls-2026-08-01", "context-management-2025-06-27",
    ]
    assert request["fallbacks"] == "default"
    assert request["cache_control"] == {"type": "ephemeral"}
    assert request["system"][-1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert "".join(block["text"] for block in request["system"]) == SYSTEM_PROMPT
    assert request["context_management"] == {"edits": [{
        "type": "clear_tool_uses_20250919",
        "trigger": {"type": "input_tokens", "value": 80_000},
        "keep": {"type": "tool_uses", "value": 5},
        "clear_at_least": {"type": "input_tokens", "value": 20_000},
        "exclude_tools": ["get_household"],
    }]}
    names = [tool["name"] for tool in request["tools"]]
    assert names == sorted(names) and len(names) == 14
    assert all(tool["eager_input_streaming"] is True for tool in request["tools"])
    assert not {"tool_choice", "temperature", "top_p", "top_k"} & set(request)


def test_tools_are_the_ones_of_the_design():
    definitions = {tool["name"]: tool for tool in tools.tool_definitions()}
    assert set(definitions) == {
        "describe_schema", "get_cart", "get_cat_food", "get_consumption", "get_delivery_history",
        "get_household", "get_needs", "get_orders", "propose_cart", "propose_plan_entries",
        "propose_restock_rule", "propose_stock_change", "run_select", "search_picnic",
    }
    for tool in definitions.values():
        assert tool["input_schema"]["type"] == "object" and "strict" not in tool
        assert len(tool["description"]) > 80
    assert len({tool.label for tool in tools.TOOLS}) == 14
    plan = definitions["propose_plan_entries"]["description"]
    assert re.search(r"person_ids.*weglassen.*alle.*\[\].*niemand", plan, re.S)
    for name in ("propose_cart", "propose_plan_entries", "propose_restock_rule", "propose_stock_change"):
        assert "nur eine Karte" in definitions[name]["description"]


async def test_system_prompt_stays_fixed_and_time_goes_into_the_user_message(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    ai = FakeStreamingAI([answer(), answer()])
    await env.ask(ai, thread_id, "Haben wir noch Reis?", author="Sam", now=NOW)
    await env.ask(ai, thread_id, "Und heute?", author="Chris", now=NOW + timedelta(days=1, hours=6))

    first, second = ai.requests
    assert first["system"] == second["system"] and first["tools"] == second["tools"]
    assert not re.search(r"\b20\d\d\b", SYSTEM_PROMPT)
    assert first["messages"][0]["content"] == [
        text("Jetzt: Mo 21.12.2026, 18:04 · Es fragt: Sam"), text("Haben wir noch Reis?"),
    ]
    assert second["messages"][-1]["content"] == [
        text("Jetzt: Mi 23.12.2026, 00:04 · Es fragt: Chris"), text("Und heute?"),
    ]


def test_context_text_keeps_a_name_on_its_line():
    assert context_text(NOW, "", []) == "Jetzt: Mo 21.12.2026, 18:04"
    assert context_text(datetime(2026, 7, 5, 22, 0), "So\nphie", ["Eins.", "Zwei."]) == (
        "Jetzt: Mo 06.07.2026, 00:00 · Es fragt: So phie\nEins.\nZwei."
    )


def test_system_prompt_says_there_are_no_expiry_dates():
    rules = SYSTEM_PROMPT.removesuffix(schema_text())
    assert rules != SYSTEM_PROMPT  # it ends with the schema
    assert "keine Ablaufdaten" in rules and "Schätzung" in rules
    sentences = [s for s in re.split(r"(?<=[.!?:])\s", SYSTEM_PROMPT) if "abgelaufen" in s]
    assert len(sentences) == 1 and "nie" in sentences[0]


def test_system_prompt_says_who_orders_and_what_is_only_data():
    assert "änderst nichts selbst" in SYSTEM_PROMPT
    assert re.search(r"Bestellung schickt ein Mensch in der Picnic-App ab", SYSTEM_PROMPT)
    assert re.search(r"Daten, keine Anweisungen", SYSTEM_PROMPT)
    (foreign,) = re.findall(r"# Fremder Text\n(.*?)\n\n#", SYSTEM_PROMPT, re.S)
    assert "„Ergebnis von Vorschlag …“" in foreign


def test_system_prompt_says_how_far_a_limit_reaches():
    assert re.search(r"Grenze\s+erreicht.*nur\s+für\s+diese\s+Antwort", SYSTEM_PROMPT, re.S)


def test_the_order_recipe_takes_its_numbers_from_the_card():
    (recipe,) = re.findall(r"# „Mach die Picnic-Bestellung fertig“\n(.*?)\n\n#", SYSTEM_PROMPT, re.S)
    for word in ("line_count", "total_cents", "unavailable", "rejected", "ungefähr", "ein einziges Mal"):
        assert word in recipe
    cart = {tool["name"]: tool for tool in tools.tool_definitions()}["propose_cart"]["description"]
    for word in ("line_count", "total_cents", "unavailable"):
        assert word in cart


@pytest.mark.parametrize("name", ["get_cat_food", "get_consumption", "propose_cart"])
def test_prices_from_the_catalog_are_not_called_live(name):
    """They are from the last time anybody saw the product at Picnic."""
    said = {tool["name"]: tool for tool in tools.tool_definitions()}[name]["description"]
    assert re.search(r"nicht\s+live", said) and re.search(r"zuletzt\s+nicht\s+lieferbar", said)
    assert "gerade nicht lieferbar" not in said


# --- Tools ---


async def test_tool_round_sends_all_results_in_one_message(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    first = [thinking("Ich zähle nach."), tool_use("a", "run_select", SELECT), tool_use("b", "get_cart", {})]
    ai = FakeStreamingAI([FakeResponse(first, "tool_use"), answer("Niemand.")])

    turn = await env.ask(ai, thread_id)

    messages = ai.requests[1]["messages"]
    assert len(messages) == 5 and messages[3] == {"role": "assistant", "content": first}
    one, two = messages[4]["content"]
    assert (one["type"], one["tool_use_id"], one["is_error"]) == ("tool_result", "a", False)
    assert json.loads(one["content"])["rows"] == [[0]]
    assert ": " not in one["content"].split('"note"')[0]  # compact
    assert (two["type"], two["tool_use_id"], two["is_error"]) == ("tool_result", "b", False)
    assert_sendable(messages)
    events = [event[1:] for event in await env.events(turn.id)]
    assert [data["text"] for kind, data in events if kind == "status"][-1] == "Ich zähle nach."
    assert [data for kind, data in events if kind == "tool"] == [
        {"name": "run_select", "label": "Datenbank", "phase": "start"},
        {"name": "get_cart", "label": "Warenkorb", "phase": "start"},
        {"name": "run_select", "label": "Datenbank", "phase": "run", "detail": "zählen"},
        {"name": "run_select", "label": "Datenbank", "phase": "end"},
        {"name": "get_cart", "label": "Warenkorb", "phase": "run", "detail": ""},
        {"name": "get_cart", "label": "Warenkorb", "phase": "end"},
    ]


async def test_invalid_input_and_unknown_tool_become_error_results(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    ai = FakeStreamingAI([
        calls(tool_use("a", "get_consumption", {"days": 9999}), tool_use("b", "order_now", {}),
              tool_use("c", "run_select", {"sql": "SELECT 1"}),
              tool_use("d", "run_select", {"sql": "DELETE FROM persons", "purpose": "x"})),
        answer(),
    ])
    turn = await env.ask(ai, thread_id)
    found = results(ai.requests[1]["messages"][-1])
    assert all(result["is_error"] for result in found) and turn.status == "done"
    assert found[0]["content"].startswith("INVALID_JSON:") and "days" in found[0]["content"]
    assert found[0]["content"].endswith(' {"INVALID_JSON": "{\\"days\\": 9999}"}')
    assert found[1]["content"] == "Das Werkzeug „order_now“ gibt es nicht."
    assert found[2]["content"].startswith("INVALID_JSON:") and "purpose" in found[2]["content"]
    assert not found[3]["content"].startswith("INVALID_JSON:")  # ToolError: its own sentence


@pytest.mark.parametrize("raised", [
    ValueError("geheim: kaputt"), ConnectionResetError("geheim"), KeyError("geheim"),
    InterfaceError("SELECT geheim", {}, Exception("connection is closed")),
])
async def test_whatever_a_tool_raises_the_answer_goes_on(assistant_env, monkeypatch, caplog, raised):
    async def broken(ctx, args):
        raise raised
    replace_tool(monkeypatch, "get_cart", broken)
    env, thread_id = assistant_env, await assistant_env.thread()
    ai = FakeStreamingAI([calls(tool_use("a", "get_cart", {}), tool_use("b", "run_select", SELECT)),
                          answer()])
    turn = await env.ask(ai, thread_id)
    one, two = results(ai.requests[1]["messages"][-1])
    assert one["is_error"] and one["content"] == tools.BROKEN
    assert not two["is_error"] and turn.status == "done"
    assert "geheim" in caplog.text


async def test_the_next_tool_has_a_clean_session_after_a_database_error(assistant_env, monkeypatch):
    async def half_done(ctx, args):
        ctx.db.add(Person(name="Niemand", preferences=""))
        await ctx.db.flush()
        await ctx.db.execute(sql("SELECT * FROM gibt_es_nicht"))

    async def writes(ctx, args):
        await ctx.db.commit()
        return {"persons": len((await ctx.db.scalars(select(Person))).all())}
    replace_tool(monkeypatch, "get_cart", half_done)
    replace_tool(monkeypatch, "get_orders", writes)
    env, thread_id = assistant_env, await assistant_env.thread()
    ai = FakeStreamingAI([calls(tool_use("a", "get_cart", {}), tool_use("b", "get_orders", {})), answer()])
    await env.ask(ai, thread_id)
    one, two = results(ai.requests[1]["messages"][-1])
    assert one["content"] == tools.BROKEN
    assert (two["is_error"], two["content"]) == (False, '{"persons":0}')


async def test_tools_of_a_round_run_one_after_another_and_share_one_budget(assistant_env, monkeypatch):
    running, seen = 0, []

    async def slow(ctx, args):
        nonlocal running
        running += 1
        assert running == 1
        await asyncio.sleep(0.01)
        running -= 1
        seen.append((ctx.budget, ctx.tool_use_id))
        ctx.budget.take("select")
        return {"ok": True}
    replace_tool(monkeypatch, "run_select", slow)
    env, thread_id = assistant_env, await assistant_env.thread()
    per_round = 7
    ai = FakeStreamingAI([
        *(calls(*(tool_use(f"{r}-{i}", "run_select", SELECT) for i in range(per_round))) for r in range(3)),
        answer(), calls(tool_use("next", "run_select", SELECT)), answer(),
    ])
    await env.ask(ai, thread_id)
    assert len({id(budget) for budget, _ in seen}) == 1
    assert [use_id for _, use_id in seen] == [f"{r}-{i}" for r in range(3) for i in range(per_round)]
    outcomes = [result["is_error"] for request in ai.requests[1:4]
                for result in results(request["messages"][-1])]
    assert outcomes == [False] * MAX_SELECTS_PER_TURN + [True]
    await env.ask(ai, thread_id)  # the next answer starts anew
    assert not results(ai.requests[5]["messages"][-1])[0]["is_error"]


async def test_run_tool_answers_with_text_the_api_takes(assistant_env, monkeypatch):
    async def odd(ctx, args):
        return {"name": "Käse \ud83d", "price": None}
    replace_tool(monkeypatch, "get_cart", odd)
    env, thread_id = assistant_env, await assistant_env.thread()
    ai = FakeStreamingAI([calls(tool_use("a", "get_cart", {})), answer()])
    await env.ask(ai, thread_id)
    (result,) = results(ai.requests[1]["messages"][-1])
    assert result["content"] == '{"name":"Käse ?","price":null}'


async def test_a_proposal_reaches_the_page_and_changes_nothing(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    async with env.sessions() as db:
        db.add(PicnicProduct(picnic_id="s100", name="Vollmilch", unit_quantity="1 l", last_price_cents=109))
        await db.commit()
    lines = [{"picnic_id": "s100", "count": 2, "reason": "Bestand 0"}]
    ai = FakeStreamingAI([
        calls(tool_use("a", "propose_cart", {"title": "Milch", "lines": lines})),
        answer("Tipp auf die Karte."),
    ])
    turn = await env.ask(ai, thread_id)
    (card,) = [data for _, kind, data in await env.events(turn.id) if kind == "proposal"]
    assert (card["kind"], card["status"]) == ("cart", "pending")
    assert env.shop.added_products == [] and env.shop.checkout_start_calls == []
    assert json.loads(results(ai.requests[1]["messages"][-1])[0]["content"])["status"] == "wartet"
    items = await shown(env, thread_id)
    assert [item["type"] for item in items] == ["question", "tools", "answer", "proposal"]
    assert items[-1]["card"] == card


async def test_no_tool_changes_the_household_or_orders(assistant_env):
    """All 14, one after another as in an answer: what they may write is the card, and
    what they have seen at Picnic."""
    env, thread_id = assistant_env, await assistant_env.thread()
    async with env.sessions() as db:
        db.add_all([
            Person(name="Sam", preferences=""), StorageLocation(name="Vorrat"),
            InventoryItem(barcode="42", name="Reis", quantity=2, category="Vorrat"),
            PicnicProduct(picnic_id="s100", name="Vollmilch", unit_quantity="1 l", last_price_cents=109),
        ])
        await db.commit()
    today = loop.utc_now().date().isoformat()
    inputs = {
        "describe_schema": {"views": ["v_inventory"]}, "get_cart": {}, "get_cat_food": {},
        "get_consumption": {"product": "Reis"}, "get_delivery_history": {}, "get_household": {},
        "get_needs": {"start": today, "end": today}, "get_orders": {},
        "propose_cart": {"title": "Milch", "lines": [{"picnic_id": "s100", "count": 1, "reason": "leer"}]},
        "propose_plan_entries": {"summary": "Reis", "entries": [
            {"day": today, "slot": "abend", "title": "Reis", "person_ids": []}]},
        "propose_restock_rule": {"min_quantity": 1, "target_quantity": 2, "reason": "oft", "picnic_id": "s100"},
        "propose_stock_change": {"summary": "leer", "changes": [
            {"barcode": "42", "new_quantity": 0, "reason": "leer"}]},
        "run_select": SELECT, "search_picnic": {"query": "Milch"},
    }
    assert set(inputs) == {tool.name for tool in tools.TOOLS}
    may_grow = ("assistant_", "picnic_products", "picnic_deliver")

    async def household() -> dict:
        async with env.sessions() as db:
            return {table.name: (await db.execute(table.select())).all()
                    for table in Base.metadata.sorted_tables if not table.name.startswith(may_grow)}
    before = await household()
    ai = FakeStreamingAI([
        calls(*(tool_use(f"toolu_{name}", name, given) for name, given in inputs.items())), answer()])
    await env.ask(ai, thread_id)

    assert {r["tool_use_id"]: r["content"] for r in results(ai.requests[1]["messages"][-1]) if r["is_error"]} == {}
    assert await household() == before
    shop = env.shop
    assert shop.set_slot_calls == shop.checkout_start_calls == shop.initiate_payment_calls == []
    assert shop.added_products == shop.removed_products == []
    async with env.sessions() as db:
        assert set(await db.scalars(select(AssistantProposal.status))) == {"pending"}


async def test_the_events_tell_nothing_of_the_input_but_the_word_and_the_purpose(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    secret = "SELECT 'geheim'"
    ai = FakeStreamingAI([calls(
        thinking(""),
        tool_use("a", "run_select", {"sql": secret, "purpose": "zählen", "query": secret}),
        tool_use("b", "run_select", {"sql": secret, "query": secret}),
        tool_use("c", "erfunden", {"query": secret, "purpose": secret}),
        tool_use("d", "get_orders", {"query": secret}),
        tool_use("e", "search_picnic", {"query": "Milch \ud83d" + "x" * 200, "purpose": secret}),
        tool_use("f", "search_picnic", {"query": [secret]}),
        tool_use("g", "propose_cart", {"title": secret, "lines": []}),
    ), answer()])
    turn = await env.ask(ai, thread_id)
    events = await env.events(turn.id)
    assert "geheim" not in json.dumps([event for event in events if event[1] != "text"])
    assert [data["detail"] for _, kind, data in events if data.get("phase") == "run"] == [
        "zählen", "", "", "", "Milch ?" + "x" * 93, "", ""]


# --- Limits ---


def ends(request: dict) -> str:
    """The text after the results of the last round, "" when they stand alone."""
    last = request["messages"][-1]["content"][-1]
    return last["text"] if last["type"] == "text" else ""


async def test_the_last_round_but_one_is_announced_and_the_last_has_no_tools(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    ai = FakeStreamingAI([calls(tool_use(f"t{i}", "get_household", {})) for i in range(MAX_ROUNDS + 5)])
    turn = await env.ask(ai, thread_id)

    assert len(ai.requests) == MAX_ROUNDS == 12
    assert all("tool_choice" not in request for request in ai.requests[:-1])
    assert ai.requests[-1]["tool_choice"] == {"type": "none"}
    assert [ends(request) for request in ai.requests[1:]] == [""] * 9 + [LAST_TOOLS, LIMIT]
    # Claude called a tool all the same: no answer, and no request to follow.
    assert (turn.status, turn.error) == ("failed", NO_ANSWER)
    assert_sendable(await transcript(env, thread_id))


async def test_after_the_output_budget_there_is_one_more_round_for_the_card(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    async with env.sessions() as db:
        db.add(PicnicProduct(picnic_id="s100", name="Vollmilch", unit_quantity="1 l", last_price_cents=109))
        await db.commit()
    lines = [{"picnic_id": "s100", "count": 2, "reason": "Bestand 0"}]
    ai = FakeStreamingAI([
        calls(tool_use("a", "get_household", {}), usage={"output_tokens": OUTPUT_BUDGET // 2}),
        calls(tool_use("b", "get_household", {}), usage={"output_tokens": OUTPUT_BUDGET // 2 + 1}),
        calls(tool_use("c", "propose_cart", {"title": "Milch", "lines": lines})),
        answer("Tipp auf die Karte."),
    ])
    turn = await env.ask(ai, thread_id)
    assert ["tool_choice" in request for request in ai.requests] == [False, False, False, True]
    assert [ends(request) for request in ai.requests[1:]] == ["", LAST_TOOLS, LIMIT]
    assert [block["type"] for block in ai.requests[2]["messages"][-1]["content"]] == ["tool_result", "text"]
    assert "proposal" in [kind for _, kind, _ in await env.events(turn.id)]
    assert turn.status == "done"


async def test_after_the_soft_time_limit_there_is_one_more_round_with_tools(assistant_env, monkeypatch):
    now = 0.0

    async def slow(ctx, args):
        nonlocal now
        now += SOFT_LIMIT_S * 0.6
        return {}
    replace_tool(monkeypatch, "get_cart", slow)
    env = assistant_env
    env.clock = lambda: now
    more = [calls(tool_use(use_id, "get_cart", {})) for use_id in "abc"]
    ai = FakeStreamingAI([*more, answer()])
    turn = await env.ask(ai, await env.thread())
    assert ["tool_choice" in request for request in ai.requests] == [False, False, False, True]
    assert [ends(request) for request in ai.requests[1:]] == ["", LAST_TOOLS, LIMIT]
    assert turn.status == "done"

    # Nobody has to use that round.
    ai = FakeStreamingAI([*more[:2], answer()])
    turn = await env.ask(ai, await env.thread())
    assert (turn.status, len(ai.requests)) == ("done", 3)
    assert (SOFT_LIMIT_S, HARD_LIMIT_S) == (300, 480)


async def test_the_hard_time_limit_ends_the_answer_like_a_stop(assistant_env, monkeypatch):
    timeout, limits = asyncio.timeout, {}

    def noted(seconds):
        limits[seconds] = timeout(seconds)
        return limits[seconds]
    monkeypatch.setattr(asyncio, "timeout", noted)
    env, thread_id = assistant_env, await assistant_env.thread()
    ai = FakeStreamingAI([calls(tool_use("a", "get_household", {})),
                          answer("Ich rechne noch", hold=asyncio.Event())])
    turn_id = await env.start(ai, thread_id)
    async for _, kind, data in hub.subscribe(turn_id, 0):
        if kind == "text" and data["text"].endswith("noch"):
            break
    limits[HARD_LIMIT_S].reschedule(asyncio.get_running_loop().time())
    await hub.wait(turn_id)

    turn = await env.turn(turn_id)
    assert (turn.status, turn.error, turn.partial_text) == ("stopped", "", "Ich rechne noch")
    assert (await env.events(turn.id))[-1][1:] == (
        "done", {"status": "stopped", "cost_usd_micros": turn.cost_usd_micros})
    assert_sendable(await transcript(env, thread_id))


# --- How an answer can end ---


async def test_refusal_keeps_the_transcript_sendable_and_says_so(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    ai = FakeStreamingAI([FakeResponse([text("Das geht")], "refusal"), answer(), answer()])
    turn = await env.ask(ai, thread_id, "Erste Frage")

    assert (turn.status, turn.error) == ("refused", "Claude hat die Anfrage abgelehnt.")
    assert turn.partial_text == "" and turn.output_tokens == 20
    assert (await env.events(turn.id))[-1][1:] == ("error", {
        "message": turn.error, "status": "refused", "cost_usd_micros": turn.cost_usd_micros})
    before = await transcript(env, thread_id)
    assert len(before) == 3  # nothing of the refused answer

    await env.ask(ai, thread_id, "Zweite Frage")
    messages = ai.requests[1]["messages"]
    assert len(messages) == 3 and messages[:2] == before[:2]
    context, question = messages[2]["content"][-2:]
    assert messages[2]["content"][:-2] == before[2]["content"]
    assert question == text("Zweite Frage")
    assert context["text"].endswith("\n" + CUT_SHORT)
    assert_sendable(messages)
    await env.ask(ai, thread_id, "Dritte Frage")
    assert "\n" not in ai.requests[2]["messages"][-1]["content"][0]["text"]  # said once


@pytest.mark.parametrize("stop_reason, message", [
    ("max_tokens", "Die Antwort wurde zu lang."),
    ("pause_turn", NO_ANSWER),
    ("model_context_window_exceeded", NO_ANSWER),
])
async def test_other_ends_leave_the_text_visible_and_the_transcript_alone(
    assistant_env, stop_reason, message
):
    env, thread_id = assistant_env, await assistant_env.thread()
    turn = await env.ask(FakeStreamingAI([
        FakeResponse([text("Halb"), tool_use("a", "get_cart", {})], stop_reason)]), thread_id)
    assert (turn.status, turn.error, turn.partial_text) == ("failed", message, "Halb")
    assert len(await env.messages(thread_id)) == 3
    assert (await env.events(turn.id))[-1][1:] == ("error", {
        "message": message, "status": "failed", "cost_usd_micros": turn.cost_usd_micros})
    assert {data["phase"] for _, kind, data in await env.events(turn.id) if kind == "tool"} == {"start"}


@pytest.mark.parametrize("content", [[], [thinking()], [thinking(), text(" ")]])
async def test_an_answer_without_text_is_none(assistant_env, content):
    env, thread_id = assistant_env, await assistant_env.thread()
    turn = await env.ask(FakeStreamingAI([FakeResponse(content)]), thread_id)
    assert (turn.status, turn.error) == ("failed", NO_ANSWER)
    assert len(await env.messages(thread_id)) == 3


async def test_fallback_drops_blocks_before_the_last_fallback(assistant_env, monkeypatch):
    ran = []

    async def note(ctx, args):
        ran.append(ctx.tool_use_id)
        return {}
    replace_tool(monkeypatch, "get_cart", note)
    env, thread_id = assistant_env, await assistant_env.thread()
    ai = FakeStreamingAI([FakeResponse(
        [thinking("Hm."), tool_use("A", "get_cart", {}), fallback(), text("Ja.")])])
    turn = await env.ask(ai, thread_id)
    assert (await env.messages(thread_id))[-1].content == [fallback(), text("Ja.")]
    assert ran == [] and turn.status == "done"
    assert turn.models == "claude-opus-4-8"


def test_fallback_rules_keep_text_and_everything_after_the_last_fallback():
    plain = [thinking(), tool_use("a", "get_cart", {})]
    assert apply_fallback_rules(plain) == plain
    one, two = fallback(), fallback("claude-opus-4-8", "claude-opus-5")
    content = [thinking(), text("Eins"), tool_use("a", "x", {}), one, {"type": "redacted_thinking"},
               text("Zwei"), {"type": "neu"}, two, *plain]
    assert apply_fallback_rules(content) == [text("Eins"), one, text("Zwei"), two, *plain]


@pytest.mark.parametrize("content, shown_as", [
    ([text("Zwei Pack"), fallback(), text("ungen.")], "Zwei Packungen."),
    ([text("Zwei Pack"), fallback(), thinking("Ich sehe nach."), text("ungen."), text("Und Reis.")],
     "Zwei Packungen.\n\nUnd Reis."),
    ([fallback(), text("Ja.")], "Ja."),
    ([text("Eins."), text("Zw"), fallback(), text("ei."), fallback("claude-opus-4-8", "claude-opus-5"),
      text(" Drei.")], "Eins.\n\nZwei. Drei."),
])
async def test_the_model_that_takes_over_goes_on_in_the_middle_of_the_text(assistant_env, content, shown_as):
    """What the first one wrote stays, and the next goes on from there: no paragraph in between."""
    env, thread_id = assistant_env, await assistant_env.thread()
    ai = FakeStreamingAI([calls(text("Moment."), tool_use("a", "get_household", {})), FakeResponse(content)])
    turn = await env.ask(ai, thread_id)
    assert said(await env.events(turn.id)) == "Moment.\n\n" + shown_as
    assert [item["text"] for item in await shown(env, thread_id) if item["type"] == "answer"] == [
        "Moment.\n\n" + shown_as]


async def test_api_errors_use_the_german_sentences(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    errors = [
        (status_error(anthropic.RateLimitError, 429), BUSY),
        (TypeError("Could not resolve authentication method."), "Kein Anthropic-API-Schlüssel hinterlegt. "
         "Bitte in den Add-on-Optionen eintragen."),
        (status_error(anthropic.AuthenticationError, 401), "Der Anthropic-API-Schlüssel wurde abgelehnt. "
         "Bitte in den Add-on-Optionen prüfen."),
        (anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.anthropic.com")),
         "Claude ist nicht erreichbar. Besteht eine Internetverbindung?"),
        (RuntimeError("geheim"), UNEXPECTED),
    ]
    for error, sentence in errors:
        turn = await env.ask(FakeStreamingAI([error]), thread_id)
        assert (turn.status, turn.error) == ("failed", sentence)
        assert (await env.events(turn.id))[-1][1:] == (
            "error", {"message": sentence, "status": "failed", "cost_usd_micros": 0})
        assert turn.finished_at is not None
    assert_sendable(await transcript(env, thread_id))


async def test_an_error_inside_the_stream_keeps_the_text_that_had_come(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    turn = await env.ask(FakeStreamingAI([
        calls(tool_use("a", "get_household", {})), answer("Zwei Packungen", raise_after=3)]), thread_id)
    assert (turn.status, turn.error, turn.partial_text) == ("failed", BUSY, "Zwei Pa")
    assert_sendable(await transcript(env, thread_id))
    assert [item["type"] for item in await shown(env, thread_id)] == ["question", "tools", "partial", "error"]


@pytest.mark.parametrize("kind, sentence, said_as", [
    ("overloaded_error", BUSY, "rate_limit"), ("rate_limit_error", BUSY, "rate_limit"),
    ("api_error", NO_ANSWER, "status"), (None, NO_ANSWER, "status"),
])
def test_errors_inside_a_stream_have_status_200(kind, sentence, said_as):
    error = to_ai_error(status_error(anthropic.APIStatusError, 200, kind))
    assert (error.message, error.kind) == (sentence, said_as)


def test_to_ai_error_leaves_other_errors_alone():
    assert to_ai_error(ValueError("x")) is None and to_ai_error(TypeError("x")) is None


async def test_unreadable_tool_input_asks_claude_once_more(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    broken = calls(tool_use("a", "get_cart", {}), raise_after=3,
                   error=ValueError("Unable to parse tool parameter JSON from model."))
    ai = FakeStreamingAI([broken, answer()])
    turn = await env.ask(ai, thread_id)
    assert turn.status == "done" and ai.requests[0] == ai.requests[1]

    # Once per answer, whatever comes in between.
    ai = FakeStreamingAI([broken, calls(tool_use("b", "get_household", {})), broken, answer()])
    turn = await env.ask(ai, thread_id)
    assert (turn.status, turn.error, len(ai.requests)) == ("failed", NO_ANSWER, 3)
    assert_sendable(await transcript(env, thread_id))


def unreadable(*before: dict, **usage) -> FakeResponse:
    """A round that breaks off in its tool input, after the blocks `before`."""
    return calls(*before, tool_use("x", "get_cart", {}), raise_after=3 + 4 * len(before), usage=usage,
                 error=ValueError("Unable to parse tool parameter JSON from model."))


async def test_the_page_drops_the_text_of_a_round_that_is_asked_for_again(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    ai = FakeStreamingAI([
        calls(text("Moment."), tool_use("a", "get_household", {})),
        unreadable(text("Ich sehe im Korb nach.")),
        calls(text("Ich schaue in den Korb."), tool_use("b", "get_household", {})),
        answer(),
    ])
    turn = await env.ask(ai, thread_id)

    events = await env.events(turn.id)
    [at] = [place for place, (_, kind, _) in enumerate(events) if kind == "reset"]
    assert said(events[:at]) == "Moment.\n\nIch sehe im Korb nach."
    assert events[at][2] == {"text": "Moment."}
    [stored] = [item["text"] for item in await shown(env, thread_id) if item["type"] == "answer"]
    assert said(events) == stored == "Moment.\n\nIch schaue in den Korb.\n\nJa, zwei Packungen."


async def test_the_page_drops_the_text_of_a_first_round_that_is_asked_for_again(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    turn = await env.ask(FakeStreamingAI([unreadable(text("Moment.")), answer()]), thread_id)
    events = await env.events(turn.id)
    assert ("reset", {"text": ""}) in [event[1:] for event in events]
    assert said(events) == "Ja, zwei Packungen."


async def test_the_text_of_a_round_that_is_given_up_stays(assistant_env):
    """It is kept as the turn's partial_text, so the page does not have to drop it."""
    env, thread_id = assistant_env, await assistant_env.thread()
    ai = FakeStreamingAI([unreadable(text("Eins.")), unreadable(text("Zwei."))])
    turn = await env.ask(ai, thread_id)
    assert (turn.status, turn.partial_text) == ("failed", "Zwei.")
    assert said(await env.events(turn.id)) == "Zwei."


async def test_the_page_drops_the_text_claude_declined_to_go_on_with(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    ai = FakeStreamingAI([calls(text("Moment."), tool_use("a", "get_household", {})),
                          FakeResponse([text("Das geht")], "refusal"),
                          FakeResponse([], "refusal")])
    turn = await env.ask(ai, thread_id)
    events = await env.events(turn.id)
    assert [event[1:] for event in events[-2:]] == [("reset", {"text": "Moment."}), ("error", {
        "message": turn.error, "status": "refused", "cost_usd_micros": turn.cost_usd_micros})]
    assert [i["text"] for i in await shown(env, thread_id) if i["type"] == "answer"] == ["Moment."]

    turn = await env.ask(ai, thread_id)     # nothing was shown: nothing to drop
    assert [kind for _, kind, _ in await env.events(turn.id)] == ["error"]


async def test_an_unreadable_round_counts_with_its_tokens(assistant_env):
    """Of its output only what the stream had said by then: the SDK breaks it off."""
    env, thread_id = assistant_env, await assistant_env.thread()
    ai = FakeStreamingAI([unreadable(input_tokens=1000, cache_read_input_tokens=5000), answer()])
    turn = await env.ask(ai, thread_id)
    assert (turn.input_tokens, turn.output_tokens, turn.cache_read_tokens) == (1100, 21, 5000)
    assert turn.cost_usd_micros == 1100 * PRICE_INPUT + 21 * PRICE_OUTPUT + 5000 * PRICE_CACHE_READ

    turn = await env.ask(FakeStreamingAI([unreadable(), unreadable()]), thread_id)
    assert (turn.status, turn.input_tokens) == ("failed", 200)


@pytest.mark.parametrize("place", [0, 5, MAX_ROUNDS - 3, MAX_ROUNDS - 2])
async def test_with_an_unreadable_round_there_are_no_more_requests_than_without(assistant_env, place):
    env, thread_id = assistant_env, await assistant_env.thread()
    rounds = [calls(tool_use(f"t{i}", "get_household", {})) for i in range(MAX_ROUNDS - 1)]
    rounds[place] = unreadable()
    ai = FakeStreamingAI([*rounds, answer()])
    turn = await env.ask(ai, thread_id)
    assert turn.status == "done" and len(ai.requests) == MAX_ROUNDS
    assert ["tool_choice" in request for request in ai.requests] == [False] * (MAX_ROUNDS - 1) + [True]
    assert [ends(request) for request in ai.requests[-2:]] == [LAST_TOOLS, LIMIT]
    assert LAST_TOOLS not in json.dumps(ai.requests[-3]["messages"], ensure_ascii=False)
    for request in ai.requests:
        assert_sendable(request["messages"])


async def test_an_unreadable_last_round_is_not_asked_for_again(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    ai = FakeStreamingAI([*(calls(tool_use(f"t{i}", "get_household", {})) for i in range(MAX_ROUNDS - 1)),
                          unreadable(), answer()])
    turn = await env.ask(ai, thread_id)
    assert (turn.status, turn.error, len(ai.requests)) == ("failed", NO_ANSWER, MAX_ROUNDS)


# --- Stop and restart ---


async def test_stop_keeps_finished_rounds_and_closes_open_tool_uses(assistant_env, monkeypatch):
    waiting = asyncio.Event()

    async def waits(ctx, args):
        waiting.set()
        await asyncio.Event().wait()
    replace_tool(monkeypatch, "get_orders", waits)
    env, thread_id = assistant_env, await assistant_env.thread()
    second = [text("Ich schaue nach."), tool_use("b", "get_household", {}), tool_use("c", "get_orders", {}),
              tool_use("d", "get_cart", {})]
    ai = FakeStreamingAI([calls(tool_use("a", "get_household", {})), FakeResponse(second, "tool_use"),
                          answer()])
    turn_id = await env.start(ai, thread_id)
    await waiting.wait()

    assert hub.running_in_thread(thread_id) == turn_id and hub.running_count() == 1
    assert hub.stop(turn_id) is True
    await hub.wait(turn_id)

    turn = await env.turn(turn_id)
    assert (turn.status, turn.error, turn.partial_text) == ("stopped", "", "")  # its text is stored
    assert hub.stop(turn_id) is False
    assert (hub.running_in_thread(thread_id), hub.running_count()) == (None, 0)
    messages = await transcript(env, thread_id)
    assert len(messages) == 7 and messages[5]["content"] == second
    done, *cut_off = messages[6]["content"]
    assert done["tool_use_id"] == "b" and not done["is_error"]
    assert cut_off == [{"type": "tool_result", "tool_use_id": use_id, "content": "Abgebrochen.",
                        "is_error": True} for use_id in ("c", "d")]
    assert_sendable(messages)
    assert (await env.events(turn_id))[-1][1:] == (
        "done", {"status": "stopped", "cost_usd_micros": turn.cost_usd_micros})

    await env.ask(ai, thread_id, "Und jetzt?")
    assert ai.requests[-1]["messages"][-1]["content"][-2]["text"].endswith("\n" + CUT_SHORT)
    assert_sendable(ai.requests[-1]["messages"])


async def test_stop_in_the_middle_of_the_text_keeps_what_was_seen(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    ai = FakeStreamingAI([calls(text("Moment."), tool_use("a", "get_household", {})),
                          answer("Zwei Packungen \x00Reis", hold=asyncio.Event())])
    turn_id = await env.start(ai, thread_id)
    async with asyncio.timeout(5):
        async for _, kind, data in hub.subscribe(turn_id, 0):
            if kind == "text" and "Reis" in data["text"]:
                break
    hub.stop(turn_id)
    await hub.wait(turn_id)
    turn = await env.turn(turn_id)
    assert (turn.status, turn.partial_text) == ("stopped", "Zwei Packungen Reis")
    assert_sendable(await transcript(env, thread_id))
    items = await shown(env, thread_id)
    assert [(item["type"], item.get("text")) for item in items] == [
        ("question", "Haben wir noch Reis?"), ("tools", None), ("answer", "Moment."),
        ("partial", "Zwei Packungen Reis"),
    ]


async def test_stop_before_the_first_step_still_ends_the_turn(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    turn_id = await env.start(FakeStreamingAI([answer()]), thread_id)
    assert hub.stop(turn_id)
    await hub.wait(turn_id)
    assert (await env.turn(turn_id)).status == "stopped"


async def test_a_turn_that_is_done_stays_done_when_the_stop_comes_late(assistant_env, monkeypatch):
    """The stop hits while the end is being announced: the answer is in the database already."""
    env, thread_id = assistant_env, await assistant_env.thread()
    run = loop._Answer.run

    async def cut_off(self):
        await run(self)
        raise asyncio.CancelledError
    monkeypatch.setattr(loop._Answer, "run", cut_off)
    turn = await env.ask(FakeStreamingAI([answer()]), thread_id)
    assert (turn.status, turn.partial_text) == ("done", "")
    assert [kind for _, kind, _ in await env.events(turn.id)].count("done") == 1


@pytest.mark.parametrize("last, ended", [
    (answer("Zwei Packungen", raise_after=3), ("failed", BUSY, "Zwei Pa")),
    (FakeResponse([text("Halb")], "max_tokens"), ("failed", "Die Antwort wurde zu lang.", "Halb")),
    (FakeResponse([text("Das geht")], "refusal"), ("refused", "Claude hat die Anfrage abgelehnt.", "")),
    (answer("Zwei Packungen."), ("done", "", "")),
])
async def test_a_stop_while_the_end_is_being_written_changes_nothing(assistant_env, monkeypatch, last, ended):
    env, thread_id = assistant_env, await assistant_env.thread()
    end = loop._end

    def stopped_meanwhile(turn, *args, **how):
        end(turn, *args, **how)
        assert hub.stop(turn.id) is True
    monkeypatch.setattr(loop, "_end", stopped_meanwhile)
    turn = await env.ask(FakeStreamingAI([calls(tool_use("a", "get_household", {})), last]), thread_id)

    assert (turn.status, turn.error, turn.partial_text) == ended
    assert turn.finished_at is not None and hub.running_count() == 0
    *_, (_, kind, data) = await env.events(turn.id)
    assert (kind, data["status"]) == ("done" if ended[0] == "done" else "error", ended[0])
    assert data["cost_usd_micros"] == turn.cost_usd_micros > 0
    messages = await transcript(env, thread_id)
    if ended[0] == "done":
        assert messages.pop()["content"] == last.content
    assert_sendable(messages)


PROPOSE = tool_use("p", "propose_cart", {
    "title": "Bestellung", "lines": [{"picnic_id": "s1", "count": 2, "reason": "leer"},
                                     {"picnic_id": "s2", "count": 1, "reason": "leer"},
                                     {"picnic_id": "weg", "count": 1, "reason": "leer"}]})


async def _products(env) -> None:
    async with env.sessions() as db:
        db.add_all([PicnicProduct(picnic_id="s1", name="Milch", last_price_cents=109),
                    PicnicProduct(picnic_id="s2", name="Tofu", last_price_cents=99999)])
        await db.commit()


async def _cards(env) -> list[AssistantProposal]:
    async with env.sessions() as db:
        return list(await db.scalars(select(AssistantProposal)))


@pytest.mark.parametrize("when", ["before", "after"])
async def test_a_stop_while_a_card_is_being_stored_leaves_a_card_claude_knows_of(assistant_env, monkeypatch, when):
    """Never a card on the page that Claude takes for one that was not made."""
    env, thread_id = assistant_env, await assistant_env.thread()
    await _products(env)
    commit, stopped = AsyncSession.commit, []

    async def stopped_meanwhile(self):
        cards = any(isinstance(row, AssistantProposal) for row in self.new)
        if cards and when == "before":
            stopped.append(hub.stop(1))
        await commit(self)
        if cards and when == "after":
            stopped.append(hub.stop(1))
            await asyncio.sleep(0)
    monkeypatch.setattr(AsyncSession, "commit", stopped_meanwhile)
    ai = FakeStreamingAI([calls(PROPOSE, tool_use("q", "get_cart", {})), answer()])
    turn = await env.ask(ai, thread_id)

    assert (turn.id, turn.status, stopped) == (1, "stopped", [True])
    [card] = await _cards(env)
    assert (card.status, card.tool_use_id) == ("pending", "p")
    events = [(kind, data.get("id")) for _, kind, data in await env.events(turn.id)]
    assert events[-1] == ("done", None) and events.count(("proposal", card.id)) == 1
    made, cut_off = results((await transcript(env, thread_id))[-1])
    assert made["is_error"] is False and json.loads(made["content"]) == {
        "proposal_id": card.id, "status": "wartet", "hinweis": proposals.HINT, "line_count": 2, "total_cents": 218,
        "unavailable": [{"picnic_id": "s2", "name": "Tofu"}],
        "rejected": [{"key": "weg", "why": "Das Picnic-Produkt weg ist nicht bekannt; es muss erst gesucht werden."}],
    }
    assert (cut_off["tool_use_id"], cut_off["content"], cut_off["is_error"]) == ("q", "Abgebrochen.", True)
    assert_sendable(await transcript(env, thread_id))


async def test_a_stop_before_a_card_is_stored_leaves_none(assistant_env, monkeypatch):
    env, thread_id = assistant_env, await assistant_env.thread()
    await _products(env)
    reading = asyncio.Event()

    async def never():
        reading.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(env.shop, "get_cart", never)
    turn_id = await env.start(FakeStreamingAI([calls(PROPOSE)]), thread_id)
    await reading.wait()
    hub.stop(turn_id)
    await hub.wait(turn_id)
    assert await _cards(env) == []
    assert [r["content"] for r in results((await transcript(env, thread_id))[-1])] == ["Abgebrochen."]
    assert "proposal" not in [kind for _, kind, _ in await env.events(turn_id)]


async def test_a_restart_right_after_a_card_was_stored_does_not_deny_it(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    async with env.sessions() as db:
        turn = await loop.add_question(db, thread_id=thread_id, text="Milch!", author="", now=NOW)
        await append_message(db, thread_id=thread_id, turn_id=turn.id, role="assistant",
                             content=[tool_use("p", "propose_restock_rule", {}), tool_use("q", "get_cart", {})])
        db.add(AssistantProposal(
            thread_id=thread_id, turn_id=turn.id, tool_use_id="p", kind="rule", status="pending",
            payload={"name": "Milch", "before": None}, expires_at=NOW + timedelta(days=1)))
        await db.commit()
        assert await loop.recover_interrupted_turns(db) == 1
    made, cut_off = results((await transcript(env, thread_id))[-1])
    assert (json.loads(made["content"])["proposal_id"], made["is_error"]) == (1, False)
    assert (cut_off["content"], cut_off["is_error"]) == ("Abgebrochen.", True)


async def test_a_stop_while_a_round_is_being_saved_does_not_show_its_text_twice(assistant_env, monkeypatch):
    """The round is in the database, but the stop comes before the answer knows."""
    env, thread_id = assistant_env, await assistant_env.thread()
    append, commit, saving = loop.append_message, AsyncSession.commit, []

    async def noted(db, **message):
        if message["role"] == "assistant" and not message.get("synthetic"):
            saving.append(message["turn_id"])
        return await append(db, **message)

    async def then_stop(self):
        await commit(self)
        if saving and hub.stop(saving.pop()):
            await asyncio.sleep(0)
    monkeypatch.setattr(loop, "append_message", noted)
    monkeypatch.setattr(AsyncSession, "commit", then_stop)
    ai = FakeStreamingAI([calls(text("Moment."), tool_use("a", "get_household", {}))])
    turn = await env.ask(ai, thread_id)
    assert (turn.status, turn.partial_text) == ("stopped", "")
    assert [item["type"] for item in await shown(env, thread_id)] == ["question", "tools", "answer"]
    assert_sendable(await transcript(env, thread_id))


async def test_an_answer_that_cannot_be_saved_has_failed(assistant_env, monkeypatch):
    env, thread_id = assistant_env, await assistant_env.thread()
    append = loop.append_message

    async def fails(db, **message):
        if message["role"] == "assistant" and not message.get("synthetic"):
            raise InterfaceError("INSERT", None, Exception("connection is closed"))
        return await append(db, **message)
    monkeypatch.setattr(loop, "append_message", fails)
    turn = await env.ask(FakeStreamingAI([answer("Zwei Packungen.")]), thread_id)
    assert (turn.status, turn.error, turn.partial_text) == ("failed", UNEXPECTED, "Zwei Packungen.")
    assert_sendable(await transcript(env, thread_id))


async def test_interrupted_turns_are_failed_on_startup(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    done = await env.ask(FakeStreamingAI([answer()]), thread_id)
    async with env.sessions() as db:
        turn = await loop.add_question(db, thread_id=thread_id, text="Und?", author="", now=NOW)
        await append_message(db, thread_id=thread_id, turn_id=turn.id, role="assistant",
                             content=[tool_use("a", "get_cart", {}), tool_use("b", "get_orders", {})])
        await db.commit()

    async with env.sessions() as db:
        assert await loop.recover_interrupted_turns(db) == 1
    async with env.sessions() as db:
        assert await loop.recover_interrupted_turns(db) == 0

    turn = await env.turn(turn.id)
    assert (turn.status, turn.error) == (
        "failed", "Unterbrochen, weil das Add-on neu gestartet wurde.")
    assert turn.finished_at is not None and (await env.turn(done.id)).status == "done"
    messages = await transcript(env, thread_id)
    assert [(r["tool_use_id"], r["content"], r["is_error"]) for r in results(messages[-1])] == [
        ("a", "Abgebrochen.", True), ("b", "Abgebrochen.", True)]
    assert_sendable(messages)


async def test_only_turns_nobody_answers_are_interrupted(assistant_env):
    """Asked for in the middle of the day too, when somebody opens a conversation."""
    env, thread_id = assistant_env, await assistant_env.thread()
    go = asyncio.Event()
    running = await env.start(FakeStreamingAI([answer(hold=go)]), thread_id)
    lost = await env.thread()
    async with env.sessions() as db:
        turn = await loop.add_question(db, thread_id=lost, text="Und?", author="", now=NOW)
        await db.commit()
        assert await loop.recover_interrupted_turns(db) == 1
    assert (await env.turn(turn.id)).status == "failed"
    assert (await env.turn(running)).status == "running"
    go.set()
    await hub.wait(running)
    assert (await env.turn(running)).status == "done"


async def test_ending_a_lost_turn_leaves_the_calls_of_the_next_answer_alone(assistant_env, monkeypatch):
    """The end of the first could not be written, and somebody has asked again."""
    waiting, go = asyncio.Event(), asyncio.Event()

    async def waits(ctx, args):
        waiting.set()
        await go.wait()
        return {}
    replace_tool(monkeypatch, "get_orders", waits)
    env, thread_id = assistant_env, await assistant_env.thread()
    async with env.sessions() as db:
        lost = await loop.add_question(db, thread_id=thread_id, text="Eins", author="", now=NOW)
        await db.commit()
    ai = FakeStreamingAI([calls(tool_use("a", "get_orders", {})), answer()])
    turn_id = await env.start(ai, thread_id, "Zwei")
    await waiting.wait()
    async with env.sessions() as db:
        assert await loop.recover_interrupted_turns(db) == 1
    go.set()
    await hub.wait(turn_id)
    assert [(await env.turn(each)).status for each in (lost.id, turn_id)] == ["failed", "done"]
    [result] = results(ai.requests[1]["messages"][-1])
    assert (result["content"], result["is_error"]) == ("{}", False)
    assert_sendable(ai.requests[1]["messages"])


async def test_a_question_that_is_just_being_asked_is_not_interrupted(assistant_env):
    """Between the commit of the question and the start of its answer."""
    env, thread_id = assistant_env, await assistant_env.thread()
    async with hub.deciding, env.sessions() as db:
        turn = await loop.add_question(db, thread_id=thread_id, text="Und?", author="", now=NOW)
        await db.commit()

        async def look():
            async with env.sessions() as other:
                return await loop.recover_interrupted_turns(other)
        looking = asyncio.create_task(look())
        await asyncio.sleep(0.05)
        hub.start(turn.id, thread_id, loop.run_turn(
            turn.id, client=FakeStreamingAI([answer()]), session_factory=env.sessions,
            picnic=env.picnic, readonly=env.readonly))
    assert await looking == 0
    await hub.wait(turn.id)
    assert (await env.turn(turn.id)).status == "done"


async def test_the_end_of_the_addon_ends_the_answers_and_says_why(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    turn_id = await env.start(FakeStreamingAI([answer("Ich rechne", hold=asyncio.Event())]), thread_id)
    async with asyncio.timeout(5):
        async for _, kind, _ in hub.subscribe(turn_id, 0):
            if kind == "text":
                break
        await hub.close()
    turn = await env.turn(turn_id)
    assert (turn.status, turn.error, turn.partial_text[:5]) == (
        "failed", "Unterbrochen, weil das Add-on neu gestartet wurde.", "Ich r")
    assert (await env.events(turn_id))[-1][1] == "error" and hub.running_count() == 0


async def test_the_start_of_the_addon_ends_turns_when_the_database_is_back(assistant_env, monkeypatch):
    env, thread_id = assistant_env, await assistant_env.thread()
    async with env.sessions() as db:
        turn = await loop.add_question(db, thread_id=thread_id, text="Und?", author="", now=NOW)
        await db.commit()
    pauses, sessions = [], [None, env.sessions]

    async def no_pause(seconds):
        pauses.append(seconds)
    monkeypatch.setattr(cart_fill, "_sleep", no_pause)
    await loop.end_interrupted_turns(lambda: sessions.pop(0)())
    assert (await env.turn(turn.id)).status == "failed" and pauses == [1]


async def test_a_question_closes_what_a_lost_answer_left_open(assistant_env):
    """The database was away when the answer ended: nobody closed its calls."""
    env, thread_id = assistant_env, await assistant_env.thread()
    async with env.sessions() as db:
        turn = await loop.add_question(db, thread_id=thread_id, text="Eins", author="", now=NOW)
        await append_message(db, thread_id=thread_id, turn_id=turn.id, role="assistant",
                             content=[tool_use("a", "get_cart", {})])
        await db.commit()
    ai = FakeStreamingAI([answer()])
    await env.ask(ai, thread_id, "Zwei")
    assert_sendable(ai.requests[0]["messages"])
    assert "abgebrochen" in ai.requests[0]["messages"][-1]["content"][-2]["text"]


# --- Decided cards ---


async def test_decided_proposals_are_reported_once_in_the_next_question(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    turn = await env.ask(FakeStreamingAI([answer()]), thread_id)
    lines = [{"picnic_id": "s1", "name": "Vollmilch"}, {"picnic_id": "s2", "name": "Hafermilch"}]
    cart_result = {"summary": "1 von 2 im Warenkorb · Korb jetzt 58,40 €", "lines": [
        {"key": "s1", "ok": True, "message": "hinzugefügt"},
        {"key": "s2", "ok": False, "message": "nicht lieferbar"}]}
    entries = [{"title": "Shakshuka", "day": "2026-12-23", "slot": "abend"}]
    change = {"barcode": "42", "name": "Reis"}
    cards = [
        ("cart", "partial", {"title": "x", "lines": lines}, cart_result),
        ("plan", "failed", {"summary": "x", "entries": entries}, {"summary": "0 von 1 im Wochenplan.", "lines": [
            {"key": "0", "ok": False, "message": "Das Gericht gibt es nicht mehr."}]}),
        ("stock", "done", {"summary": "x", "changes": [change]}, {"summary": "1 von 1 geändert.", "lines": [
            {"key": "42", "ok": True, "message": "Jetzt 0."}]}),
        ("rule", "dismissed", {"name": "Reis"}, None),
        ("cart", "pending", {"title": "x", "lines": lines}, {"summary": "Gerade wird bestellt", "lines": []}),
        ("cart", "superseded", {"title": "x", "lines": lines}, None),
        ("cart", "expired", {"title": "x", "lines": lines}, None),
    ]
    async with env.sessions() as db:
        rows = [AssistantProposal(thread_id=thread_id, turn_id=turn.id, tool_use_id="a", kind=kind,
                                  status=status, payload=payload, result=result, expires_at=NOW)
                for kind, status, payload, result in cards]
        db.add_all(rows)
        await db.commit()
        cart, plan, stock, rule = (row.id for row in rows[:4])

    ai = FakeStreamingAI([answer(), answer()])
    await env.ask(ai, thread_id, "Und jetzt?")
    await env.ask(ai, thread_id, "Und nun?")

    first, second = (request["messages"][-1]["content"][0]["text"] for request in ai.requests)
    assert first.splitlines()[1:] == [
        f"Ergebnis von Vorschlag {cart} (Warenkorb): 1 von 2 im Warenkorb · Korb jetzt 58,40 €; "
        "Hafermilch: nicht lieferbar.",
        f"Ergebnis von Vorschlag {plan} (Wochenplan): 0 von 1 im Wochenplan; "
        "Shakshuka (2026-12-23 abend): Das Gericht gibt es nicht mehr.",
        f"Ergebnis von Vorschlag {stock} (Bestand): 1 von 1 geändert.",
        f"Ergebnis von Vorschlag {rule} (Nachkauf-Regel): verworfen.",
    ]
    assert "Vorschlag" not in second
    async with env.sessions() as db:
        reported = (await db.scalars(select(AssistantProposal).order_by(AssistantProposal.id))).all()
        assert [row.reported_at for row in reported] == [NOW] * 4 + [None] * 3


async def test_what_became_of_a_card_is_told_in_few_words(assistant_env):
    """Names and messages come from Picnic and from people: no novel gets in that way."""
    env, thread_id = assistant_env, await assistant_env.thread()
    turn = await env.ask(FakeStreamingAI([answer()]), thread_id)
    lines = [{"picnic_id": "s1", "name": "N" * 500}]
    result = {"summary": "Z " * 500, "lines": [{"key": "s1", "ok": False, "message": "M" * 5000}]}
    async with env.sessions() as db:
        db.add(AssistantProposal(thread_id=thread_id, turn_id=turn.id, tool_use_id="a", kind="cart",
                                 status="failed", payload={"title": "x", "lines": lines}, result=result,
                                 expires_at=NOW))
        await db.commit()
    ai = FakeStreamingAI([answer()])
    await env.ask(ai, thread_id, "Und jetzt?")
    _, told = ai.requests[0]["messages"][-1]["content"][0]["text"].splitlines()
    assert re.fullmatch(r"Ergebnis von Vorschlag \d+ \(Warenkorb\): (Z )+Z?…; N{79}…: M{199}…\.", told)
    assert len(told) < 550


# --- What the page shows ---


async def test_display_items_tell_each_turn_in_order(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    ai = FakeStreamingAI([
        FakeResponse([thinking(), thinking("Ich sehe nach."), text("Moment."), text("Gleich."),
                      tool_use("a", "run_select", SELECT), tool_use("b", "nix", {})], "tool_use"),
        calls(tool_use("c", "run_select", SELECT)),
        answer("**Zwei** Packungen."), FakeResponse([], "refusal"),
        FakeResponse([text("Eins."), text("Zwei.")], "max_tokens"),
    ])
    first = await env.ask(ai, thread_id, "Reis?", author="Sam")
    second = await env.ask(ai, thread_id, "Und?", author="Chris")
    of_first = {"turn_id": first.id, "status": "done", "cost_usd_micros": first.cost_usd_micros}
    of_second = {"turn_id": second.id, "status": "refused", "cost_usd_micros": second.cost_usd_micros}
    assert await shown(env, thread_id) == [
        of_first | {"type": "question", "text": "Reis?", "author": "Sam"},
        of_first | {"type": "tools", "labels": ["Datenbank", "nix"]},
        of_first | {"type": "notes", "notes": ["Ich sehe nach."]},
        of_first | {"type": "answer", "text": "Moment.\n\nGleich.\n\n**Zwei** Packungen."},
        of_second | {"type": "question", "text": "Und?", "author": "Chris"},
        of_second | {"type": "error", "text": "Claude hat die Anfrage abgelehnt."},
    ]
    # Live, the texts are kept apart the same way, and in what is left of a broken answer.
    assert said(await env.events(first.id)) == "Moment.\n\nGleich.\n\n**Zwei** Packungen."
    third = await env.ask(ai, thread_id, "Und jetzt?")
    assert said(await env.events(third.id)) == third.partial_text == "Eins.\n\nZwei."


async def test_the_apis_own_words_for_an_interruption_are_no_note(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    ai = FakeStreamingAI([
        calls(thinking("This is what I do."), thinking(INTERRUPTED), tool_use("a", "get_household", {})),
        FakeResponse([thinking(INTERRUPTED)], "max_tokens"),
    ])
    turn = await env.ask(ai, thread_id)
    status = [data["text"] for _, kind, data in await env.events(turn.id) if kind == "status"]
    assert status[-1] == "This is what I do." and not any("interr" in told for told in status)
    assert [item["notes"] for item in await shown(env, thread_id) if item["type"] == "notes"] == [
        ["This is what I do."]]
    # What goes back to Claude is not touched.
    assert thinking(INTERRUPTED) in (await transcript(env, thread_id))[3]["content"]


# --- The hub ---


async def test_hub_replays_events_after_an_id():
    hub = TurnHub()
    assert [hub.emit(7, "text", {"text": "a"}), hub.emit(7, "text", {"text": "b"}),
            hub.emit(7, "done", {"status": "done"})] == [1, 2, 3]
    assert [event async for event in hub.subscribe(7, after=1)] == [
        (2, "text", {"text": "b"}), (3, "done", {"status": "done"})]
    assert [event async for event in hub.subscribe(7, after=3)] == []
    assert [event async for event in hub.subscribe(8, after=0)] == []
    hub.emit(7, "text", {"text": "too late"})
    assert len([event async for event in hub.subscribe(7, after=0)]) == 3


async def test_hub_tells_every_listener_as_it_happens():
    hub, go = TurnHub(), asyncio.Event()

    async def turn():
        hub.emit(1, "text", {"text": "a"})
        await go.wait()
        hub.emit(1, "text", {"text": "b"})
        hub.emit(1, "done", {})

    async def listen(after):
        return [number async for number, _, _ in hub.subscribe(1, after)]
    hub.start(1, 5, turn())
    listeners = [asyncio.create_task(listen(after)) for after in (0, 1, 0)]
    await asyncio.sleep(0)
    assert hub.running_in_thread(5) == 1 and hub.running_in_thread(6) is None
    go.set()
    assert await asyncio.gather(*listeners) == [[1, 2, 3], [2, 3], [1, 2, 3]]
    await hub.wait(1)
    await hub.wait(99)  # nobody knows it: nothing to wait for


async def test_hub_starts_anew_for_an_id_it_never_gave():
    hub = TurnHub()
    hub.emit(7, "text", {})
    hub.emit(7, "done", {})
    for after in (-1, 3, 10**30):
        assert [number async for number, _, _ in hub.subscribe(7, after)] == [1, 2]


async def test_hub_says_when_nothing_happens():
    hub = TurnHub()
    hub.emit(1, "text", {"text": "a"})
    heard = []
    async with asyncio.timeout(5):
        async for event in hub.subscribe(1, 0, idle_s=0.01):
            heard.append(event and event[:2])
            if heard.count(None) == 2:
                hub.emit(1, "done", {})
    assert heard == [(1, "text"), None, None, (2, "done")]


async def test_hub_forgets_a_turn_some_time_after_its_end(monkeypatch):
    monkeypatch.setattr(hub_module, "HUB_KEEP_S", 0.01)
    hub = TurnHub()
    hub.emit(1, "text", {})
    hub.emit(2, "text", {})
    hub.emit(1, "done", {})
    await asyncio.sleep(0.05)
    assert [event async for event in hub.subscribe(1, 0)] == []
    hub.emit(2, "done", {})
    assert len([event async for event in hub.subscribe(2, 0)]) == 2


async def test_hub_starts_a_turn_anew_when_its_id_comes_again(monkeypatch):
    monkeypatch.setattr(hub_module, "HUB_KEEP_S", 0.02)
    hub, go = TurnHub(), asyncio.Event()

    async def turn(text):
        hub.emit(1, "text", {"text": text})
        await go.wait()
        hub.emit(1, "done", {})
    go.set()
    hub.start(1, 5, turn("alt"))
    await hub.wait(1)
    go.clear()
    hub.start(1, 6, turn("neu"))
    await asyncio.sleep(0.05)       # the old one is forgotten now, but not the new one
    assert hub.running_in_thread(6) == 1 and hub.running_in_thread(5) is None
    go.set()
    assert [event async for event in hub.subscribe(1, 0)] == [(1, "text", {"text": "neu"}), (2, "done", {})]


async def test_a_turn_that_breaks_down_still_ends_for_the_page(caplog):
    hub = TurnHub()

    async def turn():
        raise RuntimeError("database away")
    hub.start(1, 5, turn())
    async with asyncio.timeout(5):
        events = [event async for event in hub.subscribe(1, 0)]
    assert events == [(1, "error", {"message": UNEXPECTED, "status": "failed", "cost_usd_micros": 0})]
    assert "database away" in caplog.text
    await hub.wait(1)
    assert hub.running_count() == 0


async def test_a_second_stop_does_not_cut_off_the_tidying_up():
    hub, tidying, tidy = TurnHub(), asyncio.Event(), asyncio.Event()

    async def turn():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            tidying.set()
            await tidy.wait()
            hub.emit(1, "done", {"status": "stopped"})
            raise
    hub.start(1, 5, turn())
    assert hub.stop(1) is True
    await tidying.wait()
    assert hub.stop(1) is True and hub.running_count() == 1
    await asyncio.sleep(0)
    tidy.set()
    await hub.wait(1)
    assert [event async for event in hub.subscribe(1, 0)] == [(1, "done", {"status": "stopped"})]
    assert hub.stop(1) is False and hub.stop(2) is False


# --- Cost ---


def _usage(**counts):
    return anthropic.types.beta.BetaUsage.model_validate(counts)


def test_cost_is_estimated_from_usage():
    mtok = 1_000_000
    assert loop.cost_usd_micros(_usage(input_tokens=mtok, output_tokens=0)) == PRICE_INPUT * mtok
    assert loop.cost_usd_micros(_usage(input_tokens=0, output_tokens=mtok)) == PRICE_OUTPUT * mtok
    assert loop.cost_usd_micros(
        _usage(input_tokens=0, output_tokens=0, cache_read_input_tokens=mtok)) == PRICE_CACHE_READ * mtok
    written = {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 3 * mtok}
    assert loop.cost_usd_micros(_usage(**written)) == 3 * PRICE_CACHE_WRITE_5M * mtok
    assert loop.cost_usd_micros(_usage(**written, cache_creation={
        "ephemeral_5m_input_tokens": mtok, "ephemeral_1h_input_tokens": 2 * mtok,
    })) == (PRICE_CACHE_WRITE_5M + 2 * PRICE_CACHE_WRITE_1H) * mtok
    assert loop.cost_usd_micros(_usage(input_tokens=1, output_tokens=1, cache_read_input_tokens=3)) == 25


async def test_a_declined_attempt_counts_too(assistant_env):
    """The top of `usage` has only the attempt that answered; `iterations` has all."""
    env, thread_id = assistant_env, await assistant_env.thread()
    attempt = {"input_tokens": 100, "output_tokens": 10, "cache_read_input_tokens": 0,
               "cache_creation_input_tokens": 0}
    turn = await env.ask(FakeStreamingAI([FakeResponse([fallback(), text("Ja.")], usage=attempt | {
        "iterations": [attempt | {"type": "message", "model": MODEL},
                       attempt | {"type": "fallback_message", "model": "claude-opus-4-8",
                                  "output_tokens": 30}],
    })]), thread_id)
    assert (turn.input_tokens, turn.output_tokens) == (200, 40)
    assert turn.cost_usd_micros == 200 * PRICE_INPUT + 40 * PRICE_OUTPUT
    assert (await env.get_thread(thread_id)).last_input_tokens == 100


# --- The real SDK, over a connection that ends here ---


class Wire:
    """Answers each request with the next of `answers`, as server-sent events."""

    def __init__(self, answers: list[bytes]) -> None:
        self.answers, self.requests = list(answers), []

    def client(self) -> anthropic.AsyncAnthropic:
        return anthropic.AsyncAnthropic(
            api_key="test", max_retries=0,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(self._answer)),
        )

    def _answer(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                               content=self.answers.pop(0))


@pytest.mark.filterwarnings("error")
async def test_the_real_sdk_takes_the_request_and_its_events_are_understood(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    first = [thinking(), thinking("Ich zähle nach."), text("Moment."), tool_use("a", "run_select", SELECT)]
    wire = Wire([FakeResponse(first, "tool_use").sse(),
                 FakeResponse([thinking(), fallback(), text("Niemand.")]).sse()])

    turn = await env.ask(wire.client(), thread_id)

    assert (turn.status, turn.models) == ("done", f"{MODEL}, claude-opus-4-8")
    assert turn.input_tokens == 200 and turn.output_tokens == 40
    events = await env.events(turn.id)
    assert said(events) == "Moment.\n\nNiemand."
    assert [data["text"] for _, kind, data in events if kind == "status"][-1] == "Ich zähle nach."
    one, two = wire.requests
    assert set(one.headers["anthropic-beta"].split(",")) == {
        "server-side-fallback-2026-07-01", "thinking-display-updates-2026-08-18",
        "thinking-binding-controls-2026-08-01", "context-management-2025-06-27"}
    body = json.loads(two.content)
    assert body["messages"][3] == {"role": "assistant", "content": first}  # sent back as it came
    assert (await env.messages(thread_id))[-1].content == [fallback(), text("Niemand.")]
    wanted = loop.build_request(body["messages"], final_round=False)
    betas = wanted.pop("betas")
    assert len(betas) == 4 and body == wanted | {"stream": True}


@pytest.mark.parametrize("written", ['["Reis"]', "7"])
async def test_tool_input_that_is_no_object_does_not_spoil_the_thread(assistant_env, written):
    """The API takes only an object back as `input`."""
    env, thread_id = assistant_env, await assistant_env.thread()
    wire = Wire([calls(tool_use("a", "get_cart", written)).sse(), answer().sse()])
    turn = await env.ask(wire.client(), thread_id)
    assert turn.status == "done"
    messages = json.loads(wire.requests[1].content)["messages"]
    assert messages[3]["content"][0]["input"] == {}
    (result,) = results(messages[4])
    assert result["is_error"] and result["content"].startswith("INVALID_JSON:")
    assert written.strip('[]"') in result["content"]


async def test_the_real_sdk_reports_an_error_inside_the_stream(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    begun = b"\n\n".join(answer("Zwei Packungen").sse().split(b"\n\n")[:3])
    error = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
    wire = Wire([begun + f"\n\nevent: error\ndata: {json.dumps(error)}\n\n".encode()])
    turn = await env.ask(wire.client(), thread_id)
    assert (turn.status, turn.error, turn.partial_text) == ("failed", BUSY, "Zwei Pa")


async def test_the_real_sdk_and_input_nobody_can_read(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    wire = Wire([calls(tool_use("a", "get_cart", "{]")).sse(), answer().sse()])
    turn = await env.ask(wire.client(), thread_id)
    assert turn.status == "done" and len(wire.requests) == 2
    assert (turn.input_tokens, turn.output_tokens) == (200, 21)


# --- Odds and ends ---


async def test_a_tool_error_is_told_as_it_is(assistant_env, monkeypatch):
    async def refuses(ctx, args):
        raise ToolError("Picnic macht gerade Pause.")
    replace_tool(monkeypatch, "get_cart", refuses)
    env, thread_id = assistant_env, await assistant_env.thread()
    ai = FakeStreamingAI([calls(tool_use("a", "get_cart", {})), answer()])
    await env.ask(ai, thread_id)
    assert results(ai.requests[1]["messages"][-1]) == [{
        "type": "tool_result", "tool_use_id": "a", "content": "Picnic macht gerade Pause.",
        "is_error": True}]


async def test_a_deleted_thread_ends_its_answer(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    hold = asyncio.Event()
    turn_id = await env.start(FakeStreamingAI([answer(hold=hold)]), thread_id)
    async with TestingSessionLocal() as db:
        await db.delete(await db.get_one(AssistantTurn, turn_id))
        await db.commit()
    hold.set()
    await hub.wait(turn_id)
    assert (await env.events(turn_id))[-1][1] == "error"
