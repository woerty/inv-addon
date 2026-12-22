from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, StringConstraints

from app.schemas.groomer import UtcDatetime


class StatusOut(BaseModel):
    available: bool
    #: Why it is not available, for the page.
    reason: str | None
    #: There is a Picnic account in the add-on options.
    picnic: bool


class ThreadCreated(BaseModel):
    id: int


class ThreadSummaryOut(BaseModel):
    id: int
    title: str
    updated_at: UtcDatetime
    running: bool
    pending_proposals: int


class ThreadOut(BaseModel):
    id: int
    title: str
    #: See services.assistant.transcript.display_items.
    items: list[dict[str, Any]]
    running_turn_id: int | None
    #: The page suggests a new conversation / this one takes no more questions.
    long: bool
    closed: bool


class AskIn(BaseModel):
    text: Annotated[str, StringConstraints(strip_whitespace=True)]


class TurnStarted(BaseModel):
    turn_id: int


class TurnStopped(BaseModel):
    #: False: it was not running (any more).
    stopped: bool


class ProposalOut(BaseModel):
    """See services.assistant.proposals.card."""

    id: int
    kind: str
    status: str
    payload: dict[str, Any]
    result: dict[str, Any] | None
    button: str
