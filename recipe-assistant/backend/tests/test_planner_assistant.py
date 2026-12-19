"""Meal planner: the planning assistant (Claude is replaced by a canned answer)."""

import json
from datetime import date
from types import SimpleNamespace

import anthropic
import httpx
import pytest
from httpx import AsyncClient

from app.main import app
from app.models.inventory import InventoryItem
from app.schemas.planner import AssistantTurn
from app.services import ai_planner
from tests.conftest import TestingSessionLocal

MONDAY = "2026-12-21"
TUESDAY = "2026-12-22"
SUNDAY = "2026-12-27"


class FakeClaude:
    """Stands in for AsyncAnthropic: records the request, returns `answer`."""

    def __init__(self) -> None:
        self.answer: dict = {"antwort": "ok", "neue_gerichte": [], "eintraege": [], "entfernen": []}
        self.stop_reason = "end_turn"
        self.error: Exception | None = None
        self.requests: list[dict] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        self.requests.append(kwargs)
        if self.error is not None:
            raise self.error
        content = [SimpleNamespace(type="thinking", thinking="")]
        if self.stop_reason != "refusal":
            content.append(SimpleNamespace(type="text", text=json.dumps(self.answer)))
        return SimpleNamespace(stop_reason=self.stop_reason, content=content)


@pytest.fixture
def claude():
    fake = FakeClaude()
    app.dependency_overrides[ai_planner.get_planner_ai] = lambda: fake
    yield fake
    app.dependency_overrides.pop(ai_planner.get_planner_ai, None)


def _entry(**fields) -> dict:
    return {"datum": MONDAY, "mahlzeit": "abend", "gericht_id": 0, "neues_gericht": "",
            "titel": "", "personen": [], "notiz": "", **fields}


CURRY = {
    "schluessel": "g1", "name": "Kichererbsen-Curry", "beschreibung": "Schnell und vegetarisch",
    "portionen": 2, "zubereitung": "1. Zwiebel anbraten\n2. Rest dazu",
    "zutaten": [
        {"name": "Kichererbsen", "menge": "1 Dose", "grundzutat": False},
        {"name": "Salz", "menge": "", "grundzutat": True},
    ],
}


async def _ask(client: AsyncClient, message="Plane die Abendessen", **extra):
    return await client.post(
        "/api/planner/assistant", json={"start": MONDAY, "end": SUNDAY, "message": message, **extra}
    )


async def _plan(client: AsyncClient) -> list[dict]:
    return (await client.get("/api/planner/plan", params={"start": MONDAY, "end": SUNDAY})).json()


async def test_answer_becomes_proposals(client: AsyncClient, claude):
    anna = (await client.post("/api/persons/", json={"name": "Anna", "preferences": "vegetarisch"})).json()
    ben = (await client.post("/api/persons/", json={"name": "Ben"})).json()
    saved = (await client.post("/api/planner/dishes", json={"name": "Pfannkuchen"})).json()
    claude.answer = {
        "antwort": " Zwei Abende geplant. ",
        "neue_gerichte": [CURRY],
        "eintraege": [
            _entry(neues_gericht="g1", personen=[anna["id"]]),
            _entry(datum=TUESDAY, neues_gericht="g1"),             # same dish again: created once
            _entry(datum=TUESDAY, mahlzeit="frueh", gericht_id=saved["id"], notiz="mit Apfelmus"),
            _entry(datum=SUNDAY, titel="Auswärts essen", personen=[ben["id"], 999]),
        ],
        "entfernen": [],
    }

    r = await _ask(client)
    assert r.status_code == 200, r.text
    assert r.json() == {"reply": "Zwei Abende geplant.", "added": 4, "removed": 0,
                        "new_dishes": 1, "skipped": []}

    plan = await _plan(client)
    assert all(e["proposed"] for e in plan)
    assert [(e["day"], e["slot"], e["title"]) for e in plan] == [
        (MONDAY, "abend", "Kichererbsen-Curry"),
        (TUESDAY, "frueh", "Pfannkuchen"),
        (TUESDAY, "abend", "Kichererbsen-Curry"),
        (SUNDAY, "abend", "Auswärts essen"),
    ]
    assert plan[0]["person_ids"] == [anna["id"]]
    assert plan[2]["person_ids"] == [anna["id"], ben["id"]]         # empty list = everybody
    assert plan[3]["person_ids"] == [ben["id"]]                     # unknown id dropped
    assert plan[1]["note"] == "mit Apfelmus"

    # The new dish is a draft: usable by its entries, not yet in the dish list.
    curry = (await client.get(f"/api/planner/dishes/{plan[0]['dish_id']}")).json()
    assert curry["draft"] is True
    assert [(i["name"], i["staple"]) for i in curry["ingredients"]] == [
        ("Kichererbsen", False), ("Salz", True),
    ]
    assert [d["name"] for d in (await client.get("/api/planner/dishes")).json()] == ["Pfannkuchen"]


