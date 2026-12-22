"""Stand-ins for everything an answer of the assistant needs: Claude's stream, Picnic, the database.

A FakeResponse spells out the raw events of the Messages API. FakeStreamingAI plays
them the way the SDK hands them on; `sse()` is the same answer as bytes, for the
tests that send it through the real SDK.
"""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
import pytest_asyncio
from anthropic.types.beta import BetaMessage
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from app.models.assistant import AssistantMessage, AssistantThread, AssistantTurn
from app.services.assistant import loop
from app.services.assistant.hub import hub
from app.services.assistant.picnic_reads import AssistantPicnic
from app.services.assistant.query import readonly_engine
from app.services.picnic.pacing import PicnicPacer
from tests.conftest import TEST_DATABASE_URL, TestingSessionLocal
from tests.fixtures.picnic.fake_client import FakePicnicClient

MODEL = "claude-opus-5-5"
#: 18:04 on a Monday in Berlin.
NOW = datetime(2026, 12, 21, 17, 4)


# --- Blocks ---


def text(t: str) -> dict:
    return {"type": "text", "text": t}


def thinking(t: str = "") -> dict:
    """Empty as Claude's thinking comes back; with text it is a progress note."""
    return {"type": "thinking", "thinking": t, "signature": "sig"}


def tool_use(id: str, name: str, input: Any) -> dict:
    return {"type": "tool_use", "id": id, "name": name, "input": input}


def fallback(from_model: str = MODEL, to_model: str = "claude-opus-4-8") -> dict:
    return {
        "type": "fallback", "from": {"model": from_model}, "to": {"model": to_model},
        "trigger": {"type": "refusal", "category": None},
    }


# --- Errors ---


def status_error(cls: type[anthropic.APIStatusError], status: int,
                 kind: str | None = None) -> anthropic.APIStatusError:
    """An error as the SDK raises it. One that comes inside a stream that had begun
    well has status 200, and says only by `kind` what is wrong."""
    response = httpx2.Response(
        status, request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    )
    body = {"type": "error", "error": {"type": kind, "message": "kaputt"}} if kind else None
    return cls("kaputt", response=response, body=body)


# --- Answers ---


@dataclass
class FakeResponse:
    """One answer of Claude.

    `raise_after` = n: the stream breaks after n raw events, with `error`.
    `hold`: the stream waits for it once the whole content has come.
    """

    content: list[dict]
    stop_reason: str = "end_turn"
    usage: dict | None = None
    raise_after: int | None = None
    error: Exception | None = None
    hold: asyncio.Event | None = None

    @property
    def model(self) -> str:
        hops = [block for block in self.content if block["type"] == "fallback"]
        return hops[-1]["to"]["model"] if hops else MODEL

    def message(self) -> dict:
        return {
            "id": "msg_1", "type": "message", "role": "assistant", "model": self.model,
            "content": self.content, "stop_reason": self.stop_reason, "stop_sequence": None,
            "usage": {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 0,
                      "cache_creation_input_tokens": 0} | (self.usage or {}),
        }

    def raw_events(self) -> list[dict]:
        message = self.message()
        events: list[dict] = [{"type": "message_start", "message": message | {
            "content": [], "stop_reason": None, "model": MODEL,
            "usage": message["usage"] | {"output_tokens": 1},
        }}]
        for index, block in enumerate(self.content):
            empty, deltas = _in_pieces(block)
            events.append({"type": "content_block_start", "index": index, "content_block": empty})
            events += [{"type": "content_block_delta", "index": index, "delta": delta}
                       for delta in deltas]
            events.append({"type": "content_block_stop", "index": index})
        events.append({
            "type": "message_delta", "usage": message["usage"],
            "delta": {"stop_reason": self.stop_reason, "stop_sequence": None},
        })
        events.append({"type": "message_stop"})
        return events

    def sse(self) -> bytes:
        return b"".join(
            f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()
            for event in self.raw_events()
        )


def _in_pieces(block: dict) -> tuple[dict, list[dict]]:
    """The block as it starts, and the deltas that fill it."""
    if block["type"] == "text":
        return block | {"text": ""}, [
            {"type": "text_delta", "text": piece} for piece in _halves(block["text"])
        ]
    if block["type"] == "thinking":
        return block | {"thinking": "", "signature": ""}, [
            *({"type": "thinking_delta", "thinking": piece} for piece in _halves(block["thinking"])),
            {"type": "signature_delta", "signature": block["signature"]},
        ]
    if block["type"] == "tool_use":
        written = block["input"] if isinstance(block["input"], str) else json.dumps(block["input"])
        return block | {"input": {}}, [
            {"type": "input_json_delta", "partial_json": piece} for piece in _halves(written)
        ]
    return block, []


def _halves(written: str) -> list[str]:
    middle = len(written) // 2
    return [piece for piece in (written[:middle], written[middle:]) if piece]


#: The SDK follows these raw deltas with an event of its own that says the same again.
_ECHOES = {"text_delta": "text", "thinking_delta": "thinking", "input_json_delta": "input_json",
           "signature_delta": "signature"}


