"""The assistant's read path: the v_* views, the statement checker, the read-only engine."""

import configparser
import json
import os
import re
import shlex
import subprocess
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import asyncpg
import pytest
import pytest_asyncio
from alembic.config import Config
from alembic.script import ScriptDirectory
from pydantic import ValidationError
from sqlalchemy import func, make_url, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncResult, create_async_engine

from app.config import get_settings
from app.database import Base
from app.models import InventoryItem, Person, StorageLocation
from app.models.views import ALLOWED_VIEWS, VIEWS, schema_text
from app.services.assistant import query
from app.services.assistant.args import (
    CatFoodArgs,
    ConsumptionArgs,
    DescribeSchemaArgs,
    HistoryArgs,
    SearchArgs,
    SelectArgs,
)
from app.services.assistant.context import ToolContext, ToolError, TurnBudget
from app.services.assistant.limits import (
    MAX_SELECTS_PER_TURN,
    SQL_MAX_CELL,
    SQL_MAX_CHARS,
    SQL_MAX_ROW_BYTES,
    SQL_MAX_ROWS,
)
from app.services.assistant.query import (
    QueryRejected,
    check_select,
    readonly_engine,
    run_select,
    run_select_tool,
)
from tests.conftest import TEST_DATABASE_URL, TestingSessionLocal

BACKEND = Path(__file__).resolve().parents[1]
ALEMBIC_INI = BACKEND / "alembic.ini"
RUN_SH = BACKEND.parent / "run.sh"
SUPERVISORD_CONF = BACKEND.parent / "supervisord.conf"

#: The columns each view shows, as agreed in the plan.
EXPECTED_COLUMNS = {
    "v_inventory": [
        "barcode", "name", "quantity", "category", "location", "expiration_date",
        "added_at", "updated_at", "pinned",
    ],
    "v_inventory_log": [
        "id", "barcode", "action", "name", "quantity_before", "quantity_after", "details",
        "logged_at_local",
    ],
    "v_storage_locations": ["id", "name"],
    "v_persons": ["id", "name", "preferences"],
    "v_picnic_products": [
        "picnic_id", "ean", "name", "unit_quantity", "last_price_cents", "last_seen",
    ],
    "v_product_links": ["ean", "picnic_id", "source"],
    "v_restock_rules": [
        "barcode", "picnic_id", "name", "min_quantity", "target_quantity", "updated_at",
    ],
    "v_deliveries": [
        "delivery_id", "status", "delivered_at_utc", "total_price_cents", "line_count", "imported",
    ],
    "v_delivery_lines": [
        "delivery_id", "position", "picnic_id", "name", "unit_quantity", "quantity",
        "price_cents", "line_total_cents",
    ],
    "v_cat_foods": ["id", "name", "unit", "amounts"],
    "v_cat_feedings": ["id", "food", "amount", "unit", "fed_at_utc"],
    "v_dishes": ["id", "name", "description", "instructions", "servings", "draft"],
    "v_dish_ingredients": [
        "dish_id", "position", "name", "amount", "staple", "picnic_id", "picnic_name", "packs",
        "link_state",
    ],
    "v_meal_plan": [
        "id", "day", "slot", "position", "dish_id", "title", "note", "servings", "proposed",
    ],
    "v_meal_plan_persons": ["entry_id", "person_id"],
    "v_groom_log": [
        "id", "created_at", "kind", "target", "summary", "reason", "status", "unsure",
    ],
}

MORE_ROWS = "Mehr Zeilen vorhanden — mit WHERE oder LIMIT eingrenzen."
TOO_LARGE = (
    "Eine Zeile des Ergebnisses ist größer als 100 kB — lange Spalten weglassen oder mit "
    "left(spalte, 300) kürzen."
)
NOT_SET_UP = "SQL ist noch nicht eingerichtet (Add-on neu starten)."
CONNECTION_LOST = "Die Verbindung zur Datenbank ist abgebrochen. Bitte noch einmal versuchen."
BUSY = "Die Datenbank ist gerade beschäftigt. Bitte gleich noch einmal versuchen."


@pytest_asyncio.fixture
async def ro():
    engine = readonly_engine(TEST_DATABASE_URL)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def db_session():
    async with TestingSessionLocal() as session:
        yield session


def _ctx(db, readonly, budget: TurnBudget | None = None) -> ToolContext:
    return ToolContext(
        db=db, thread_id=1, turn_id=1, tool_use_id="toolu_01", picnic=None, readonly=readonly,
        budget=budget or TurnBudget(), now=datetime(2026, 12, 21, 12, 0),
        emit=lambda kind, data: None,
    )


def _compact_json_len(value) -> int:
    """Length of the tool result as the tool loop sends it: compact JSON, umlauts kept."""
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


# ── Views ────────────────────────────────────────────────────────────