async def test_accepting_keeps_the_dish_discarding_drops_it(client: AsyncClient, claude):
    claude.answer = {"antwort": "ok", "neue_gerichte": [CURRY, {**CURRY, "schluessel": "g2", "name": "Dal"}],
                     "eintraege": [_entry(neues_gericht="g1"), _entry(datum=TUESDAY, neues_gericht="g2")],
                     "entfernen": []}
    await _ask(client)
    curry, dal = await _plan(client)

    r = await client.post(
        "/api/planner/plan/proposals/accept", json={"start": MONDAY, "end": SUNDAY, "ids": [curry["id"]]}
    )
    assert r.json() == {"accepted": 1}
    r = await client.post("/api/planner/plan/proposals/discard", json={"start": MONDAY, "end": SUNDAY})
    assert r.json() == {"discarded": 1}

    (kept,) = await _plan(client)
    assert (kept["id"], kept["proposed"]) == (curry["id"], False)
    assert [d["name"] for d in (await client.get("/api/planner/dishes")).json()] == ["Kichererbsen-Curry"]
    assert (await client.get(f"/api/planner/dishes/{dal['dish_id']}")).status_code == 404


async def test_only_its_own_proposals_can_be_replaced(client: AsyncClient, claude):
    fixed = (await client.post(
        "/api/planner/plan/entries", json={"day": MONDAY, "slot": "abend", "title": "Raclette"}
    )).json()
    claude.answer = {"antwort": "ok", "neue_gerichte": [CURRY],
                     "eintraege": [_entry(datum=TUESDAY, neues_gericht="g1")], "entfernen": []}
    await _ask(client)
    proposal = next(e for e in await _plan(client) if e["proposed"])

    claude.answer = {
        "antwort": "Getauscht.",
        "neue_gerichte": [],
        "eintraege": [
            _entry(datum=TUESDAY, titel="Brotzeit"),
            _entry(titel="raclette"),                      # already there
            _entry(datum="2027-01-05", titel="Zu spät"),   # outside the range
            _entry(gericht_id=4711),                       # no such dish
        ],
        "entfernen": [proposal["id"], fixed["id"], 999],
    }
    r = await _ask(client, message="Dienstag lieber etwas Kaltes")
    body = r.json()
    assert (body["added"], body["removed"]) == (1, 1)
    assert len(body["skipped"]) == 5

    assert [(e["title"], e["proposed"]) for e in await _plan(client)] == [
        ("Raclette", False), ("Brotzeit", True),
    ]
    # The replaced proposal took its draft dish with it.
    assert (await client.get(f"/api/planner/dishes/{proposal['dish_id']}")).status_code == 404


