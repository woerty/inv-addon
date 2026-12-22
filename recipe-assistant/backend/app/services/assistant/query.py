"""The SQL tool: one read-only SELECT over the v_* views, checked and capped.

Three fences:
1. check_select refuses anything but a single SELECT/WITH over the views
   that calls only the functions listed here (no comments, no writes, no
   catalogs, no tables).
2. The connection is read-only: Postgres through the role assistant_ro
   (SELECT on the views only, read-only transactions, 5 s statement
   timeout, set up by run.sh); SQLite through PRAGMA query_only.
3. run_select caps time, rows, cell length and the size of the result.
   Nothing large leaves the database, neither as a row nor in an error:
   Postgres runs the statement inside _RUN_ON_POSTGRES, SQLite has a limit
   on the size of a value.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import sqlite3
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from functools import lru_cache
from typing import NamedTuple

import asyncpg
from sqlalchemy import event, make_url, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from app.config import get_settings
from app.database import Base
from app.models import views  # noqa: F401  (all models and views registered)
from app.services.assistant.args import SelectArgs
from app.services.assistant.context import ToolContext, ToolError
from app.services.assistant.limits import (
    SQL_MAX_CELL,
    SQL_MAX_CHARS,
    SQL_MAX_ROW_BYTES,
    SQL_MAX_ROWS,
    SQL_POOL_SIZE,
    SQL_POOL_WAIT_S,
    SQL_TIMEOUT_S,
)

FORBIDDEN_WORDS = frozenset({
    "insert", "update", "delete", "merge", "create", "alter", "drop", "truncate", "grant",
    "revoke", "copy", "vacuum", "attach", "detach", "pragma", "set", "reset", "begin", "commit",
    "rollback", "savepoint", "lock", "listen", "notify", "call", "do", "execute", "prepare",
    "into", "returning", "for",
    "uescape",  # U&"!0069nventory" UESCAPE '!' spells a name the checks cannot read
})
FORBIDDEN_PREFIXES = (
    "pg_", "sqlite_", "pragma_", "lo_", "query_to_", "table_to_", "cursor_to_", "database_to_",
    "schema_to_", "dblink", "current_setting", "set_config", "load_extension", "nextval",
    "setval", "currval", "lastval", "txid_",
    "ts_stat", "ts_rewrite",  # run SQL given as a string
)
#: The functions a statement may call. Before adding one: it must not run text
#: as SQL, read settings, files or catalogs, wait, lock or change anything, and
#: its result must not be much larger than its arguments (so no repeat, lpad,
#: rpad, format, replace, generate_series). string_agg and array_to_string can
#: grow to rows times separator; the limits on memory, time and row size hold them.
ALLOWED_FUNCTIONS = frozenset({
    # aggregates
    "count", "sum", "avg", "min", "max", "string_agg", "array_agg", "bool_and", "bool_or",
    "every", "stddev", "stddev_samp", "variance", "percentile_cont", "percentile_disc", "mode",
    # window functions
    "row_number", "rank", "dense_rank", "percent_rank", "cume_dist", "ntile", "lag", "lead",
    "first_value", "last_value", "nth_value",
    # missing values and conversion
    "coalesce", "nullif", "greatest", "least", "cast", "to_number",
    # numbers
    "abs", "ceil", "ceiling", "floor", "round", "trunc", "mod", "div", "power", "sqrt", "ln",
    "sign", "random",
    # text
    "lower", "upper", "initcap", "length", "char_length", "character_length", "trim", "btrim",
    "ltrim", "rtrim", "substring", "substr", "left", "right", "position", "strpos",
    "split_part", "starts_with", "concat", "concat_ws",
    # date and time
    "now", "extract", "date_part", "date_trunc", "date", "age", "to_char", "to_date",
    "to_timestamp", "make_date", "make_interval",
    # lists: arrays, and JSON like v_cat_foods.amounts
    "array_length", "array_to_string", "unnest", "json_array_elements_text",
})
#: Types that take a length or precision. Not char and bit: they pad to it.
_SIZED_TYPES = frozenset({
    "varchar", "varying", "numeric", "decimal", "float", "time", "timestamp", "timestamptz",
})
#: SQL keywords that may stand before a parenthesis.
_KEYWORDS_BEFORE_PAREN = frozenset({
    "all", "and", "any", "array", "as", "between", "by", "case", "cube", "distinct", "else",
    "except", "exists", "filter", "from", "group", "grouping", "having", "ilike", "in",
    "intersect", "join", "lateral", "like", "limit", "materialized", "not", "offset", "on",
    "only", "or", "over", "overlaps", "rollup", "row", "select", "sets", "some", "then", "to",
    "union", "using", "values", "when", "where", "zone",
})
_EXAMPLES = "count, sum, avg, string_agg, round, coalesce, lower, left, date_trunc, to_char, extract"
#: Postgres SQLSTATEs with their own sentence.
_INSUFFICIENT_PRIVILEGE = "42501"  # the role lacks SELECT on a view: grants missing
_QUERY_CANCELED = "57014"  # statement_timeout
#: A value beyond what Postgres can hold, or beyond the memory limit a Postgres
#: process has (supervisord.conf).
_TOO_LARGE_STATES = {"54000", "53200"}
#: Rows taken from SQLite at once.
_BATCH_ROWS = 50

NOT_SET_UP = "SQL ist noch nicht eingerichtet (Add-on neu starten)."
BUSY = "Die Datenbank ist gerade beschäftigt. Bitte gleich noch einmal versuchen."
CONNECTION_LOST = "Die Verbindung zur Datenbank ist abgebrochen. Bitte noch einmal versuchen."
TOO_LARGE = (
    f"Eine Zeile des Ergebnisses ist größer als {SQL_MAX_ROW_BYTES // 1000} kB — lange Spalten "
    "weglassen oder mit left(spalte, 300) kürzen."
)
MORE_ROWS = "Mehr Zeilen vorhanden — mit WHERE oder LIMIT eingrenzen."

_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
#: A literal, a quoted name, a word (as Postgres reads one: any non-ASCII
#: character belongs to it) or any other single character.
_TOKEN = re.compile(
    r"""'(?:[^']|'')*'|"(?:[^"]|"")*"|[A-Za-z_\u0080-\U0010ffff][\w\u0080-\U0010ffff]*|\S"""
)