def _namespace(value: Any) -> Any:
    if isinstance(value, dict):
        # As the SDK's models: `from` is a keyword, the attribute is `from_`.
        return SimpleNamespace(**{"from_" if key == "from" else key: _namespace(each)
                                  for key, each in value.items()})
    if isinstance(value, list):
        return [_namespace(each) for each in value]
    return value


class _FakeStream:
    def __init__(self, answer: FakeResponse | Exception) -> None:
        self._answer = answer

    async def __aenter__(self) -> _FakeStream:
        if isinstance(self._answer, Exception):  # the SDK sends the request here
            raise self._answer
        return self

    async def __aexit__(self, *exc: object) -> None:
        pass

    async def __aiter__(self) -> AsyncIterator[SimpleNamespace]:
        answer = self._answer
        for number, event in enumerate(answer.raw_events()):
            if number == answer.raise_after:
                raise answer.error or status_error(anthropic.APIStatusError, 200, "overloaded_error")
            if event["type"] == "message_delta" and answer.hold is not None:
                await answer.hold.wait()
            await asyncio.sleep(0)
            shown = _namespace(event)
            if event["type"] == "message_start":
                shown.message = BetaMessage.model_validate(event["message"])
            yield shown
            if event["type"] == "content_block_delta":
                delta = event["delta"]
                yield SimpleNamespace(type=_ECHOES[delta["type"]], **{
                    key: value for key, value in delta.items() if key != "type"
                })

    async def get_final_message(self) -> BetaMessage:
        return BetaMessage.model_validate(self._answer.message())


class FakeStreamingAI:
    """Stands in for AsyncAnthropic: answers from `responses` in turn, an exception by
    raising it, a function by what it makes of the request, and keeps a copy of every request."""

    api_key = "test"

    def __init__(
        self, responses: list[FakeResponse | Exception | Callable[[dict], FakeResponse]]
    ) -> None:
        self.responses = list(responses)
        self.requests: list[dict] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))

    def _stream(self, **request: Any) -> _FakeStream:
        self.requests.append(copy.deepcopy(request))
        assert self.responses, "one request more than there are answers"
        answer = self.responses.pop(0)
        return _FakeStream(answer(self.requests[-1]) if callable(answer) else answer)


# --- One conversation ---


@dataclass
class AssistantEnv:
    """The assistant on the test database, with a Picnic that answers at once."""

    sessions: async_sessionmaker
    readonly: AsyncEngine
    picnic: AssistantPicnic
    shop: FakePicnicClient
    clock: Any = None

    async def thread(self) -> int:
        async with self.sessions() as db:
            thread = AssistantThread()
            db.add(thread)
            await db.commit()
            return thread.id

    async def start(self, ai: Any, thread_id: int, question: str = "Haben wir noch Reis?", *,
                    author: str = "Sam", now: datetime = NOW) -> int:
        """Ask, and leave the answer running."""
        async with self.sessions() as db:
            turn = await loop.add_question(db, thread_id=thread_id, text=question, author=author,
                                           now=now)
            await db.commit()
        more = {} if self.clock is None else {"clock": self.clock}
        hub.start(turn.id, thread_id, loop.run_turn(
            turn.id, client=ai, session_factory=self.sessions, picnic=self.picnic,
            readonly=self.readonly, **more,
        ))
        return turn.id

    async def ask(self, ai: Any, thread_id: int, question: str = "Haben wir noch Reis?",
                  **how: Any) -> AssistantTurn:
        """Ask, and wait for the end of the answer."""
        turn_id = await self.start(ai, thread_id, question, **how)
        async with asyncio.timeout(10):
            await hub.wait(turn_id)
        return await self.turn(turn_id)

    async def turn(self, turn_id: int) -> AssistantTurn:
        async with self.sessions() as db:
            return await db.get_one(AssistantTurn, turn_id)

    async def get_thread(self, thread_id: int) -> AssistantThread:
        async with self.sessions() as db:
            return await db.get_one(AssistantThread, thread_id)

    async def messages(self, thread_id: int) -> list[AssistantMessage]:
        async with self.sessions() as db:
            return list(await db.scalars(
                select(AssistantMessage).where(AssistantMessage.thread_id == thread_id)
                .order_by(AssistantMessage.seq)
            ))

    async def events(self, turn_id: int, after: int = 0) -> list[tuple[int, str, dict]]:
        """What the hub tells about the turn, up to its end."""
        async with asyncio.timeout(10):
            return [event async for event in hub.subscribe(turn_id, after)]


async def _no_pause(seconds: float) -> None:
    pass


def make_env(monkeypatch, sessions: async_sessionmaker, url: str) -> AssistantEnv:
    """The caller disposes of `readonly`."""
    shop = FakePicnicClient()
    picnic = AssistantPicnic(shop, pacer=PicnicPacer(sleep=_no_pause))
    readonly = readonly_engine(url)
    monkeypatch.setattr(loop, "get_assistant_picnic", lambda: picnic)
    monkeypatch.setattr(loop, "get_readonly_engine", lambda: readonly)
    return AssistantEnv(sessions, readonly, picnic, shop)


@pytest_asyncio.fixture
async def assistant_env(monkeypatch) -> AsyncIterator[AssistantEnv]:
    env = make_env(monkeypatch, TestingSessionLocal, TEST_DATABASE_URL)
    yield env
    await env.readonly.dispose()