async def test_views_exist_after_create_all(ro):
    async with ro.connect() as conn:
        for name in sorted(ALLOWED_VIEWS):
            await conn.execute(text(f"SELECT * FROM {name} LIMIT 1"))


async def test_views_have_the_agreed_columns(ro):
    assert ALLOWED_VIEWS == set(EXPECTED_COLUMNS)
    assert [view.name for view in VIEWS] == list(EXPECTED_COLUMNS)
    async with ro.connect() as conn:
        for name, columns in EXPECTED_COLUMNS.items():
            result = await conn.execute(text(f"SELECT * FROM {name} LIMIT 0"))
            assert list(result.keys()) == columns, name


def test_enum_and_date_columns_are_columns_of_their_view():
    for view in VIEWS:
        assert set(view.enum_columns) <= set(EXPECTED_COLUMNS[view.name]), view.name
        assert set(view.date_columns) <= set(EXPECTED_COLUMNS[view.name]), view.name


async def test_select_over_a_view_returns_columns_and_rows(ro, db_session):
    fridge = StorageLocation(name="Kühlschrank")
    db_session.add_all([
        InventoryItem(barcode="4001", name="Milch", quantity=2, storage_location=fridge),
        InventoryItem(barcode="4002", name="Butter", quantity=1, storage_location=fridge),
    ])
    await db_session.commit()

    result = await run_select(ro, "SELECT name, location FROM v_inventory ORDER BY name")

    assert result.columns == ["name", "location"]
    assert result.rows == [["Butter", "Kühlschrank"], ["Milch", "Kühlschrank"]]
    assert (result.row_count, result.truncated, result.note) == (2, False, "")


async def test_values_come_back_as_json_values(ro):
    result = await run_select(ro, "SELECT X'00FF' AS b, 1.5 AS f, 9e999 AS i, NULL AS n, 'ä' AS t")
    assert result.rows == [["<binär>", 1.5, "inf", None, "ä"]]


def test_postgres_answer_becomes_a_result():
    """What _RUN_ON_POSTGRES leaves behind: JSON arrays, long cells already cut to 301."""
    result = query._from_postgres(["id", "id", "wann", "liste", "lang"], json.dumps({
        "rows": [[1, 2.5, "2026-12-20T18:30:05", ["a", 1], "x" * 301], [2, None, None, {"k": True}, ""]],
        "more": False,
    }))
    assert result.columns == ["id", "id", "wann", "liste", "lang"]
    assert result.rows == [
        [1, 2.5, "2026-12-20T18:30:05", '["a", 1]', "x" * 300 + "…"], [2, None, None, '{"k": true}', ""],
    ]
    assert (result.row_count, result.truncated, result.note) == (2, False, "")

    empty = query._from_postgres(["id", "name"], '{"rows":[],"more":false}')
    assert (empty.columns, empty.rows, empty.truncated) == (["id", "name"], [], False)

    more = query._from_postgres(["id"], '{"rows":[[1]],"more":true}')
    assert (more.rows, more.truncated, more.note) == ([[1]], True, MORE_ROWS)


def test_postgres_answer_is_capped_like_any_result():
    answer = json.dumps({"rows": [["ü" * 301]] * 130, "more": True})
    result = query._from_postgres(["text"], answer)
    assert result.truncated and 0 < result.row_count < 70
    assert _compact_json_len(asdict(result)) <= SQL_MAX_CHARS


@pytest.mark.parametrize(("sqlstate", "message", "sentence"), [
    ("22012", "division by zero\nsecond line", "division by zero"),
    ("22P02", "x" * 301, "x" * 300 + "…"),
    ("42501", "permission denied for view v_persons", NOT_SET_UP),
    ("54000", "program_limit_exceeded", TOO_LARGE),
    ("53200", "out of memory", TOO_LARGE),
])
def test_postgres_error_becomes_a_sentence(sqlstate, message, sentence):
    with pytest.raises(ToolError) as error:
        query._from_postgres(["x"], json.dumps({"sqlstate": sqlstate, "message": message}))
    assert str(error.value) == sentence


# ── The checker ──────────────────────────────────────────────────────