class QueryRejected(ToolError):
    """check_select refused the statement; the text says why."""


class DatabaseUnavailable(ToolError):
    """There is no connection to be had, whatever the statement."""


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[list]
    row_count: int
    truncated: bool
    note: str


class _Token(NamedTuple):
    kind: str  # "literal", "quoted" (a name), "word" or "other"
    text: str  # lower case; a quoted name without its quotes


def _tokens(statement: str) -> list[_Token]:
    tokens = []
    for found in _TOKEN.findall(statement):
        if found in ("'", '"'):
            raise QueryRejected("Ein Anführungszeichen ist nicht geschlossen.")
        if found[0] == "'":
            tokens.append(_Token("literal", ""))
        elif found[0] == '"':
            tokens.append(_Token("quoted", found[1:-1].replace('""', '"').lower()))
        elif found[0].isalpha() or found[0] == "_" or found[0] >= "\x80":
            tokens.append(_Token("word", found.lower()))
        else:
            tokens.append(_Token("other", found))
    return tokens


def _check_parentheses(tokens: list[_Token]) -> None:
    """Balanced: a clear sentence instead of the database's syntax error."""
    depth = 0
    for token in tokens:
        if token.kind == "other" and token.text in "()":
            depth += 1 if token.text == "(" else -1
            if depth < 0:
                break
    if depth != 0:
        raise QueryRejected("Die Klammern gehen nicht auf.")


def _end_of_names(tokens: list[_Token], i: int) -> int | None:
    """Where the parenthesis after the name at i closes, if only names are in it."""
    end = i + 2
    while end < len(tokens) and (tokens[end].kind in ("word", "quoted") or tokens[end].text == ","):
        end += 1
    return end if end < len(tokens) and tokens[end].text == ")" else None


