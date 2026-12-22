"""Stand-ins for Claude, Picnic and the groomer's tasks, so groomer tests never leave the machine."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from python_picnic_api2 import PicnicAPI

from app.services import restock
from app.services.groomer import entries, equivalents, ingredients, inventory, limits, log, runner
from app.services.groomer.base import TaskResult
from app.services.groomer.search import PicnicSearch
from app.services.picnic.client import PicnicAPIError, PicnicClient


class FakeAI:
    """Stands in for AsyncAnthropic: records each request, answers from `answers` in turn.

    Each answer comes back as a JSON text block, the way ask_json reads it.
    With no answers left (or stop_reason "refusal") the response has no text
    block. Set `error` to make every request raise it. `api_key` None is a
    client that found no credentials.
    """

    def __init__(self, answers: list[dict], stop_reason: str = "end_turn",
                 error: Exception | None = None, api_key: str | None = "test") -> None:
        self.api_key = api_key
        self.answers = list(answers)
        self.stop_reason = stop_reason
        self.error = error
        self.requests: list[dict] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        self.requests.append(kwargs)
        if self.error is not None:
            raise self.error
        content = [SimpleNamespace(type="thinking", thinking="")]
        if self.stop_reason != "refusal" and self.answers:
            content.append(SimpleNamespace(type="text", text=json.dumps(self.answers.pop(0))))
        return SimpleNamespace(stop_reason=self.stop_reason, content=content)


class FakePicnic:
    """Stands in for the Picnic client; the groomer may only search.

    `search(query)` answers from `results` (exact query) and records the query
    in `searches`. With `fail_after` = n, the n-th search and every later one
    raise PicnicAPIError (recorded first). Any other client method raises
    AssertionError.
    """

    def __init__(self, results: dict[str, list[dict]] | None = None,
                 fail_after: int | None = None) -> None:
        self.results = results if results is not None else {}
        self.fail_after = fail_after
        self.searches: list[str] = []

    async def search(self, query: str) -> list[dict[str, Any]]:
        self.searches.append(query)
        if self.fail_after is not None and len(self.searches) >= self.fail_after:
            raise PicnicAPIError("HTTP_429", "search")
        return [{"items": self.results.get(query, [])}]

    def __getattr__(self, name: str):
        if name.startswith("_"):  # leave Python's own lookups (copy, repr, ...) alone
            raise AttributeError(name)
        raise AssertionError("groomer must only search")


class BlockedSession:
    """Stands in for the HTTP session of the Picnic library: every GET gets
    the same answer (`status`, JSON `body`) and is noted in `urls`."""

    def __init__(self, status: int, body: Any) -> None:
        self.status, self.body = status, body
        self.urls: list[str] = []

    def get(self, url: str, **kwargs):
        self.urls.append(url)
        return SimpleNamespace(status_code=self.status, json=lambda: self.body, headers={})


def blocked_picnic(status: int, body: Any) -> tuple[PicnicClient, BlockedSession]:
    """The real Picnic client and the real library, over a session Picnic only answers with `status`."""
    library = PicnicAPI(country_code="DE", auth_token="x")
    library.session = BlockedSession(status, body)
    client = PicnicClient()
    client._inner = library  # signed in already
    return client, library.session


class FakeTasks:
    """Stands in for the five groomer tasks: notes each call and writes one log
    row (flushed, not committed), then returns or raises what `outcomes` says.

    `searches`: how many Picnic searches ingredients or equivalents make when
    they get a Picnic client. They go through a real PicnicSearch (no pause),
    so they are noted where the real tasks' searches are.
    """

    def __init__(self, monkeypatch) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self.outcomes: dict[str, TaskResult | Exception] = {}
        self.reconciling: list[bool] = []
        self.searches: dict[str, int] = {}
        for module, attr, name in ((inventory, "name_unknown", "unknown"), (entries, "run", "entries"),
                                   (ingredients, "run", "ingredients"),
                                   (equivalents, "run", "equivalents"), (inventory, "tidy", "inventory")):
            monkeypatch.setattr(module, attr, self._recorder(name))

    def _recorder(self, name: str):
        async def task(db, *args, **kwargs):
            self.calls.append((name, args, kwargs))
            self.reconciling.append(restock.reconcile_lock.locked())
            await log.record(db, kind="probe", target=name, summary=name, before={}, after={})
            if name in ("ingredients", "equivalents") and args[0] is not None:
                search = PicnicSearch(db, args[0], 0, hits=1)
                for i in range(self.searches.get(name, 0)):
                    await search(f"{name} {i}")
            outcome = self.outcomes.get(name, TaskResult(done=1))
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return task

    @property
    def names(self) -> list[str]:
        return [name for name, _, _ in self.calls]

    def picnic(self, name: str):
        """The Picnic client the task got (ingredients and equivalents only)."""
        return next(args[0] for n, args, _ in self.calls if n == name)


def reset_runner() -> None:
    """Forget what the runner keeps between runs: wake-up, last run, Claude away, Picnic searches."""
    runner._wake.clear()
    runner._last = None
    limits.forget_claude_away()
    limits._picnic_searches.clear()