@pytest.mark.parametrize("sql", [
    "DELETE FROM v_inventory",
    "SELECT 1; SELECT 2",
    "SELECT * FROM inventory",
    'SELECT * FROM "inventory"',
    "SELECT * FROM sqlite_master",
    "PRAGMA table_info(x)",
    "WITH x AS (SELECT 1) INSERT INTO persons(name) SELECT 'a'",
    "SELECT pg_read_file('/data/options.json')",
    "SELECT current_setting('x')",
    "SELECT * FROM v_persons -- hi",
    "SELECT * FROM chat_history",
    "SELECT * FROM assistant_messages",
    "SELECT * FROM v_inventory FOR UPDATE",
    # beyond the plan's list
    "",
    " ; ",
    "SELECT * FROM v_persons /* hi */",
    "SELECT $1",
    "SELECT E'\\'' AS a FROM v_persons",
    "SELECT * FROM U&\"!0069nventory\" UESCAPE '!'",
    "SELECT * FROM alembic_version",
    "SELECT * FROM information_schema.tables",
    "SELECT * FROM pg_catalog.pg_tables",
    "SELECT * FROM pragma_table_list",
    'SELECT * FROM"inventory"x',
    "SELECT 'unclosed FROM v_persons",
    "SELECT name AS set FROM v_persons",
    # functions that run SQL given as a string, and what they opened up
    "SELECT * FROM ts_stat('select to_tsvector(rolname) from pg_roles')",
    "SELECT * FROM ts_stat('select to_tsvector(pg_sleep(4)::text)')",
    "SELECT * FROM ts_stat('select to_tsvector(set_config(''a.b'', ''1'', false))')",
    "SELECT * FROM ts_stat('select to_tsvector(content) from chat_history')",
    "SELECT ts_rewrite('a'::tsquery, 'select t, s from x')",
    # any function that is not on the list, however it is written
    "SELECT repeat('x', 1000000000) FROM v_persons",
    "SELECT * FROM generate_series(1, 200)",
    "SELECT repeat ('x', 3)",
    "SELECT repeat\n\t('x', 3)",
    "SELECT \"repeat\"('x', 3)",
    "SELECT \"in\"('x', 3)",
    "SELECT pg_catalog.repeat('x', 3)",
    "SELECT public.\"repeat\"('x', 3)",
    "SELECT ('select 1'::text).ts_stat",
    "SELECT ('x'::text).md5",
    "SELECT (ARRAY['x'])[1].md5",
    "SELECT CAST('x' AS char(10000000))",
    # a name the statement defines is no licence to call the function of that name
    "WITH repeat(a, b) AS (SELECT 1, 2) SELECT repeat('x', 3) FROM repeat",
    "SELECT * FROM v_persons, repeat(name, id) AS (a int)",
    "SELECT * FROM v_persons, repeat(name, id) AS (\"select\" int)",
    "SELECT * FROM v_persons, repeat(name, id) AS (values text)",
    "SELECT * FROM v_persons, repeat(name, id) AS (values \"varchar\"(10))",
    # parentheses that would break out of the size guard around the statement
    "SELECT 1) AS q UNION ALL SELECT name FROM (SELECT name FROM v_persons",
    "SELECT (1",
])
async def test_rejected_statements(ro, sql):
    with pytest.raises(QueryRejected) as rejected:
        await run_select(ro, sql)
    sentence = str(rejected.value)
    assert sentence.endswith(".") and sentence[0].isupper(), sentence


def test_rejection_names_the_table_and_points_to_the_views():
    with pytest.raises(QueryRejected, match=r"^Nur die Sichten v_… sind erlaubt, nicht: inventory\.$"):
        check_select("SELECT * FROM inventory")


def test_a_refused_function_is_named_with_allowed_ones_beside_it():
    with pytest.raises(QueryRejected) as rejected:
        check_select("SELECT Repeat(name, 3), md5(name), count(*) FROM v_persons")
    sentence = str(rejected.value)
    assert sentence.startswith("Nicht erlaubte Funktion: md5, repeat. Erlaubt sind z. B. ")
    assert {"count", "string_agg", "date_trunc", "coalesce"} <= set(re.findall(r"\w+", sentence))


@pytest.mark.parametrize(("sql", "name"), [
    ("SELECT * FROM (VALUES (1, 2)) t(a, b)", "t"),
    ("SELECT * FROM v_persons p(id, name, vorlieben)", "p"),
    ('SELECT * FROM "v_persons" "P"(id)', "p"),
    ("SELECT menge FROM v_cat_foods, json_array_elements_text(amounts::json) m(menge)", "m"),
])
def test_column_names_without_as_are_told_about_the_as(sql, name):
    with pytest.raises(QueryRejected) as rejected:
        check_select(sql)
    assert str(rejected.value) == (
        f"Vor {name}(…) fehlt AS: Spaltennamen für eine Tabelle nur als „… AS {name}(a, b)“."
    )


def test_a_function_with_a_column_named_values_is_refused_as_a_function():
    with pytest.raises(QueryRejected, match=r"^Nicht erlaubte Funktion: repeat\."):
        check_select("SELECT * FROM v_persons, repeat(name, id) AS (values text)")
    # In a name that is defined there, it is a column like any other.
    assert check_select("SELECT values FROM (SELECT 1) AS t(values)")