async def test_request_carries_the_household_state(client: AsyncClient, claude):
    await client.post("/api/persons/", json={"name": "Anna", "preferences": "kein Fisch"})
    await client.post("/api/planner/dishes", json={"name": "Pfannkuchen", "description": "süß"})
    await client.post("/api/planner/plan/entries", json={"day": MONDAY, "slot": "abend", "title": "Raclette"})
    await client.post("/api/planner/plan/entries", json={"day": "2026-12-18", "slot": "abend", "title": "Pizza"})
    async with TestingSessionLocal() as db:
        db.add_all([
            InventoryItem(barcode="1", name="Hackfleisch", quantity=1, expiration_date=date(2026, 12, 22)),
            InventoryItem(barcode="2", name="Reis", quantity=3),
            InventoryItem(barcode="3", name="Leer", quantity=0),
        ])
        await db.commit()

    history = [
        {"role": "assistant", "content": "verwaist"},      # a reply without a wish before it
        {"role": "user", "content": "Plane die Woche"},
        {"role": "assistant", "content": "Erledigt."},
    ]
    await _ask(client, message="Mittwoch bitte vegetarisch", history=history)

    (request,) = claude.requests
    assert request["model"] == "claude-opus-5-5"
    assert request["fallbacks"] == "default" and request["betas"] == ["server-side-fallback-2026-07-01"]
    assert request["output_config"]["format"]["schema"] is ai_planner.PLAN_SCHEMA
    assert "thinking" not in request and "tool_choice" not in request

    messages = request["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "user"]
    assert messages[0]["content"] == "Plane die Woche"
    state = messages[-1]["content"]
    assert state.endswith("## Wunsch\n\nMittwoch bitte vegetarisch")
    for expected in (
        "- 2026-12-21 Montag", "- 2026-12-27 Sonntag",
        "Anna, kein Fisch",
        "- Hackfleisch ×1, läuft ab am 2026-12-22", "- Reis ×3",
        "Pfannkuchen, 2 Portionen, süß",
        "| 2026-12-21 Montag | abend | Raclette | Anna | fest",
        "- 2026-12-18 Freitag abend: Pizza (Anna)",
    ):
        assert expected in state, expected
    assert "Leer" not in state
    assert state.index("Hackfleisch") < state.index("Reis")      # what expires first comes first


def test_the_schema_matches_what_the_app_parses():
    """PLAN_SCHEMA is what Claude is held to; PlanDraft is what the app reads."""

    def check(schema: dict, model) -> None:
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(schema["properties"]) == set(model.model_fields)
        for name, sub in schema["properties"].items():
            if sub["type"] == "array" and sub["items"]["type"] == "object":
                (inner,) = model.model_fields[name].annotation.__args__
                check(sub["items"], inner)

    check(ai_planner.PLAN_SCHEMA, ai_planner.PlanDraft)


def test_history_always_starts_with_a_wish_and_alternates():
    turn = AssistantTurn
    messages = ai_planner.build_messages(
        "STAND", "neu", [turn(role="user", content="a"), turn(role="user", content="b"),
                         turn(role="assistant", content=" "), turn(role="user", content="c")],
    )
    assert [m["role"] for m in messages] == ["user"]
    assert messages[0]["content"] == "a\n\nb\n\nc\n\n## Stand\n\nSTAND\n\n## Wunsch\n\nneu"


def _status_error(cls, status: int):
    response = httpx.Response(status, request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))
    return cls("kaputt", response=response, body=None)


@pytest.mark.parametrize(
    ("setup", "status", "text"),
    [
        (lambda c: setattr(c, "stop_reason", "refusal"), 502, "abgelehnt"),
        (lambda c: setattr(c, "stop_reason", "max_tokens"), 502, "zu lang"),
        (lambda c: setattr(c, "answer", {"antwort": "nur das"}), 502, "nicht lesbar"),
        (lambda c: setattr(c, "error", TypeError("Could not resolve authentication method.")), 503, "Kein Anthropic"),
        (lambda c: setattr(c, "error", _status_error(anthropic.AuthenticationError, 401)), 503, "abgelehnt"),
        (lambda c: setattr(c, "error", _status_error(anthropic.RateLimitError, 429)), 502, "ausgelastet"),
        (lambda c: setattr(c, "error", _status_error(anthropic.InternalServerError, 500)), 502, "(500)"),
    ],
)
async def test_failures_are_reported_and_change_nothing(client: AsyncClient, claude, setup, status, text):
    setup(claude)
    r = await _ask(client)
    assert r.status_code == status
    assert text in r.json()["detail"]
    assert await _plan(client) == []


async def test_empty_wish_and_long_range_are_rejected(client: AsyncClient, claude):
    assert (await _ask(client, message="  ")).status_code == 422
    r = await client.post(
        "/api/planner/assistant", json={"start": MONDAY, "end": "2027-03-01", "message": "Plane"}
    )
    assert r.status_code == 422
    assert claude.requests == []
