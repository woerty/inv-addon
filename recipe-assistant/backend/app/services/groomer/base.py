"""What every groomer task shares: the Picnic pause, the unknown name, the result of a run,
the schema helper."""

from __future__ import annotations

from dataclasses import dataclass

from app.services.barcode import FALLBACK

#: Seconds between two Picnic requests. A few hundred requests in a row got
#: the account locked once.
PICNIC_PAUSE_S = 2.5

#: The name a scan gives a barcode no database knows.
UNKNOWN_NAME = FALLBACK["name"]


@dataclass
class TaskResult:
    done: int = 0            # cases looked at and settled
    changed: int = 0         # applied changes
    suggested: int = 0       # suggestions / unsure results left for a human
    more: bool = False       # the per-run limit was hit, cases remain
    waiting: bool = False    # the Picnic search ceiling was hit, cases remain
    error: str | None = None # German sentence; the task stopped early


def json_object(**properties: dict) -> dict:
    """A JSON-schema object in which every property is required and nothing else is allowed."""
    return {"type": "object", "additionalProperties": False, "required": list(properties),
            "properties": properties}