def _defines_name(tokens: list[_Token], i: int, end: int) -> bool:
    """Whether the name at i, with its parenthesis closing at end, is defined there with
    a column list: AS t(a, b), or WITH t(a, b) AS (SELECT …). Only that place is exempt:
    the same name called elsewhere is still a function."""
    before = tokens[i - 1] if i else None
    if before == _Token("word", "as"):
        return True
    if before not in (_Token("word", "with"), _Token("word", "recursive"), _Token("other", ",")):
        return False
    # Unquoted keywords only: f(x) AS ("select" int) is a function call.
    after = ["" if token.kind == "quoted" else token.text for token in tokens[end + 1 : end + 7]]
    if after[:1] != ["as"]:
        return False
    del after[0]
    if after[:1] == ["not"]:
        del after[0]
    if after[:1] == ["materialized"]:
        del after[0]
    # VALUES (…) is a query, but in f(x) AS (values text) it is a column.
    return after[:1] == ["("] and (
        after[1:2] in (["select"], ["with"]) or after[1:3] == ["values", "("]
    )


def _follows_a_table(tokens: list[_Token], i: int) -> bool:
    """Whether the name at i stands where an alias does: behind a name or a parenthesis."""
    before = tokens[i - 1] if i else _Token("other", "")
    if before.kind == "word":
        return before.text not in _KEYWORDS_BEFORE_PAREN | {"with", "recursive"}
    return before.kind == "quoted" or before.text == ")"


def _check_functions(tokens: list[_Token]) -> None:
    """Every name before a parenthesis is a keyword, a sized type, a name defined there,
    or an allowed function."""
    refused = set()
    for i, (token, following) in enumerate(zip(tokens, tokens[1:])):
        if following == _Token("other", ".") and token.text in (")", "]"):
            if tokens[i + 2 : i + 3] != [_Token("other", "*")]:
                # Postgres reads ('…'::text).f as f('…').
                raise QueryRejected("Die Schreibweise (…).name ist nicht erlaubt.")
        if following != _Token("other", "(") or token.kind not in ("word", "quoted"):
            continue
        if token.kind == "word" and token.text in _KEYWORDS_BEFORE_PAREN:
            continue
        if token.text in ALLOWED_FUNCTIONS or token.text in _SIZED_TYPES:
            continue
        end = _end_of_names(tokens, i)
        if end is None:
            refused.add(token.text)
        elif not _defines_name(tokens, i, end):
            if _follows_a_table(tokens, i):
                name = _listed({token.text})
                raise QueryRejected(
                    f"Vor {name}(…) fehlt AS: Spaltennamen für eine Tabelle nur als "
                    f"„… AS {name}(a, b)“."
                )
            refused.add(token.text)
    if refused:
        raise QueryRejected(
            f"Nicht erlaubte Funktion: {_listed(refused)}. Erlaubt sind z. B. {_EXAMPLES}."
        )


def _listed(names: set[str]) -> str:
    return str(_cell(", ".join(sorted(names))))


