"""What the ass3 link's commands share: the types of their arguments and the
error that ends one. The modules with the commands import it, never the link
(app.services.ass3_link), which imports them."""

from __future__ import annotations

import re
from datetime import date
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints

Count = Annotated[int, Field(ge=1, le=20)]
Ident = Annotated[str, StringConstraints(min_length=1, max_length=64)]
#: The id an app gives one act, the same when it sends that act again.
Op = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9-]{8,64}$")]
#: A row's id, as far as the database's integers go.
RowId = Annotated[int, Field(ge=1, le=2**31 - 1)]

#: Days a plan can be about. A range counts on from its start, so not up to
#: the last day there is.
FIRST_DAY, LAST_DAY = date(2000, 1, 1), date(2099, 12, 31)


def _iso_day(value: object) -> date:
    """Only "2026-12-21": no number, no time, none of the other ISO spellings."""
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("not a day (YYYY-MM-DD)")
    return date.fromisoformat(value)


def _strict_day(value: object) -> date:
    day = _iso_day(value)
    if not FIRST_DAY <= day <= LAST_DAY:
        raise ValueError("a day out of any plan's range")
    return day


# Strict pydantic takes no date strings, so the day is parsed before it looks.
Day = Annotated[date, BeforeValidator(_strict_day)]
#: A day that is only compared with a stored one, however odd that is.
SeenDay = Annotated[date, BeforeValidator(_iso_day)]


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class EmptyArgs(Args):
    pass


class IdArgs(Args):
    id: RowId


class CommandError(Exception):
    """Ends a command with ok=false and this short reason."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason
