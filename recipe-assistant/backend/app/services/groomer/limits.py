"""What the groomer keeps in mind between its runs, so nothing is spent for nothing.

One place for the whole process:

- **Claude away.** A key or account Claude does not serve, or Claude
  overloaded or unreachable, is remembered for KEY_RETRY_S or CLAUDE_RETRY_S.
  Until then the runs that start by themselves do not ask Claude again.
- **A task Claude refused.** When one request was refused (400, 413, 422, a
  refusal, an answer too long), the same task would most likely be refused
  again, after spending its Picnic searches: only that task is left out, for
  TASK_RETRY_S. A run by hand forgets both.
- **Picnic searches.** Every Picnic search is noted with its time, whether it
  went through or failed (PicnicSearch does it), in the one log of the
  process: the Picnic pacer (app.services.picnic.pacing), where the chat
  assistant notes its searches too. A run that starts by itself leaves the two
  Picnic tasks out while PICNIC_BUDGET searches, by anyone, lie inside the
  last PICNIC_WINDOW_S. A run by hand does not wait for that, but its searches
  count like all others, and at PICNIC_CEILING PicnicSearch stops every run.
- **The pause after a run** (pause_after), which follows from both.

Time is a clock that only moves forward (_clock); tests move it by hand. The
Picnic functions hand their _clock time to the pacer, so that holds for them too.
"""

from __future__ import annotations

import time
from collections import deque

from app.services.ai_json import AIError
from app.services.picnic.pacing import SEARCH_WINDOW_S, SearchNote, pacer

#: The loop's timer, and how soon it comes back when work beyond a task's limit waits.
INTERVAL_S = 6 * 60 * 60
FOLLOWUP_S = 600

#: How long Claude stays off after a missing or rejected key or a refused
#: account (rarely mended sooner, so not before the timer would run anyway),
#: and after Claude was overloaded or unreachable.
KEY_RETRY_S = INTERVAL_S
CLAUDE_RETRY_S = 600
#: How long a task is left out after Claude refused its request.
TASK_RETRY_S = INTERVAL_S
#: AIError kinds that say Claude is away for now ...
_SERVICE_ERRORS = ("rate_limit", "status", "connection")
#: ... or for this key and account ...
_ACCOUNT_ERRORS = ("auth", "no_key", "account")
#: ... and those that are about one request.
_REQUEST_ERRORS = ("bad_request", "rejected", "refusal", "max_tokens")

#: At most this many Picnic searches inside the last PICNIC_WINDOW_S before
#: the runs that start by themselves leave Picnic alone.
PICNIC_WINDOW_S = SEARCH_WINDOW_S
PICNIC_BUDGET = 40
#: No run, also not one by hand, searches beyond this many inside the window.
PICNIC_CEILING = 120

#: Claude away: (until, on _clock; the sentence).
_claude_away: tuple[float, str] | None = None
#: Tasks Claude refused, by name: (until, on _clock; the sentence).
_tasks_refused: dict[str, tuple[float, str]] = {}
#: The Picnic searches inside the window, by anyone, oldest first: the pacer's
#: one log (the same object, never a copy).
_picnic_searches: deque[SearchNote] = pacer.searches


def _clock() -> float:
    return time.monotonic()


# --- Claude away ---


def says_claude_away(exc: AIError) -> bool:
    """The error is about Claude (the key, the account, or Claude not taking requests), not one request."""
    return exc.kind in _ACCOUNT_ERRORS + _SERVICE_ERRORS


def remember_claude_away(exc: AIError) -> None:
    """Keep the sentence of `exc` for its retry time: short when Claude was
    overloaded or unreachable, long for everything about the account."""
    global _claude_away
    retry = CLAUDE_RETRY_S if exc.kind in _SERVICE_ERRORS else KEY_RETRY_S
    _claude_away = (_clock() + retry, exc.message)


def claude_away() -> str | None:
    """The remembered sentence while its retry time is not up, else None."""
    global _claude_away
    if _claude_away is not None and _clock() >= _claude_away[0]:
        _claude_away = None
    return _claude_away[1] if _claude_away is not None else None


def refused_one_request(exc: AIError) -> bool:
    """Claude refused this request, or could not finish it; asked again it most likely would again."""
    return exc.kind in _REQUEST_ERRORS


def remember_refused(task: str, exc: AIError) -> None:
    """Keep the sentence of `exc` (see refused_one_request) for `task` for TASK_RETRY_S."""
    _tasks_refused[task] = (_clock() + TASK_RETRY_S, exc.message)


def task_refused(task: str) -> str | None:
    """The sentence remembered for `task` while its retry time is not up, else None."""
    until, sentence = _tasks_refused.get(task, (0.0, ""))
    return sentence if _clock() < until else None


def forget_claude_away() -> None:
    """Forget what is remembered about Claude, the refused tasks included."""
    global _claude_away
    _claude_away = None
    _tasks_refused.clear()


# --- Picnic searches ---


def note_picnic_search() -> None:
    """One Picnic search of the groomer is being made. Call it for every search, also one that fails."""
    pacer.note_search("groomer.search", now=_clock())


def picnic_searches() -> int:
    """Picnic searches made inside the last PICNIC_WINDOW_S, by anyone (older notes are gone)."""
    return pacer.search_count(now=_clock())


def picnic_free_in(budget: int = PICNIC_BUDGET) -> float:
    """Seconds until fewer than `budget` (at least 1) searches lie inside the window; 0 when that is so now."""
    return pacer.search_free_in(budget, now=_clock())


# --- The pause after a run ---


def pause_after(*, failed: bool, more: bool, more_picnic: bool) -> float:
    """How long the loop waits after a run, unless something changes.

    `failed`: something went wrong; nothing comes sooner than INTERVAL_S.
    `more`: work that needs no Picnic waits beyond a task's limit: FOLLOWUP_S.
    `more_picnic`: Picnic work waits, beyond a task's limit or held back by the
    budget: FOLLOWUP_S, but not before the budget lets a run search again.
    """
    if failed:
        return INTERVAL_S
    pauses = [INTERVAL_S]
    if more:
        pauses.append(FOLLOWUP_S)
    if more_picnic:
        pauses.append(max(FOLLOWUP_S, picnic_free_in()))
    return min(pauses)
