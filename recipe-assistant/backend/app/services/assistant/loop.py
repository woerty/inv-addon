"""One answer of the assistant, from the question to its end.

A question starts a turn. Its answer runs in the background in rounds: ask Claude,
show the page what comes, run the tools it calls, give it all their results, ask
again. Each round is saved as it ends, so whatever happens then (a stop, an error,
a restart) the protocol can be sent again with the next question.

What the page is told meanwhile, as events of the hub (type and data):

- status {text}: what Claude says between two looks, from its beginning each time.
- tool {name, label, phase, detail}: `start` while Claude writes the call, `run` with the
  word searched for or what a query is for as `detail`, `end`. A call can begin and never run.
- text {text}: the next piece of the answer.
- reset {text}: what the page has of the answer is to be replaced by this, as the rest
  is not kept.
- proposal: a card, as proposals.card has it.
- done {status, cost_usd_micros} or error {message, status, cost_usd_micros}: the end.

How a turn ends, by `status`:

- done: Claude has answered.
- stopped: a person stopped it, or HARD_LIMIT_S was over.
- refused: Claude declined; nothing of that answer is kept.
- failed: anything else; `error` says what, in German.

Of an answer that broke off, the text seen so far is kept as the turn's `partial_text`,
for the page only: it never becomes part of the protocol.

An answer that takes long ends in two steps: near a limit Claude is told that one round
with tools is left, so that it can still put its card on the table, and the round after
that has none.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import datetime

import anthropic
from anthropic.types.beta import BetaMessage, BetaUsage
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.models.assistant import AssistantProposal, AssistantThread, AssistantTurn
from app.services.ai_json import (
    FALLBACK_BETA,
    MODEL,
    NO_ANSWER,
    REFUSED,
    TOO_LONG,
    AIError,
    to_ai_error,
)
from app.services.assistant.cart_fill import written
from app.services.assistant.context import ToolContext, TurnBudget, storable, utc_now, whole
from app.services.assistant.hub import UNEXPECTED, hub
from app.services.assistant.limits import (
    CLEAR_AT_LEAST_TOKENS,
    CLEAR_KEEP_TOOL_USES,
    CLEAR_TRIGGER_TOKENS,
    EFFORT,
    HARD_LIMIT_S,
    MAX_ROUNDS,
    MAX_TOKENS,
    OUTPUT_BUDGET,
    PRICE_CACHE_READ,
    PRICE_CACHE_WRITE_1H,
    PRICE_CACHE_WRITE_5M,
    PRICE_INPUT,
    PRICE_OUTPUT,
    SOFT_LIMIT_S,
)
from app.services.assistant.picnic_reads import AssistantPicnic, get_assistant_picnic
from app.services.assistant.prompt import context_text, system_blocks
from app.services.assistant.query import get_readonly_engine
from app.services.assistant.tools import label_of, run_tool, tool_definitions
from app.services.assistant.transcript import (
    add_user_blocks,
    append_message,
    apply_fallback_rules,
    close_open_tool_uses,
    is_note,
    load_transcript,
    open_tool_uses,
    text_of,
    tool_result,
    without_blank_text,
)

logger = logging.getLogger("assistant.loop")

LAST_TOOLS = "Es bleibt noch eine Runde mit Werkzeugen: Lege jetzt die Karte vor, falls eine nötig ist."
LIMIT_REACHED = "Grenze erreicht: Bitte antworte jetzt mit dem, was du hast."
RESTARTED = "Unterbrochen, weil das Add-on neu gestartet wurde."
#: Told to Claude with the next question, which may stand right below one of the limits.
CUT_SHORT = ("Die letzte Antwort wurde abgebrochen. Was dort über Grenzen und Runden stand, "
             "gilt nicht mehr.")

MAX_TITLE = 60
#: What Claude gets to read about a card: of its summary and of each message, and of each name.
MAX_TOLD = 200
MAX_TOLD_NAME = 80


# --- The question ---

_CARDS = {"cart": "Warenkorb", "plan": "Wochenplan", "stock": "Bestand", "rule": "Nachkauf-Regel"}


async def add_question(
    db: AsyncSession, *, thread_id: int, text: str, author: str, now: datetime
) -> AssistantTurn:
    """Write the question into the protocol and open its turn (`running`), for run_turn.

    The caller makes sure that no other answer runs in the thread, has nothing
    unsaved in `db`, and commits. `now` is naive UTC. ValueError for a blank question,
    before anything is written: the API would refuse the thread from then on.
    """
    text, author = storable(text), storable(author)
    if not text.strip():
        raise ValueError("the question is blank")
    previous = await db.scalar(
        select(AssistantTurn.status).where(AssistantTurn.thread_id == thread_id)
        .order_by(AssistantTurn.id.desc()).limit(1)
    )
    # First of all, as a tool that fails rolls the session back.
    household = await _household_call(db, thread_id, now) if previous is None else None

    thread = await db.get_one(AssistantThread, thread_id)
    turn = AssistantTurn(thread_id=thread_id, question=text, author=author, status="running",
                         started_at=now)
    db.add(turn)
    await db.flush()
    where = {"thread_id": thread_id, "turn_id": turn.id}

    await close_open_tool_uses(db, **where)  # normally there are none
    notes = [CUT_SHORT] if previous not in (None, "done") else []
    notes += await _decided_cards(db, thread_id, now)
    await add_user_blocks(db, **where, blocks=[
        {"type": "text", "text": context_text(now, author, notes)},
        {"type": "text", "text": text},
    ])
    if household is not None:
        # Written as if Claude had asked: it knows the household without spending a
        # round on it, and what people wrote about themselves stays a tool's result.
        called, answered = household
        await append_message(db, **where, role="assistant", content=[called], synthetic=True)
        await append_message(db, **where, role="user", content=[answered], synthetic=True)
        thread.title = " ".join(text.split())[:MAX_TITLE].rstrip()
    thread.updated_at = now
    await db.flush()
    return turn


async def _household_call(db: AsyncSession, thread_id: int, now: datetime) -> tuple[dict, dict]:
    use_id, name = f"toolu_household_{thread_id}", "get_household"
    ctx = ToolContext(
        db=db, thread_id=thread_id, turn_id=0, tool_use_id=use_id, picnic=get_assistant_picnic(),
        readonly=get_readonly_engine(), budget=TurnBudget(), now=now, emit=lambda type, data: None,
    )
    outcome = await run_tool(ctx, name, use_id, {})
    return ({"type": "tool_use", "id": use_id, "name": name, "input": {}},
            tool_result(use_id, outcome.content, outcome.is_error))


async def _decided_cards(db: AsyncSession, thread_id: int, now: datetime) -> list[str]:
    """What became of the thread's cards since the last question; each is told once."""
    cards = await db.scalars(
        select(AssistantProposal).where(
            AssistantProposal.thread_id == thread_id,
            AssistantProposal.reported_at.is_(None),
            AssistantProposal.status.in_(("done", "partial", "failed", "dismissed")),
        ).order_by(AssistantProposal.id)
    )
    told = []
    for p in cards:
        p.reported_at = now
        told.append(f"Ergebnis von Vorschlag {p.id} ({_CARDS[p.kind]}): {_outcome(p)}.")
    return told


