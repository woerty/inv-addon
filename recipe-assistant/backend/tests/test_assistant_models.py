"""Assistant data model: threads, turns, messages, proposals and the delivery archive (migration 016)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from app.models.assistant import (
    AssistantMessage,
    AssistantProposal,
    AssistantThread,
    AssistantTurn,
)
from app.models.picnic import PicnicDelivery, PicnicDeliveryLine
from tests.conftest import TestingSessionLocal

ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"

ANSWER = [
    {"type": "thinking", "thinking": "", "signature": "sig"},
    {"type": "text", "text": "Grüße"},
]


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def _add_thread_with_everything(db, title: str = "Einkauf") -> AssistantThread:
    """Add a thread with one turn, a question and an answer, and one cart proposal."""
    thread = AssistantThread(title=title)
    turn = AssistantTurn(thread=thread, question="Was fehlt?", author="Sam", status="running")
    # The answer is created first, so its id is lower than the question's:
    # only ordering by seq puts the question first.
    AssistantMessage(thread=thread, turn=turn, seq=1, role="assistant", content=ANSWER)
    AssistantMessage(
        thread=thread, turn=turn, seq=0, role="user",
        content=[{"type": "text", "text": "Was fehlt?"}],
    )
    db.add(thread)
    await db.flush()
    # A proposal knows its turn by id only: the turn does not hold its proposals.
    db.add(AssistantProposal(
        thread=thread, turn_id=turn.id, tool_use_id="toolu_01", kind="cart", status="pending",
        payload={"title": "Wocheneinkauf", "lines": [{"picnic_id": "s100", "count": 2}]},
        expires_at=_now() + timedelta(hours=24),
    ))
    return thread


async def test_thread_round_trips_turns_messages_and_proposals():
    async with TestingSessionLocal() as db:
        await _add_thread_with_everything(db)
        await db.commit()

    async with TestingSessionLocal() as db:
        thread = (
            await db.execute(
                select(AssistantThread).options(
                    selectinload(AssistantThread.turns).selectinload(AssistantTurn.messages),
                    selectinload(AssistantThread.messages),
                    selectinload(AssistantThread.proposals),
                )
            )
        ).scalar_one()

        assert (thread.title, thread.last_input_tokens) == ("Einkauf", 0)
        assert thread.created_at is not None and thread.updated_at is not None

        question, answer = thread.messages
        assert answer.id < question.id
        assert [(m.seq, m.role) for m in thread.messages] == [(0, "user"), (1, "assistant")]
        assert answer.content == ANSWER
        assert (question.synthetic, question.created_at is not None) == (False, True)

        (turn,) = thread.turns
        assert [m.seq for m in turn.messages] == [0, 1]
        assert (turn.question, turn.author, turn.status) == ("Was fehlt?", "Sam", "running")
        assert (turn.error, turn.partial_text, turn.models) == ("", "", "")
        assert turn.started_at is not None and turn.finished_at is None
        assert (
            turn.input_tokens, turn.output_tokens, turn.cache_read_tokens,
            turn.cache_write_tokens, turn.cost_usd_micros,
        ) == (0, 0, 0, 0, 0)

        (proposal,) = thread.proposals
        assert proposal.turn_id == turn.id
        assert (proposal.tool_use_id, proposal.kind, proposal.status) == (
            "toolu_01", "cart", "pending",
        )
        assert proposal.payload == {
            "title": "Wocheneinkauf", "lines": [{"picnic_id": "s100", "count": 2}],
        }
        assert (proposal.result, proposal.decided_at, proposal.reported_at) == (None, None, None)
        assert proposal.created_at is not None and proposal.expires_at > proposal.created_at


async def test_a_proposal_without_a_result_has_none_in_the_database_either():
    """SQL NULL, not the JSON value null, so that `result IS NULL` finds it on Postgres too."""
    async with TestingSessionLocal() as db:
        thread = await _add_thread_with_everything(db)
        await db.flush()
        waiting = await db.scalar(select(AssistantProposal).where(AssistantProposal.thread_id == thread.id))
        waiting.result = {"summary": "fertig"}
        await db.flush()
        waiting.result = None
        await db.commit()

        assert await db.scalar(text("SELECT count(*) FROM assistant_proposals WHERE result IS NULL")) == 1

        waiting.payload = None  # a card without content is refused, not stored as null
        with pytest.raises(IntegrityError):
            await db.commit()


async def test_message_seq_is_unique_per_thread():
    async with TestingSessionLocal() as db:
        first, second = AssistantThread(title="eins"), AssistantThread(title="zwei")
        first_turn = AssistantTurn(thread=first, question="a", status="done")
        second_turn = AssistantTurn(thread=second, question="b", status="done")
        AssistantMessage(thread=first, turn=first_turn, seq=0, role="user", content=[])
        db.add_all([first, second])
        await db.commit()

        # The same seq in another thread is fine.
        db.add(AssistantMessage(thread=second, turn=second_turn, seq=0, role="user", content=[]))
        await db.commit()

        db.add(AssistantMessage(thread=first, turn=first_turn, seq=0, role="user", content=[]))
        with pytest.raises(IntegrityError):
            await db.commit()


async def test_deleting_a_thread_deletes_everything_in_it():
    async with TestingSessionLocal() as db:
        doomed = await _add_thread_with_everything(db, "weg")
        kept = await _add_thread_with_everything(db, "bleibt")
        await db.commit()
        doomed_id, kept_id = doomed.id, kept.id

    async with TestingSessionLocal() as db:
        await db.delete(await db.get(AssistantThread, doomed_id))
        await db.commit()

    async with TestingSessionLocal() as db:
        for model in (AssistantTurn, AssistantMessage, AssistantProposal):
            rows = (
                await db.execute(select(model.thread_id, func.count()).group_by(model.thread_id))
            ).all()
            assert [tuple(row) for row in rows] == [(kept_id, 2 if model is AssistantMessage else 1)]
        assert await db.get(AssistantThread, doomed_id) is None


async def test_delivery_archive_keeps_lines_in_order():
    async with TestingSessionLocal() as db:
        db.add(
            PicnicDelivery(
                delivery_id="d-1", status="COMPLETED",
                delivered_at=datetime(2026, 12, 18, 16, 0), window_end=datetime(2026, 12, 18, 17, 0),
                total_price_cents=387,
                # Created out of order: only ordering by position puts them right.
                lines=[
                    PicnicDeliveryLine(
                        position=1, picnic_id="s2", name="Hafermilch", unit_quantity="1 l",
                        quantity=2, price_cents=129, line_total_cents=258,
                    ),
                    PicnicDeliveryLine(position=0, picnic_id="s1", name="Bananen", quantity=1),
                ],
            )
        )
        await db.commit()

    async with TestingSessionLocal() as db:
        delivery = await db.get(PicnicDelivery, "d-1")
        assert (delivery.status, delivery.total_price_cents) == ("COMPLETED", 387)
        assert delivery.delivered_at == datetime(2026, 12, 18, 16, 0)
        assert delivery.window_end == datetime(2026, 12, 18, 17, 0)
        assert delivery.fetched_at is not None
        assert [(line.position, line.name) for line in delivery.lines] == [
            (0, "Bananen"), (1, "Hafermilch"),
        ]
        bananas, oat_milk = delivery.lines
        assert (bananas.unit_quantity, bananas.price_cents, bananas.line_total_cents) == (
            None, None, None,
        )
        assert (oat_milk.quantity, oat_milk.price_cents, oat_milk.line_total_cents) == (2, 129, 258)


def test_migration_016_follows_015_on_a_single_head():
    script = ScriptDirectory.from_config(Config(str(ALEMBIC_INI)))
    assert len(script.get_heads()) == 1
    assert script.get_revision("016").down_revision == "015"


#: The tables migration 016 creates.
TABLES_016 = {
    "assistant_threads", "assistant_turns", "assistant_messages", "assistant_proposals",
    "picnic_deliveries", "picnic_delivery_lines",
}


def _table_shape(inspector, dialect, name: str) -> dict:
    """What a table is, as the database reports it."""
    return {
        "columns": [
            (c["name"], c["type"].compile(dialect=dialect), c["nullable"])
            for c in inspector.get_columns(name)
        ],
        "primary_key": inspector.get_pk_constraint(name)["constrained_columns"],
        "foreign_keys": sorted(
            (tuple(fk["constrained_columns"]), fk["referred_table"],
             tuple(fk["referred_columns"]), fk["options"].get("ondelete"))
            for fk in inspector.get_foreign_keys(name)
        ),
        "indexes": sorted(
            (i["name"], tuple(i["column_names"]), bool(i["unique"]))
            for i in inspector.get_indexes(name)
        ),
        "unique": sorted(
            (u["name"], tuple(u["column_names"])) for u in inspector.get_unique_constraints(name)
        ),
    }


def test_migration_016_builds_what_the_models_describe(tmp_path):
    """016's upgrade on a database in the state of 015 gives the models' tables and the
    views' columns; its downgrade takes all of it away again."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, inspect

    from app.database import Base
    from app.models.views import ALLOWED_VIEWS, VIEWS

    migration = ScriptDirectory.from_config(Config(str(ALEMBIC_INI))).get_revision("016").module
    migrated = create_engine(f"sqlite:///{tmp_path / 'migrated.db'}")
    modelled = create_engine(f"sqlite:///{tmp_path / 'modelled.db'}")
    try:
        # The state of 015: every other table, created one by one (Table.create
        # fires no metadata events, so no views yet).
        with migrated.begin() as conn:
            for table in Base.metadata.sorted_tables:
                if table.name not in TABLES_016:
                    table.create(conn)
            before = set(inspect(conn).get_table_names())
        with modelled.begin() as conn:
            Base.metadata.create_all(conn)

        with migrated.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                migration.upgrade()
            got = inspect(conn)
            assert set(got.get_table_names()) - before == TABLES_016
            want = inspect(modelled)
            for name in sorted(TABLES_016):
                shape = _table_shape(got, conn.dialect, name)
                assert shape == _table_shape(want, conn.dialect, name), name
                assert [(c, nullable) for c, _, nullable in shape["columns"]] == [
                    (c.name, c.nullable) for c in Base.metadata.tables[name].columns
                ], name

            assert set(got.get_view_names()) == ALLOWED_VIEWS
            for view in VIEWS:
                # The migration's frozen SQL against the SQL the models register.
                frozen = conn.execute(text(f"SELECT * FROM {view.name} LIMIT 0")).keys()
                current = conn.execute(text(f"SELECT * FROM ({view.sql}) AS q LIMIT 0")).keys()
                assert list(frozen) == list(current), view.name

        with migrated.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                migration.downgrade()
            after = inspect(conn)
            assert set(after.get_table_names()) == before
            assert after.get_view_names() == []
    finally:
        migrated.dispose()
        modelled.dispose()