@pytest.mark.parametrize("sql", [
    "SELECT category, count(*) AS n, SUM(quantity) FROM v_inventory GROUP BY category "
    "HAVING count(*) > 1 AND (sum(quantity) > 2) ORDER BY n DESC",
    "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 5), "
    "m (a, b) AS NOT MATERIALIZED (SELECT i, i FROM n) SELECT * FROM m",
    "SELECT name, row_number() OVER (PARTITION BY category ORDER BY added_at) FROM v_inventory",
    "SELECT lag(quantity, 1) OVER w FROM v_inventory WINDOW w AS (ORDER BY added_at)",
    "SELECT EXTRACT(dow FROM fed_at_utc), count(*) FROM v_cat_feedings GROUP BY 1",
    "SELECT date_trunc('week', logged_at_local) FROM v_inventory_log",
    "SELECT round(avg(amount)::numeric, 2) FROM v_cat_feedings",
    "SELECT round(x::numeric(10, 2), 2) FROM (VALUES (1.234), (2)) AS t(x)",
    "SELECT name FROM v_persons WHERE id IN (1, 2) AND NOT (id = 3 OR (id = 4))",
    "SELECT name FROM v_dishes d WHERE EXISTS (SELECT 1 FROM v_meal_plan m WHERE m.dish_id = d.id)",
    "SELECT COALESCE(location, 'ohne') FROM v_inventory",
    "SELECT COUNT(*) FILTER (WHERE quantity = 0) FROM v_inventory",
    "SELECT CAST(quantity AS varchar(10)), quantity::varchar(5) FROM v_inventory",
    "SELECT to_char(day, 'DD.MM.') FROM v_meal_plan WHERE day BETWEEN current_date AND "
    "current_date + interval '7 days' ORDER BY day",
    "SELECT now() - max(fed_at_utc), \"count\"(*) FROM v_cat_feedings",
    "SELECT s.name FROM v_storage_locations s LEFT JOIN LATERAL (SELECT 1 AS x) AS l ON (true)",
    "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY price_cents) FROM v_delivery_lines",
    "SELECT string_agg(DISTINCT name, ', ') FROM v_persons WHERE lower(name) LIKE ANY (ARRAY['a%'])",
    "SELECT 'repeat(1)' AS text FROM v_persons",
    "(SELECT 1) UNION (SELECT 2)",
    "WITH t(a) AS (VALUES (1), (2)) SELECT ln(a) FROM t",
    "SELECT f.name, m.menge::numeric FROM v_cat_foods f "
    "CROSS JOIN LATERAL json_array_elements_text(f.amounts::json) AS m(menge)",
    "SELECT array_to_string(array_agg(name ORDER BY name), ', '), array_length(array_agg(id), 1), "
    "stddev_samp(id) FROM v_persons",
    "SELECT u.x FROM unnest(ARRAY['a', 'b']) WITH ORDINALITY AS u(x, n) ORDER BY u.n",
])
def test_ordinary_questions_pass(sql):
    assert check_select(sql) == sql


def test_checker_returns_the_statement_without_trailing_semicolon():
    assert check_select("  SELECT 1 ;; ") == "SELECT 1"
    assert check_select("with x as (select 1) select * from x") == (
        "with x as (select 1) select * from x"
    )


async def test_words_inside_string_literals_are_fine(ro):
    result = await run_select(ro, "SELECT name FROM v_inventory WHERE name = 'delete me; now'")
    assert result.rows == []

    # Doubled quotes stay inside the literal, quoted names are just names,
    # colons are no bind parameters.
    result = await run_select(
        ro, "SELECT 'it''s; for update' AS \"Satz\", 'um :zehn' AS zeit",
    )
    assert result.columns == ["Satz", "zeit"]
    assert result.rows == [["it's; for update", "um :zehn"]]


async def test_database_errors_come_back_as_their_first_line(ro):
    with pytest.raises(ToolError) as error:
        await run_select(ro, "SELECT nope FROM v_persons")
    assert not isinstance(error.value, QueryRejected)
    assert str(error.value) == "no such column: nope"


@pytest.mark.parametrize(("error", "sentence"), [
    (asyncpg.UndefinedColumnError('column "nope" does not exist\nline two'),
     'column "nope" does not exist'),
    (asyncpg.QueryCanceledError("canceling statement"), "Abfrage dauerte länger als 5 s."),
    (asyncpg.InsufficientPrivilegeError("permission denied for view v_persons"), NOT_SET_UP),
    (asyncpg.OutOfMemoryError("out of memory"), TOO_LARGE),
    (asyncpg.InvalidTextRepresentationError("x" * 50_000), "x" * 300 + "…"),
    (asyncpg.InterfaceError("connection is closed"), CONNECTION_LOST),
])
async def test_errors_straight_from_asyncpg_become_sentences(ro, monkeypatch, error, sentence):
    """Preparing the statement talks to asyncpg directly, so nothing wraps its errors."""
    async def failing_fetch(self, size=None):
        raise error

    monkeypatch.setattr(AsyncResult, "fetchmany", failing_fetch)
    with pytest.raises(ToolError) as raised:
        await run_select(ro, "SELECT 1")
    assert str(raised.value) == sentence