def check_select(sql: str) -> str:
    """The statement without trailing semicolons, or QueryRejected with a German sentence."""
    statement = sql.strip().rstrip(";").strip()
    if not statement:
        raise QueryRejected("Die Abfrage ist leer: bitte eine SELECT-Anweisung schicken.")
    if "--" in statement or "/*" in statement:
        raise QueryRejected("Kommentare (-- oder /* */) sind nicht erlaubt, auch nicht in Texten.")
    if "$" in statement:
        raise QueryRejected("Das Zeichen $ ist nicht erlaubt.")
    if "\\" in statement:
        # E'…' literals in Postgres end differently than they look.
        raise QueryRejected("Backslashes sind nicht erlaubt.")
    tokens = _tokens(statement)
    if any(";" in token.text for token in tokens):
        raise QueryRejected("Nur eine Anweisung je Aufruf, ohne Semikolon dazwischen.")
    words = [word for token in tokens for word in _WORD.findall(token.text)]
    if not words or words[0] not in {"select", "with"}:
        raise QueryRejected("Nur Leseabfragen mit SELECT oder WITH sind erlaubt.")
    found = set(words)
    if forbidden := found & FORBIDDEN_WORDS:
        raise QueryRejected(
            f"In einer Leseabfrage nicht erlaubt: {_listed(forbidden)} (auch nicht als Name)."
        )
    if tables := found & (set(Base.metadata.tables) | {"alembic_version"}):
        raise QueryRejected(f"Nur die Sichten v_… sind erlaubt, nicht: {_listed(tables)}.")
    _check_functions(tokens)
    if system := {word for word in found if word.startswith(FORBIDDEN_PREFIXES)}:
        raise QueryRejected(f"Nicht erlaubt: {_listed(system)}.")
    if "information_schema" in found:
        raise QueryRejected(
            "Systemkataloge wie information_schema sind nicht erlaubt; "
            "die Sichten beschreibt describe_schema."
        )
    _check_parentheses(tokens)
    return statement


def _cell(value: object) -> object:
    """One value as JSON can carry it, long text cut."""
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, bytes):
        return "<binär>"
    # Lists and dicts are Postgres arrays, records and JSON.
    cell = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return cell[:SQL_MAX_CELL] + "…" if len(cell) > SQL_MAX_CELL else cell


def json_len(value: object) -> int:
    """Characters of value as the tool loop sends it: compact JSON with umlauts kept."""
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


class _Collector:
    """Builds the result row by row, up to SQL_MAX_ROWS and SQL_MAX_CHARS."""

    def __init__(self, columns: list[str]) -> None:
        self._columns = columns
        self._rows: list[list] = []
        # The result without rows, as long as it can get (longest note, 3-digit count).
        self._size = json_len(asdict(QueryResult(columns, [], SQL_MAX_ROWS, True, MORE_ROWS)))
        if self._size > SQL_MAX_CHARS:
            raise ToolError("Zu viele Spalten für ein Ergebnis — nur die nötigen auswählen.")

    def add(self, raw: Iterable) -> bool:
        """Take one row, or return False: the result is full."""
        row = [_cell(value) for value in raw]
        self._size += json_len(row) + 1  # with its comma
        if len(self._rows) == SQL_MAX_ROWS or self._size > SQL_MAX_CHARS:
            return False
        self._rows.append(row)
        return True

    def result(self, *, truncated: bool) -> QueryResult:
        note = MORE_ROWS if truncated else ""
        return QueryResult(self._columns, self._rows, len(self._rows), truncated, note)


async def _run_on_sqlite(conn: AsyncConnection, statement: str) -> QueryResult:
    # Escaped colons: the statement is sent as written, without bind parameters.
    # max_row_buffer keeps SQLAlchemy from fetching ever larger batches ahead.
    result = await conn.stream(
        text(statement.replace(":", "\\:")), execution_options={"max_row_buffer": _BATCH_ROWS}
    )
    collector = _Collector(list(result.keys()))
    while batch := await result.fetchmany(_BATCH_ROWS):
        if not all(collector.add(row) for row in batch):
            return collector.result(truncated=True)
    return collector.result(truncated=False)


