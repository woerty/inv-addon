from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from pydantic import AfterValidator, BaseModel, computed_field


def _utc(value: datetime) -> datetime:
    """The database keeps naive UTC; without an offset the browser reads local time."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


#: A time sent as UTC with offset.
UtcDatetime = Annotated[datetime, AfterValidator(_utc)]


class GroomLogOut(BaseModel):
    model_config = {"from_attributes": True}

    id: int
    created_at: UtcDatetime
    kind: str
    target: str
    summary: str
    reason: str
    status: str
    unsure: bool

    @computed_field
    @property
    def can_undo(self) -> bool:
        return self.status == "applied"

    @computed_field
    @property
    def can_accept(self) -> bool:
        return self.status == "suggested" or (self.status == "applied" and self.unsure)


class TaskResultOut(BaseModel):
    model_config = {"from_attributes": True}

    done: int
    changed: int
    suggested: int
    more: bool
    error: str | None


class RunOut(BaseModel):
    """A run (runner.RunSummary); `finished_at` is null while it goes on."""

    model_config = {"from_attributes": True}

    started_at: UtcDatetime
    finished_at: UtcDatetime | None
    error: str | None
    #: Tasks that ran, in run order: unknown, entries, ingredients, equivalents, inventory.
    tasks: dict[str, TaskResultOut]
    #: Picnic is left alone for a while; the rest of its work follows by itself.
    picnic_waiting: bool


class GroomerStatus(BaseModel):
    enabled: bool
    #: There is something to sign in to Claude with; without it only `unknown` does anything.
    has_key: bool
    running: bool
    last_run: RunOut | None
    #: What each task would look at now, under the keys of `tasks`.
    backlog: dict[str, int]
    #: Log entries that wait for a person (as `GET /log?open=true` lists them).
    open: int


class RunStarted(BaseModel):
    started: bool
    message: str | None = None