# ── The read-only connection ─────────────────────────────────────────


async def test_readonly_connection_refuses_writes_even_past_the_checker(ro, db_session):
    with pytest.raises(DBAPIError, match="readonly"):
        async with ro.connect() as conn:
            await conn.execute(text("INSERT INTO persons (name, preferences) VALUES ('Eve', '')"))
            await conn.commit()

    assert await db_session.scalar(select(func.count()).select_from(Person)) == 0


async def test_unreachable_readonly_database_says_sql_is_not_set_up(db_session, tmp_path):
    broken = readonly_engine(f"sqlite+aiosqlite:///{tmp_path}/missing/assistant.db")
    try:
        with pytest.raises(ToolError) as error:
            await run_select_tool(_ctx(db_session, broken), SelectArgs(sql="SELECT 1", purpose="Test"))
    finally:
        await broken.dispose()
    assert str(error.value) == NOT_SET_UP


async def test_a_third_query_at_once_waits_briefly_and_then_says_busy(monkeypatch):
    """Two connections at most: the memory limit of Postgres counts per process."""
    monkeypatch.setattr(query, "SQL_POOL_WAIT_S", 0.05)
    engine = readonly_engine(TEST_DATABASE_URL)
    try:
        async with engine.connect():
            async with engine.connect():
                with pytest.raises(ToolError) as error:
                    await run_select(engine, "SELECT 1")
                assert str(error.value) == BUSY
            assert (await run_select(engine, "SELECT 1")).rows == [[1]]
    finally:
        await engine.dispose()


async def test_a_database_that_accepts_no_connection_in_time_is_busy():
    async def connect():
        raise TimeoutError  # asyncpg's, an OSError like a refused connection

    with pytest.raises(ToolError) as error:
        await run_select(SimpleNamespace(connect=connect), "SELECT 1")
    assert str(error.value) == BUSY


async def test_readonly_engine_uses_the_assistant_role_only_on_postgres(monkeypatch):
    def fresh_engine(database_url: str):
        monkeypatch.setenv("DATABASE_URL", database_url)
        get_settings.cache_clear()
        query.get_readonly_engine.cache_clear()
        return query.get_readonly_engine()

    try:
        engine = fresh_engine("postgresql+asyncpg://recipe:recipe@localhost:5432/recipe")
        assert engine is query.get_readonly_engine()
        assert engine.url == make_url(get_settings().assistant_database_url)
        assert (engine.url.username, engine.url.database) == ("assistant_ro", "recipe")
        assert (engine.pool.size(), engine.pool.timeout()) == (2, 3)
        await engine.dispose()

        engine = fresh_engine(TEST_DATABASE_URL)
        assert engine.url == make_url(TEST_DATABASE_URL)
        await engine.dispose()
    finally:
        query.get_readonly_engine.cache_clear()


# ── Caps ─────────────────────────────────────────────────────────────


async def test_rows_are_capped_and_marked_truncated(ro, db_session):
    db_session.add_all(Person(name=f"Person {i:03}") for i in range(250))
    await db_session.commit()

    result = await run_select(ro, "SELECT id, name FROM v_persons ORDER BY name")

    assert len(result.rows) == result.row_count == SQL_MAX_ROWS == 200
    assert result.rows[-1][1] == "Person 199"
    assert (result.truncated, result.note) == (True, MORE_ROWS)


async def test_long_cells_are_cut(ro, db_session):
    db_session.add(Person(name="Sam", preferences="x" * 1000))
    await db_session.commit()

    result = await run_select(ro, "SELECT preferences FROM v_persons")

    (cell,) = result.rows[0]
    assert len(cell) == SQL_MAX_CELL + 1 == 301
    assert cell == "x" * 300 + "…"
    assert result.truncated is False


async def test_total_size_is_capped(ro, db_session):
    db_session.add_all(Person(name=f"P{i:03}", preferences="ü" * 1000) for i in range(100))
    await db_session.commit()
    ctx = _ctx(db_session, ro)

    result = await run_select_tool(
        ctx, SelectArgs(sql="SELECT name, preferences FROM v_persons ORDER BY name", purpose="Test"),
    )

    assert set(result) == {"columns", "rows", "row_count", "truncated", "note"}
    assert _compact_json_len(result) <= SQL_MAX_CHARS
    assert 0 < result["row_count"] == len(result["rows"]) < 100
    assert (result["truncated"], result["note"]) == (True, MORE_ROWS)
    # One more row would not have fitted.
    with_next = {**result, "rows": [*result["rows"], result["rows"][-1]]}
    assert _compact_json_len(with_next) > SQL_MAX_CHARS