#: Runs the statement in the setting assistant.statement and leaves the answer
#: in assistant.result, as JSON: {"rows": [[…], …], "more": bool}, or
#: {"sqlstate", "message"} if it failed. Both settings end with the transaction.
#:
#: It runs inside Postgres because asyncpg reads whatever the server sends in
#: full, and an error can be as large as a value: CAST(<100 MB of text> AS int)
#: quotes all of it. Here rows are taken one at a time, a row over
#: SQL_MAX_ROW_BYTES is refused (pg_column_size first: it is cheap even for a
#: huge row; the text form catches what is stored compressed), and cells and
#: messages are cut to one character more than SQL_MAX_CELL, so that _cell sees
#: that they were longer. json_each keeps the order and doubled column names.
#: WHEN OTHERS leaves out query_canceled, so the timeout still ends it.
#:
#: An anonymous block and not a function: nothing to install or grant, and
#: nothing a statement could call.
_RUN_ON_POSTGRES = f"""
DO $assistant$
DECLARE
    result refcursor;
    r record;
    row_json text;
    rows_json text := '';
    n integer := 0;
    more boolean := false;
BEGIN
    OPEN result NO SCROLL FOR EXECUTE current_setting('assistant.statement');
    LOOP
        FETCH result INTO r;
        EXIT WHEN NOT FOUND;
        -- _Collector has the exact cap; JSON from Postgres has more spaces.
        IF n = {SQL_MAX_ROWS} OR length(rows_json) > {2 * SQL_MAX_CHARS} THEN
            more := true;
            EXIT;
        END IF;
        IF pg_column_size(r) > {SQL_MAX_ROW_BYTES} THEN
            RAISE program_limit_exceeded;
        ELSIF octet_length(r::text) > {SQL_MAX_ROW_BYTES} THEN
            RAISE program_limit_exceeded;
        END IF;
        SELECT coalesce(json_agg(
            CASE WHEN length(cell.value #>> '{{}}') > {SQL_MAX_CELL + 1}
                 THEN to_json(left(cell.value #>> '{{}}', {SQL_MAX_CELL + 1}))
                 ELSE cell.value END
            ORDER BY cell.position), '[]')
        INTO row_json
        FROM json_each(row_to_json(r)) WITH ORDINALITY AS cell(key, value, position);
        rows_json := rows_json || CASE WHEN n = 0 THEN '' ELSE ',' END || row_json;
        n := n + 1;
    END LOOP;
    PERFORM set_config('assistant.result',
        '{{"rows":[' || rows_json || '],"more":' || more::text || '}}', true);
EXCEPTION WHEN OTHERS THEN
    PERFORM set_config('assistant.result', json_build_object(
        'sqlstate', SQLSTATE, 'message', left(SQLERRM, {SQL_MAX_CELL + 1}))::text, true);
END
$assistant$
"""


async def _run_on_postgres(conn: AsyncConnection, statement: str) -> QueryResult:
    await conn.execute(text("SET TRANSACTION READ ONLY"))
    # Preparing names the columns, also of an empty result. It parses and does
    # not run or plan, so an error here can only quote the statement itself.
    raw = await conn.get_raw_connection()
    prepared = await raw.driver_connection.prepare(statement)
    columns = [column.name for column in prepared.get_attributes()]
    await conn.execute(
        text("SELECT set_config('assistant.statement', :statement, true)"),
        {"statement": statement},
    )
    await conn.exec_driver_sql(_RUN_ON_POSTGRES)
    answer = await conn.scalar(text("SELECT current_setting('assistant.result')"))
    return _from_postgres(columns, answer)


def _from_postgres(columns: list[str], answer: str) -> QueryResult:
    """The answer of _RUN_ON_POSTGRES as a result, or as a ToolError."""
    found = json.loads(answer)
    if "sqlstate" in found:
        raise _error_sentence(found["sqlstate"], found["message"])
    collector = _Collector(columns)
    full = not all(collector.add(row) for row in found["rows"])
    return collector.result(truncated=full or found["more"])


