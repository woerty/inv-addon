"""ai_json: the one way the app asks Claude (Claude is replaced by a canned answer)."""

import json

import anthropic
import httpx
import pytest

from app.services import ai_planner
from app.services.ai_json import AIError, ask_json, get_ai_client, has_key, require_key
from tests.groomer_fakes import FakeAI

SCHEMA = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}},
    "required": ["ok"],
    "additionalProperties": False,
}
MESSAGES = [{"role": "user", "content": "u"}]


def _status_error(cls, status: int):
    response = httpx.Response(status, request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))
    return cls("kaputt", response=response, body=None)


async def test_ask_json_sends_schema_effort_and_fallback():
    fake = FakeAI([{"ok": True}])
    text = await ask_json(fake, system="s", messages=[{"role": "user", "content": "u"}],
                          schema=SCHEMA, effort="low")
    request = fake.requests[0]
    assert json.loads(text) == {"ok": True}
    assert request["model"] == "claude-opus-5-5"
    assert request["output_config"] == {"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}}
    assert request["betas"] == ["server-side-fallback-2026-07-01"] and request["fallbacks"] == "default"
    assert "thinking" not in request and "temperature" not in request
    assert "tool_choice" not in request
    assert (request["system"], request["messages"], request["max_tokens"]) == ("s", MESSAGES, 16000)


async def test_effort_defaults_to_medium():
    fake = FakeAI([{"ok": True}])
    await ask_json(fake, system="s", messages=MESSAGES, schema=SCHEMA)
    assert fake.requests[0]["output_config"]["effort"] == "medium"


@pytest.mark.parametrize("stop_reason,kind", [("refusal", "refusal"), ("max_tokens", "max_tokens")])
async def test_ask_json_reports_stop_reasons(stop_reason, kind):
    fake = FakeAI([{"ok": True}], stop_reason=stop_reason)
    with pytest.raises(AIError) as caught:
        await ask_json(fake, system="s", messages=MESSAGES, schema=SCHEMA)
    assert (caught.value.kind, caught.value.status_code) == (kind, 502)


async def test_an_answer_without_text_is_empty():
    with pytest.raises(AIError, match="keine Antwort") as caught:
        await ask_json(FakeAI([]), system="s", messages=MESSAGES, schema=SCHEMA)
    assert caught.value.kind == "empty"


async def test_missing_credentials_are_a_503():
    fake = FakeAI([], error=TypeError("Could not resolve authentication method. Expected api_key."))
    with pytest.raises(AIError, match="Kein Anthropic-API-Schlüssel") as caught:
        await ask_json(fake, system="s", messages=MESSAGES, schema=SCHEMA)
    assert (caught.value.kind, caught.value.status_code) == ("no_key", 503)


async def test_other_type_errors_are_not_swallowed():
    fake = FakeAI([], error=TypeError("unexpected keyword argument"))
    with pytest.raises(TypeError):
        await ask_json(fake, system="s", messages=MESSAGES, schema=SCHEMA)


@pytest.mark.parametrize(
    ("error", "kind", "status", "text"),
    [
        (_status_error(anthropic.AuthenticationError, 401), "auth", 503, "Schlüssel wurde abgelehnt"),
        (_status_error(anthropic.RateLimitError, 429), "rate_limit", 502, "ausgelastet"),
        # The account as a whole: no credit, no permission, no such model.
        (_status_error(anthropic.APIStatusError, 402), "account", 502, "(402)"),
        (_status_error(anthropic.PermissionDeniedError, 403), "account", 502, "(403)"),
        (_status_error(anthropic.NotFoundError, 404), "account", 502, "(404)"),
        # This one request, though a 400 also says that a spend limit is reached.
        (_status_error(anthropic.BadRequestError, 400), "bad_request", 502, "(400)"),
        (_status_error(anthropic.APIStatusError, 413), "rejected", 502, "(413)"),
        (_status_error(anthropic.UnprocessableEntityError, 422), "rejected", 502, "(422)"),
        # Claude right now: 5xx, and what the SDK retries like them.
        (_status_error(anthropic.APIStatusError, 408), "status", 502, "(408)"),
        (_status_error(anthropic.ConflictError, 409), "status", 502, "(409)"),
        (_status_error(anthropic.InternalServerError, 500), "status", 502, "(500)"),
        (_status_error(anthropic.InternalServerError, 529), "status", 502, "(529)"),
        (anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com")),
         "connection", 502, "nicht erreichbar"),
    ],
)
async def test_sdk_errors_become_ai_errors(error, kind, status, text):
    with pytest.raises(AIError) as caught:
        await ask_json(FakeAI([], error=error), system="s", messages=MESSAGES, schema=SCHEMA)
    assert (caught.value.kind, caught.value.status_code) == (kind, status)
    assert text in caught.value.message


def test_a_missing_key_is_known_without_asking_claude():
    """The same sentence a request without credentials ends with."""
    for key in (None, ""):
        client = FakeAI([], api_key=key)
        assert not has_key(client)
        with pytest.raises(AIError, match="Kein Anthropic-API-Schlüssel") as caught:
            require_key(client)
        assert (caught.value.kind, caught.value.status_code) == ("no_key", 503)
        assert client.requests == []
    require_key(FakeAI([]))
    assert has_key(anthropic.AsyncAnthropic(api_key="k"))
    # A dev machine signed in without an API key: a token, or a credentials provider.
    assert has_key(anthropic.AsyncAnthropic(auth_token="t"))
    assert has_key(anthropic.AsyncAnthropic(credentials=lambda *args, **kwargs: None))


def test_the_planner_shares_the_client_dependency():
    """Overrides of ai_planner.get_planner_ai in the tests must cover every Claude user."""
    assert ai_planner.get_planner_ai is get_ai_client


@pytest.mark.parametrize(
    ("stop_reason", "text"),
    [("refusal", "diesen Wunsch abgelehnt"), ("max_tokens", "kürzeren Zeitraum")],
)
async def test_the_planner_keeps_its_own_texts(stop_reason, text):
    with pytest.raises(ai_planner.PlannerError, match=text):
        await ai_planner.ask(FakeAI([], stop_reason=stop_reason), MESSAGES)