def _outcome(p: AssistantProposal) -> str:
    """The summary and the lines that failed, on one line whatever a name has in it."""
    if p.status == "dismissed":
        return "verworfen"
    result = p.result or {}
    parts = [_short(result.get("summary") or p.status, MAX_TOLD)]
    parts += [f"{_line_name(p, line['key'])}: {_short(line['message'], MAX_TOLD)}"
              for line in result.get("lines", []) if not line["ok"]]
    return "; ".join(part.rstrip(".") for part in parts)


def _short(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _line_name(p: AssistantProposal, key: str) -> str:
    if p.kind == "plan":
        entry = p.payload["entries"][int(key)]
        return f"{_short(entry['title'], MAX_TOLD_NAME)} ({entry['day']} {entry['slot']})"
    named = {
        "cart": lambda: {line["picnic_id"]: line["name"] for line in p.payload["lines"]},
        "stock": lambda: {change["barcode"]: change["name"] for change in p.payload["changes"]},
        "rule": lambda: {key: p.payload["name"]},
    }[p.kind]()
    return _short(named.get(key, key), MAX_TOLD_NAME)


# --- The request ---


def build_request(transcript: list[dict], *, final_round: bool) -> dict:
    """The arguments of `client.beta.messages.stream` for one round."""
    request = {
        "model": MODEL,
        "max_tokens": MAX_TOKENS,
        "system": system_blocks(),
        "tools": tool_definitions(),
        "messages": transcript,
        # The model always thinks. "updates" shows what it says between two tool calls,
        # and hides the thinking itself. After an update of the add-on (another prompt,
        # other tools) an old thread loses its thinking instead of being refused.
        "thinking": {
            "type": "adaptive",
            "display": "updates",
            "block_binding": {"prefix_mismatch_behavior": "drop_block"},
        },
        "output_config": {"effort": EFFORT},
        # The end of the conversation, for the next round; the prefix has its own (system_blocks).
        "cache_control": {"type": "ephemeral"},
        "context_management": {"edits": [{
            "type": "clear_tool_uses_20250919",
            "trigger": {"type": "input_tokens", "value": CLEAR_TRIGGER_TOKENS},
            "keep": {"type": "tool_uses", "value": CLEAR_KEEP_TOOL_USES},
            "clear_at_least": {"type": "input_tokens", "value": CLEAR_AT_LEAST_TOKENS},
            "exclude_tools": ["get_household"],  # who must not eat what
        }]},
        "betas": [
            FALLBACK_BETA,
            "thinking-display-updates-2026-08-18",
            "thinking-binding-controls-2026-08-01",
            "context-management-2025-06-27",
        ],
        "fallbacks": "default",
    }
    if final_round:
        request["tool_choice"] = {"type": "none"}
    return request


# --- The cost ---


def _attempts(usage: BetaUsage) -> list:
    """When a model declined and another went on, `usage` itself has only the last
    attempt; each one is in `iterations`."""
    return usage.iterations if len(usage.iterations or ()) > 1 else [usage]


def cost_usd_micros(usage: BetaUsage) -> int:
    """Estimated, in millionths of a dollar: a fallback model may cost more or less.

    A dollar per million tokens is a millionth of a dollar per token.
    """
    total = 0.0
    for used in _attempts(usage):
        written = used.cache_creation_input_tokens or 0
        for_1h = used.cache_creation.ephemeral_1h_input_tokens if used.cache_creation else 0
        total += (used.input_tokens * PRICE_INPUT
                  + used.output_tokens * PRICE_OUTPUT
                  + (used.cache_read_input_tokens or 0) * PRICE_CACHE_READ
                  + for_1h * PRICE_CACHE_WRITE_1H
                  + (written - for_1h) * PRICE_CACHE_WRITE_5M)
    return round(total)


def _count(turn: AssistantTurn, thread: AssistantThread, answer: BetaMessage) -> None:
    usage = answer.usage
    for used in _attempts(usage):
        turn.input_tokens += used.input_tokens
        turn.output_tokens += used.output_tokens
        turn.cache_read_tokens += used.cache_read_input_tokens or 0
        turn.cache_write_tokens += used.cache_creation_input_tokens or 0
    turn.cost_usd_micros += cost_usd_micros(usage)
    models = dict.fromkeys([*filter(None, turn.models.split(", ")), answer.model])
    turn.models = ", ".join(models)
    thread.last_input_tokens = (usage.input_tokens + (usage.cache_read_input_tokens or 0)
                                + (usage.cache_creation_input_tokens or 0))


# --- The answer ---


async def run_turn(
    turn_id: int,
    *,
    client: anthropic.AsyncAnthropic,
    session_factory: async_sessionmaker[AsyncSession],
    picnic: AssistantPicnic | None,
    readonly: AsyncEngine,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Answer the question of this turn (see add_question), as a task of the hub.

    Always ends the turn in the database, then tells the hub `done` or `error`. A
    CancelledError goes on after that; everything else ends here, except when the
    end itself cannot be written.
    """
    answer = _Answer(turn_id, client, session_factory, picnic, readonly, clock)
    limit = asyncio.timeout(HARD_LIMIT_S)
    try:
        async with limit:
            await answer.run()
    except asyncio.CancelledError:
        if hub.closing:
            await answer.break_off("failed", RESTARTED)
        else:
            await answer.break_off("stopped")
        raise
    except Exception as exc:
        if isinstance(exc, TimeoutError) and limit.expired():
            await answer.break_off("stopped")
        elif error := exc if isinstance(exc, AIError) else to_ai_error(exc):
            await answer.break_off("failed", error.message)
        else:
            logger.exception("assistant turn %d failed", turn_id)
            await answer.break_off("failed", UNEXPECTED)
    else:
        answer.announce()


class _Answer:
    """One answer under way."""

    def __init__(self, turn_id: int, client: anthropic.AsyncAnthropic,
                 sessions: async_sessionmaker[AsyncSession], picnic: AssistantPicnic | None,
                 readonly: AsyncEngine, clock: Callable[[], float]) -> None:
        self.turn_id, self.client, self.sessions = turn_id, client, sessions
        self.picnic, self.readonly, self.clock = picnic, readonly, clock
        self.started = clock()
        self.budget = TurnBudget()
        #: The turn as last saved.
        self.turn: AssistantTurn | None = None
        #: The round under way, as far as it is not saved: text the page has seen, the
        #: block of text and the progress note being written, and results of the tools
        #: that have run.
        self.text = ""
        self.block = ""
        self.note = ""
        #: Another model has taken over since the last piece of text, and goes on with it.
        self.taken_over = False
        self.results: list[dict] = []
        #: The text of the rounds that are saved, as the page has it.
        self.kept = ""
        #: Requests so far, and the message the last one began with.
        self.asked = 0
        self.begun: BetaMessage | None = None
        #: A round was asked for twice; that is done once per answer.
        self.asked_again = False
        #: What Claude knows of the limits: "", LAST_TOOLS, then LIMIT_REACHED.
        self.warned = ""

    def tell(self, type: str, data: dict) -> None:
        hub.emit(self.turn_id, type, data)

    # --- Rounds ---

    async def run(self) -> None:
        async with self.sessions() as db:
            self.turn = await db.get_one(AssistantTurn, self.turn_id)
        while True:  # count_down brings the last round
            answer = await self.ask()
            content = without_blank_text(apply_fallback_rules(
                [block.to_dict(mode="json", warnings=False) for block in answer.content]
            ))
            calls = [dict(block) for block in content if block["type"] == "tool_use"]
            if answer.stop_reason != "tool_use" or not calls or self.warned == LIMIT_REACHED:
                await self.conclude(answer, content)
                return
            for block in content:
                if block["type"] == "tool_use" and not isinstance(block["input"], dict):
                    block["input"] = {}  # the API would not take the thread again
            await self.save(answer, content)
            await self.run_tools(calls)
            await self.reply(self.results)  # all in one message, as the API wants it
            self.results = []

    async def count_down(self) -> None:
        """Before each request, one that repeats another included: tell Claude, below the
        results, when it has one more round with tools, and in the next one that it has none."""
        if self.warned == LAST_TOOLS:
            self.warned = LIMIT_REACHED
        elif (self.asked + 2 >= MAX_ROUNDS
              or self.turn.output_tokens > OUTPUT_BUDGET
              or self.clock() - self.started > SOFT_LIMIT_S):
            self.warned = LAST_TOOLS
        else:
            return
        await self.reply([{"type": "text", "text": self.warned}])

    async def ask(self) -> BetaMessage:
        """Claude's next answer, shown as it comes."""
        while True:
            await self.count_down()
            async with self.sessions() as db:
                transcript = await load_transcript(db, self.turn.thread_id)
            request = build_request(transcript, final_round=self.warned == LIMIT_REACHED)
            self.asked += 1
            self.begun = None
            try:
                async with self.client.beta.messages.stream(**request) as stream:
                    async for event in stream:
                        self.show(event)
                    answer = await stream.get_final_message()
                if answer.input_transformations:
                    logger.info("turn %d: %d thinking blocks count no longer", self.turn_id,
                                len(answer.input_transformations))
                return answer
            except ValueError as exc:
                # The SDK could make nothing of the input of a tool, so there is no call to
                # answer with an error. The subclasses (something cannot be encoded or
                # validated) would only come again.
                if type(exc) is not ValueError:
                    raise
                logger.warning("turn %d: unreadable tool input: %s", self.turn_id, exc)
                if self.begun is not None:  # what it has cost, as far as anybody said
                    await self.save(self.begun, None)
                if self.asked_again or self.warned == LIMIT_REACHED:
                    raise AIError(NO_ANSWER, kind="empty") from exc
                self.asked_again = True
                self.take_back()

    def show(self, event) -> None:
        """Pass on one event of the stream. The SDK sends what the API sends, and after
        each delta one of its own (`text`, `thinking`, ...) that says the same again."""
        if event.type == "message_start":
            self.begun = event.message
        elif event.type == "content_block_start":
            block = event.content_block
            self.block = self.note = ""
            if block.type == "tool_use":
                self.tell("tool", {**_about(block.name), "phase": "start"})
            elif block.type == "fallback":
                self.taken_over = True
                logger.info("turn %d: %s declined, %s goes on", self.turn_id, block.from_.model,
                            block.to.model)
        elif event.type == "content_block_delta":
            if event.delta.type == "text_delta":
                self.say(event.delta.text)
            elif event.delta.type == "thinking_delta" and event.delta.thinking:
                self.note += event.delta.thinking
                if is_note(self.note):
                    self.tell("status", {"text": self.note})

    def say(self, more: str) -> None:
        """Show the next piece of a text block. A blank block is not kept, so nothing is
        shown before it has a word; two blocks are kept apart as in transcript.text_of."""
        begins = not self.block.strip()
        self.block += more
        if not self.block.strip():
            return
        if begins:
            more = self.block
            goes_on, self.taken_over = self.text and self.taken_over, False
            if self.text and not goes_on:
                self.text += "\n\n"
            if (self.text or self.kept) and not goes_on:
                self.tell("text", {"text": "\n\n"})
        self.text += more
        self.tell("text", {"text": more})

    def take_back(self) -> None:
        """Nothing of this round is kept, so the page drops what it has seen of it."""
        self.text = ""
        self.tell("reset", {"text": self.kept})

    async def run_tools(self, calls: list[dict]) -> None:
        """One after another: they share the session, and Picnic's patience."""
        async with self.sessions() as db:
            ctx = ToolContext(
                db=db, thread_id=self.turn.thread_id, turn_id=self.turn_id, tool_use_id="",
                picnic=self.picnic, readonly=self.readonly, budget=self.budget, now=utc_now(),
                emit=self.tell,
            )
            for call in calls:
                about = _about(call["name"])
                self.tell("tool", {**about, "phase": "run", "detail": _detail(call["name"], call["input"])})
                outcome = await run_tool(ctx, call["name"], call["id"], call["input"])
                self.results.append(tool_result(call["id"], outcome.content, outcome.is_error))
                self.tell("tool", {**about, "phase": "end"})

    # --- What is kept ---

    @whole
    async def save(self, answer: BetaMessage, content: list[dict] | None,
                   status: str | None = None, error: str = "") -> None:
        """What the round cost, its `content` if it goes into the protocol, and with
        `status` the end of the turn: all or nothing."""
        async with self.sessions() as db:
            turn = await db.get_one(AssistantTurn, self.turn_id)
            thread = await db.get_one(AssistantThread, turn.thread_id)
            _count(turn, thread, answer)
            if content is not None:
                await append_message(db, thread_id=thread.id, turn_id=turn.id, role="assistant",
                                     content=content)
            if status is not None:
                _end(turn, status, error, partial="" if content is not None else self.text)
                thread.updated_at = turn.finished_at
            await db.commit()
            self.turn = turn
            if content is not None:
                self.kept = "\n\n".join(filter(None, (self.kept, self.text)))
                self.text = ""

    @whole
    async def reply(self, blocks: list[dict]) -> None:
        """What Claude gets to read next; it goes below what it has not answered yet."""
        async with self.sessions() as db:
            await add_user_blocks(db, thread_id=self.turn.thread_id, turn_id=self.turn_id,
                                  blocks=blocks)
            await db.commit()

    async def conclude(self, answer: BetaMessage, content: list[dict]) -> None:
        """The last round has come to its end, one way or another."""
        if answer.stop_reason == "end_turn" and text_of(content):
            await self.save(answer, content, "done")
        elif answer.stop_reason == "refusal":
            logger.info("turn %d refused: %s", self.turn_id, answer.stop_details)
            if self.text:
                self.take_back()
            await self.save(answer, None, "refused", REFUSED)
        elif answer.stop_reason == "max_tokens":
            await self.save(answer, None, "failed", TOO_LONG)
        else:
            logger.warning("turn %d: no answer, stop_reason %s", self.turn_id, answer.stop_reason)
            await self.save(answer, None, "failed", NO_ANSWER)

    @whole
    async def break_off(self, status: str, error: str = "") -> None:
        """End the turn from outside, leave the protocol so that it can be sent, and
        announce it. A turn that has ended by itself meanwhile stays as it is."""
        async with self.sessions() as db:
            self.turn = turn = await db.get(AssistantTurn, self.turn_id)
            if turn is not None and turn.status == "running":
                where = {"thread_id": turn.thread_id, "turn_id": turn.id}
                still_open = await open_tool_uses(db, turn.thread_id)
                if ready := [r for r in self.results if r["tool_use_id"] in still_open]:
                    await add_user_blocks(db, **where, blocks=ready)
                await close_open_tool_uses(db, **where)
                _end(turn, status, error, partial=self.text)
                thread = await db.get_one(AssistantThread, turn.thread_id)
                thread.updated_at = turn.finished_at
                await db.commit()
        self.announce()

    def announce(self) -> None:
        """Tell the page how it ended, as the database has it."""
        turn = self.turn
        if turn is None:  # deleted meanwhile
            self.tell("error", {"message": UNEXPECTED, "status": "failed", "cost_usd_micros": 0})
            return
        logger.info("turn %d %s: %d in, %d out, %d cached, %.3f $", turn.id, turn.status,
                    turn.input_tokens, turn.output_tokens, turn.cache_read_tokens,
                    turn.cost_usd_micros / 1e6)
        ended = {"status": turn.status, "cost_usd_micros": turn.cost_usd_micros}
        if turn.status in ("done", "stopped"):
            self.tell("done", ended)
        else:
            self.tell("error", {"message": turn.error, **ended})


def _about(name: str) -> dict:
    return {"name": name, "label": label_of(name)}


#: The only parts of a call's input that leave the server: a word to search for, and in
#: words what a query is for.
_DETAIL = {"search_picnic": "query", "run_select": "purpose"}


def _detail(name: str, given: object) -> str:
    written = given.get(_DETAIL.get(name)) if isinstance(given, dict) else None
    return storable(written)[:100] if isinstance(written, str) else ""


def _end(turn: AssistantTurn, status: str, error: str, partial: str = "") -> None:
    turn.status, turn.error, turn.partial_text = status, error, storable(partial)
    turn.finished_at = utc_now()


async def recover_interrupted_turns(db: AsyncSession) -> int:
    """End the turns that are `running` without an answer under way: the last run of the
    add-on did not finish them, or could not write their end. Whoever reads a conversation
    calls this first, with nothing pending in `db`: it commits. Not with hub.deciding held."""
    async def left_over() -> list[AssistantTurn]:
        return list(await db.scalars(
            select(AssistantTurn).where(
                AssistantTurn.status == "running", AssistantTurn.id.not_in(hub.running_turns())
            ).order_by(AssistantTurn.id)
        ))
    if not await left_over():
        return 0
    async with hub.deciding:  # a question may just be on its way to its answer
        turns = await left_over()
        for turn in turns:
            if hub.running_in_thread(turn.thread_id) is None:  # else the open calls are its own
                await close_open_tool_uses(db, turn.thread_id, turn.id)
            _end(turn, "failed", RESTARTED)
        await db.commit()
    return len(turns)


async def end_interrupted_turns(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """The same at the start of the add-on, when the database may not be up yet. Never raises."""
    async def end() -> None:
        async with session_factory() as db:
            await recover_interrupted_turns(db)

    await written("turns left over from the last run could not be ended", end)