class _BoundedSQLite(sqlite3.Connection):
    """SQLite's own bound: no value (and no stored row) larger than SQL_MAX_ROW_BYTES."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, SQL_MAX_ROW_BYTES)


def _error_sentence(sqlstate: str | None, message: str) -> ToolError:
    if sqlstate == _INSUFFICIENT_PRIVILEGE:
        return ToolError(NOT_SET_UP)
    if sqlstate == _QUERY_CANCELED:
        return ToolError(_timeout_sentence())
    if sqlstate in _TOO_LARGE_STATES:
        return ToolError(TOO_LARGE)
    lines = message.strip().splitlines()
    return ToolError(str(_cell(lines[0])) if lines else "Die Datenbank hat die Abfrage abgelehnt.")


def _database_error(exc: Exception) -> ToolError:
    """An error of the database driver, wrapped by SQLAlchemy or not."""
    orig = getattr(exc, "orig", None) or exc
    cause = orig.__cause__ or orig
    if getattr(cause, "sqlite_errorcode", None) == sqlite3.SQLITE_TOOBIG:
        return ToolError(TOO_LARGE)
    if isinstance(cause, asyncpg.InterfaceError):
        return ToolError(CONNECTION_LOST)
    return _error_sentence(getattr(cause, "sqlstate", None), str(cause))


def _timeout_sentence() -> str:
    return f"Abfrage dauerte länger als {SQL_TIMEOUT_S:g} s."


async def _connect(engine: AsyncEngine) -> AsyncConnection:
    try:
        return await engine.connect()
    except (PoolTimeoutError, TimeoutError) as exc:
        # No connection became free, or Postgres did not accept one in time.
        raise DatabaseUnavailable(BUSY) from exc
    except (SQLAlchemyError, OSError) as exc:
        # The role is missing or refused (run.sh did not set it up): never
        # fall back to the writing connection.
        raise DatabaseUnavailable(NOT_SET_UP) from exc


async def _fetch(conn: AsyncConnection, statement: str) -> QueryResult:
    try:
        if conn.dialect.name == "postgresql":
            return await _run_on_postgres(conn, statement)
        return await _run_on_sqlite(conn, statement)
    except (SQLAlchemyError, asyncpg.PostgresError, asyncpg.InterfaceError) as exc:
        # Preparing goes to asyncpg directly, so its errors come unwrapped.
        raise _database_error(exc) from exc


async def run_select(engine: AsyncEngine, sql: str) -> QueryResult:
    """Check sql, run it on the read-only engine, and return the capped result.

    Raises QueryRejected for a refused statement and ToolError for a database
    error (its first line), a timeout, no free connection, or a missing
    read-only role. Waiting for a connection does not count towards the timeout.

    On Postgres a timeout cancels the query. SQLite (tests, development)
    finishes it in its thread first, so the timeout is reported late there.
    """
    statement = check_select(sql)
    conn = await _connect(engine)
    try:
        return await asyncio.wait_for(_fetch(conn, statement), SQL_TIMEOUT_S)
    except TimeoutError:
        raise ToolError(_timeout_sentence()) from None
    finally:
        await conn.close()


def readonly_engine(url: str) -> AsyncEngine:
    """An engine whose connections cannot write, SQL_POOL_SIZE of them at most."""
    backend = make_url(url).get_backend_name()
    pool = {"pool_size": SQL_POOL_SIZE, "max_overflow": 0, "pool_timeout": SQL_POOL_WAIT_S}
    if backend == "postgresql":
        return create_async_engine(url, **pool, connect_args={
            "timeout": SQL_POOL_WAIT_S,  # for opening a connection
            "server_settings": {
                "default_transaction_read_only": "on",
                "statement_timeout": str(int(SQL_TIMEOUT_S * 1000)),
            },
        })
    if backend == "sqlite":
        engine = create_async_engine(url, **pool, connect_args={"factory": _BoundedSQLite})

        @event.listens_for(engine.sync_engine, "connect")
        def _query_only(dbapi_connection, _record) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA query_only = ON")
            cursor.close()

        return engine
    raise ValueError(f"No read-only engine for {backend} databases.")


@lru_cache
def get_readonly_engine() -> AsyncEngine:
    """The SQL tool's engine (FastAPI dependency): the role assistant_ro on Postgres,
    the database itself with SQLite (development)."""
    settings = get_settings()
    if make_url(settings.database_url).get_backend_name() == "postgresql":
        return readonly_engine(settings.assistant_database_url)
    return readonly_engine(settings.database_url)


async def run_select_tool(ctx: ToolContext, args: SelectArgs) -> dict:
    """Tool run_select: {columns, rows, row_count, truncated, note}."""
    ctx.budget.take("select")
    return asdict(await run_select(ctx.readonly, args.sql))
