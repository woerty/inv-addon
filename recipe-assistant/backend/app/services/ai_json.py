"""The one way the app asks Claude: a JSON document held to a schema.

Every caller (planning assistant, groomer) goes through ask_json, so all
requests use the same model and settings, and every failure arrives as an
AIError whose message can be shown to the household as it is.
"""

from __future__ import annotations

import logging
from functools import lru_cache

import anthropic

from app.config import get_settings

log = logging.getLogger("ai")

MODEL = "claude-opus-5-5"
#: A safety classifier can decline a request; with this the API retries a
#: declined one on the model Anthropic recommends, inside the same call.
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TOKENS = 16000

#: Answers that are none.
REFUSED = "Claude hat die Anfrage abgelehnt."
TOO_LONG = "Die Antwort wurde zu lang."
NO_ANSWER = "Claude hat keine Antwort geliefert. Bitte noch einmal versuchen."


class AIError(Exception):
    """Claude could not answer; `message` is shown to the household.

    `kind` says why, for callers that word it their own way or stop early:

    - the key or the account: auth (401), no_key, account (402, 403, 404);
    - Claude right now: rate_limit (429), status (5xx), connection;
    - this one request: bad_request (400), rejected (413, 422, ...), refusal,
      max_tokens, empty.
    """

    def __init__(self, message: str, status_code: int = 502, kind: str = "status") -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.kind = kind


@lru_cache
def get_ai_client() -> anthropic.AsyncAnthropic:
    """The Claude client; a FastAPI dependency so tests can swap it.

    Without a key in the add-on options the SDK looks for credentials in the
    environment, which is what a dev machine signed in with `ant auth login`
    has. If it finds none, the first request fails and ask_json reports it.
    """
    return anthropic.AsyncAnthropic(api_key=get_settings().anthropic_api_key or None)


def _no_key() -> AIError:
    return AIError(
        "Kein Anthropic-API-Schlüssel hinterlegt. Bitte in den Add-on-Optionen eintragen.",
        503,
        "no_key",
    )


def has_key(client: anthropic.AsyncAnthropic) -> bool:
    """The client has something to sign in with (an API key, or what the SDK
    found on a dev machine). Whether Claude accepts it only a request tells."""
    return any(getattr(client, name, None) for name in ("api_key", "auth_token", "credentials"))


def require_key(client: anthropic.AsyncAnthropic) -> None:
    """Raise what a request without a key would, before anything is spent on it."""
    if not has_key(client):
        raise _no_key()


def _status_kind(status: int) -> str:
    """AIError.kind for a refused request (401 and 429 have their own texts)."""
    if status in (402, 403, 404):  # no credit, no permission, no such model
        return "account"
    if status == 400:  # malformed, but also: the account's own spend limit is reached
        return "bad_request"
    if status < 500 and status not in (408, 409):  # those two the SDK retries like a 5xx
        return "rejected"
    return "status"


def to_ai_error(exc: Exception) -> AIError | None:
    """What an exception of the SDK means for the household; None for any other
    exception, which the caller should let through."""
    if isinstance(exc, anthropic.AuthenticationError):
        return AIError(
            "Der Anthropic-API-Schlüssel wurde abgelehnt. Bitte in den Add-on-Optionen prüfen.",
            503,
            "auth",
        )
    if isinstance(exc, anthropic.RateLimitError):
        return _busy()
    if isinstance(exc, anthropic.APIStatusError):
        log.warning("claude request failed: %s %s", exc.status_code, exc.message)
        if exc.status_code < 400:
            # The answer had begun; what broke it off is named inside the stream only.
            if exc.type in ("overloaded_error", "rate_limit_error"):
                return _busy()
            return AIError(NO_ANSWER)
        kind = _status_kind(exc.status_code)
        if kind == "account":
            message = (f"Claude nimmt mit diesem Schlüssel keine Anfragen an ({exc.status_code}). "
                       "Bitte das Anthropic-Konto prüfen.")
        else:
            message = f"Claude hat die Anfrage nicht angenommen ({exc.status_code})."
        return AIError(message, kind=kind)
    if isinstance(exc, anthropic.APIConnectionError):
        return AIError(
            "Claude ist nicht erreichbar. Besteht eine Internetverbindung?", kind="connection"
        )
    # Without any credentials the SDK refuses before sending, as a TypeError.
    if isinstance(exc, TypeError) and "authentication" in str(exc):
        return _no_key()
    return None


def _busy() -> AIError:
    return AIError(
        "Claude ist gerade ausgelastet. Bitte gleich noch einmal versuchen.", kind="rate_limit"
    )


async def ask_json(
    client: anthropic.AsyncAnthropic,
    *,
    system: str,
    messages: list[dict],
    schema: dict,
    effort: str = "medium",
    max_tokens: int = MAX_TOKENS,
) -> str:
    """Claude's answer to `messages`: the text of its first text block.

    The API constrains that text to `schema`; parsing it is the caller's job.
    """
    try:
        response = await client.beta.messages.create(
            model=MODEL,
            max_tokens=max_tokens,
            system=system,
            messages=messages,
            # Thinking is always on for this model; effort is the dial.
            output_config={
                "effort": effort,
                "format": {"type": "json_schema", "schema": schema},
            },
            betas=[FALLBACK_BETA],
            fallbacks="default",
        )
    except Exception as exc:
        if (error := to_ai_error(exc)) is None:
            raise
        raise error from exc

    if response.stop_reason == "refusal":
        raise AIError(REFUSED, kind="refusal")
    if response.stop_reason == "max_tokens":
        raise AIError(TOO_LONG, kind="max_tokens")
    text = next((block.text for block in response.content if block.type == "text"), None)
    if text is None:
        raise AIError(NO_ANSWER, kind="empty")
    return text