@pytest.fixture
def fetched(monkeypatch):
    """The rows run_select has taken from the database, batch by batch."""
    batches = []
    fetchmany = AsyncResult.fetchmany

    async def recording_fetch(self, size=None):
        batches.append(await fetchmany(self, size))
        return batches[-1]

    monkeypatch.setattr(AsyncResult, "fetchmany", recording_fetch)
    return batches


async def test_a_too_large_row_is_reported_and_never_fetched(ro, db_session, fetched):
    db_session.add(Person(name="Sam", preferences="x" * (SQL_MAX_ROW_BYTES // 2)))
    await db_session.commit()

    # Large, but allowed: fetched, then cut.
    result = await run_select(ro, "SELECT preferences FROM v_persons")
    assert len(result.rows[0][0]) == SQL_MAX_CELL + 1
    assert len(fetched[0]) == 1

    fetched.clear()
    with pytest.raises(ToolError) as error:
        await run_select(ro, "SELECT preferences || preferences || preferences FROM v_persons")
    assert str(error.value) == TOO_LARGE
    assert not any(fetched)


async def test_fetching_stops_once_the_result_is_full(ro, db_session, fetched):
    db_session.add_all(Person(name=f"P{i:03}", preferences="x" * 1000) for i in range(200))
    await db_session.commit()

    result = await run_select(ro, "SELECT preferences FROM v_persons ORDER BY name")

    assert result.truncated and 50 < result.row_count < 100
    assert sum(map(len, fetched)) == 100  # two batches, not all 200


@pytest.mark.skipif("TEST_POSTGRES_URL" not in os.environ, reason="needs a throwaway Postgres")
async def test_run_select_on_postgres(monkeypatch):
    """The path production takes; SQLite never runs it."""
    owner = create_async_engine(os.environ["TEST_POSTGRES_URL"])
    pg = readonly_engine(os.environ["TEST_POSTGRES_URL"])
    from_database = []
    unpack = query._from_postgres
    monkeypatch.setattr(
        query, "_from_postgres",
        lambda columns, answer: from_database.append(len(answer)) or unpack(columns, answer),
    )

    async def error(sql: str) -> str:
        with pytest.raises(ToolError) as raised:
            await run_select(pg, sql)
        return str(raised.value)

    try:
        async with owner.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text(
                "INSERT INTO persons (name, preferences) "
                "SELECT 'P' || lpad(g::text, 3, '0'), repeat('ü', 1000) FROM generate_series(1, 250) g"
            ))

        result = await run_select(pg, "SELECT name, id, id FROM v_persons ORDER BY name DESC")
        assert result.columns == ["name", "id", "id"]
        assert [row[0] for row in result.rows] == [f"P{i:03}" for i in range(250, 50, -1)]
        assert (result.row_count, result.truncated) == (200, True)

        result = await run_select(pg, (
            "SELECT 7 AS i, 2.50 AS n, NULL AS leer, true AS b, date '2026-12-20' AS tag, "
            "timestamp '2026-12-20 18:30:05' AS zeit, ' :x' AS doppelpunkt, preferences "
            "FROM v_persons WHERE id = 1"
        ))
        assert result.rows == [[
            7, 2.5, None, True, "2026-12-20", "2026-12-20T18:30:05", " :x", "ü" * 300 + "…",
        ]]
        result = await run_select(pg, "SELECT id, name, name FROM v_persons WHERE id < 0")
        assert (result.columns, result.rows) == (["id", "name", "name"], [])

        result = await run_select(pg, "SELECT * FROM v_persons ORDER BY id LIMIT 150")
        assert result.truncated and _compact_json_len(asdict(result)) <= SQL_MAX_CHARS

        async with owner.begin() as conn:
            await conn.execute(text(
                "INSERT INTO cat_foods (name, unit, amounts) VALUES ('Nassfutter', 'Beutel', '[0.5, 1]')"
            ))
        result = await run_select(pg, (
            "SELECT f.name, m.menge::numeric, array_to_string(ARRAY['a', 'b'], '+'), "
            "array_length(ARRAY[1, 2], 1), round(ln(1)), (SELECT stddev_samp(x) FROM unnest(ARRAY[1, 1]) AS u(x)) "
            "FROM v_cat_foods f, json_array_elements_text(f.amounts::json) AS m(menge) ORDER BY 2"
        ))
        assert result.rows == [["Nassfutter", 0.5, "a+b", 2, 0, 0], ["Nassfutter", 1, "a+b", 2, 0, 0]]
        # As large as string_agg can make it, and stopped at the same place.
        assert await error(
            "SELECT array_to_string(array_agg(name), left(string_agg(preferences, ''), 1000)) FROM v_persons"
        ) == TOO_LARGE

        assert await error("SELECT nope FROM v_persons") == 'column "nope" does not exist'
        assert await error("SELECT 1 / (id - id) FROM v_persons") == "division by zero"
        all_text = "string_agg(preferences, '')"
        assert await error(f"SELECT {all_text} FROM v_persons") == TOO_LARGE
        cast = await error(f"SELECT CAST({all_text} AS int) FROM v_persons")
        assert cast.startswith("invalid input syntax") and len(cast) == SQL_MAX_CELL + 1
        assert max(from_database) < 3 * SQL_MAX_CHARS

        monkeypatch.setattr(query, "SQL_TIMEOUT_S", 0.2)
        crossed = ", ".join(f"v_persons p{i}" for i in range(6))
        assert "länger als" in await error(f"SELECT count(*) FROM {crossed}")
        monkeypatch.setattr(query, "SQL_TIMEOUT_S", 5)
        assert (await run_select(pg, "SELECT 1 AS eins")).rows == [[1]]
    finally:
        async with owner.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await owner.dispose()
        await pg.dispose()


async def test_too_many_columns_are_refused(ro):
    many = ", ".join(f"{i} AS eine_ziemlich_lange_spalte_nummer_{i}" for i in range(800))
    with pytest.raises(ToolError, match=r"^Zu viele Spalten"):
        await run_select(ro, f"SELECT {many}")


async def test_slow_query_times_out(ro, monkeypatch):
    monkeypatch.setattr(query, "SQL_TIMEOUT_S", 0.01)
    # SQLite runs the query to its end in its thread, so it must have one.
    slow = (
        "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 3000000) "
        "SELECT count(*) FROM n"
    )
    with pytest.raises(ToolError, match="länger als"):
        await run_select(ro, slow)

    # The engine is usable again.
    monkeypatch.setattr(query, "SQL_TIMEOUT_S", 5)
    assert (await run_select(ro, "SELECT 1")).rows == [[1]]


async def test_select_budget_is_per_turn(ro, db_session):
    ctx = _ctx(db_session, ro)
    args = SelectArgs(sql="SELECT 1 AS eins", purpose="Test")
    for _ in range(MAX_SELECTS_PER_TURN):
        assert (await run_select_tool(ctx, args))["rows"] == [[1]]

    with pytest.raises(ToolError, match="Budget für SQL-Abfragen in dieser Antwort aufgebraucht"):
        await run_select_tool(ctx, args)

    # The next answer starts with a fresh budget.
    assert (await run_select_tool(replace(ctx, budget=TurnBudget()), args))["rows"] == [[1]]


@pytest.mark.parametrize(("model", "field", "low", "high"), [
    (ConsumptionArgs, "days", 1, 180),
    (CatFoodArgs, "days", 1, 60),
    (HistoryArgs, "count", 1, 12),
])
def test_argument_bounds(model, field, low, high):
    for value in (low, high):
        assert getattr(model(**{field: value}), field) == value
    for value in (low - 1, high + 1):
        with pytest.raises(ValidationError):
            model(**{field: value})


def test_search_and_schema_argument_bounds():
    assert SearchArgs(query="x" * 80, limit=20).limit == 20
    for bad in ({"query": ""}, {"query": "x" * 81}, {"query": "x", "limit": 0},
                {"query": "x", "limit": 21}):
        with pytest.raises(ValidationError):
            SearchArgs(**bad)
    assert DescribeSchemaArgs().views == []
    with pytest.raises(ValidationError):
        DescribeSchemaArgs(views=["v_persons"] * 7)


# ── Schema text, migration, run.sh ───────────────────────────────────


def test_schema_text_names_every_view_and_no_table():
    description = schema_text()
    words = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", description))

    assert ALLOWED_VIEWS <= words
    assert not words & (set(Base.metadata.tables) | {"alembic_version"})
    assert schema_text() == description


def test_schema_text_describes_every_column():
    for view in VIEWS:
        words = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", view.doc))
        missing = set(EXPECTED_COLUMNS[view.name]) - words
        assert not missing, (view.name, missing)
        assert view.doc in schema_text()


def test_migration_creates_the_same_views():
    migration = ScriptDirectory.from_config(Config(str(ALEMBIC_INI))).get_revision("016").module
    assert frozenset(migration.VIEW_NAMES) == ALLOWED_VIEWS
    assert len(migration.VIEW_NAMES) == len(ALLOWED_VIEWS) == 16


def _run_start_script(tmp_path: Path, *, psql_fails: bool) -> tuple[subprocess.CompletedProcess, list[str]]:
    """Run run.sh with every outside program replaced by a stub that writes to a log.

    `su` gets the SQL piped into psql on stdin and writes it to the log too;
    with psql_fails, the two psql calls that read SQL from stdin fail.
    """
    stubs = tmp_path / "bin"
    stubs.mkdir(parents=True)
    log = tmp_path / "calls.log"
    fail = 'echo "psql: FATAL: kaputt" >&2; exit 3' if psql_fails else "exit 0"
    scripts = {
        "su": f"""
            printf 'su %s\\n' "$3" >> "$LOG"
            case "$3" in
              *ON_ERROR_STOP*) cat >> "$LOG"; {fail} ;;
            esac
            exit 0
        """,
        "alembic": 'printf "alembic %s\\n" "$*" >> "$LOG"',
        "supervisord": 'printf "supervisord\\n" >> "$LOG"',
        "chown": "exit 0",
        "mkdir": "exit 0",
    }
    for name, body in scripts.items():
        stub = stubs / name
        stub.write_text("#!/bin/bash\n" + body)
        stub.chmod(0o755)
    # The only line that needs a real place: the backend directory.
    script = tmp_path / "run.sh"
    script.write_text(RUN_SH.read_text().replace("cd /app/backend", f"cd {tmp_path}"))
    done = subprocess.run(
        ["bash", str(script)], capture_output=True, text=True, stdin=subprocess.DEVNULL,
        env={**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}", "LOG": str(log)},
        timeout=30,
    )
    return done, log.read_text().splitlines()


def test_run_sh_creates_the_readonly_role_and_grants_views_after_migrating(tmp_path):
    source = RUN_SH.read_text()
    assert "assistant_ro" in source
    assert "default_transaction_read_only" in source
    assert "ALTER ROLE assistant_ro SET jit = off;" in source
    migrate = source.index("alembic upgrade head")
    assert source.index("CREATE ROLE assistant_ro") < migrate < source.index("GRANT SELECT")

    # Run it: role first, then the migration, then the grants, then supervisord.
    done, calls = _run_start_script(tmp_path / "ok", psql_fails=False)
    assert done.returncode == 0, done.stderr
    role = next(i for i, line in enumerate(calls) if "CREATE ROLE assistant_ro" in line)
    grant = next(i for i, line in enumerate(calls) if "GRANT SELECT" in line)
    assert role < calls.index("alembic upgrade head") < grant < calls.index("supervisord")
    assert not any(re.search(r"\bON\s+(ALL\s+)?TABLES?\b", line, re.I) for line in calls)

    # A failing psql must never keep the household system from starting:
    # each failure is one line in the log, and start-up goes on.
    done, calls = _run_start_script(tmp_path / "failing", psql_fails=True)
    assert done.returncode == 0, done.stderr
    assert "alembic upgrade head" in calls and calls[-1] == "supervisord", calls
    notes = [line for line in done.stderr.splitlines() if line.startswith("Assistent:")]
    assert len(notes) == 2, done.stderr


def _postgres_start_commands() -> dict[str, list[str]]:
    """How run.sh (for the migrations) and supervisord (for good) start Postgres."""
    in_run_sh = [
        shlex.split(line) for line in RUN_SH.read_text().splitlines()
        if line.startswith("su postgres ") and line.endswith(' start"')
    ]
    assert len(in_run_sh) == 1
    su, user, flag, command = in_run_sh[0]
    assert (su, user, flag) == ("su", "postgres", "-c")
    # Read the way supervisord does: a " ;" or " #" would start a comment.
    config = configparser.RawConfigParser(inline_comment_prefixes=(";", "#"), strict=False)
    config.read_string(SUPERVISORD_CONF.read_bytes().decode("ascii"))
    return {
        "run.sh": ["bash", "-c", command],
        "supervisord.conf": shlex.split(config["program:postgres"]["command"]),
    }


@pytest.mark.parametrize("place", ["run.sh", "supervisord.conf"])
def test_postgres_starts_with_a_memory_limit(tmp_path, place):
    command = _postgres_start_commands()[place]
    for name in ("pg_ctl", "postgres"):
        stub = tmp_path / name
        stub.write_text('#!/bin/bash\necho "$(ulimit -v) $*"\n')
        stub.chmod(0o755)
    command = [part.replace("/usr/lib/postgresql/16/bin", str(tmp_path)) for part in command]

    done = subprocess.run(command, capture_output=True, text=True, timeout=30)
    assert done.stdout.startswith("1048576 -D /data/postgres "), done
    assert (done.returncode, done.stderr) == (0, "")

    # A lower limit that is already there cannot be raised, so ulimit fails:
    # one line in the log, and Postgres starts all the same.
    refused = ["bash", "-c", 'ulimit -v 1000000; exec "$@"', "bash", *command]
    done = subprocess.run(refused, capture_output=True, text=True, timeout=30)
    assert done.stdout.startswith("1000000 -D /data/postgres "), done
    assert done.returncode == 0
    assert done.stderr == "Postgres: Speichergrenze nicht gesetzt, Start ohne Grenze.\n"
