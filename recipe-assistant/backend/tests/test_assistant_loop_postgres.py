"""The answers whose end depends on the database, on a real Postgres: there an error leaves
the transaction unusable until it is rolled back, and text columns refuse NUL.

SQLite does neither, so these need a throwaway one: TEST_POSTGRES_URL=postgresql+asyncpg://...
"""

import os

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from tests.assistant_fakes import AssistantEnv, FakeResponse, FakeStreamingAI, make_env, text
from tests.test_assistant_loop import (  # noqa: F401 - the same tests, with the fixture below
    test_a_blank_question_is_refused_before_anything_is_written,
    test_a_question_with_text_no_database_takes_is_cleaned,
    test_a_stop_before_a_card_is_stored_leaves_none,
    test_a_stop_while_a_card_is_being_stored_leaves_a_card_claude_knows_of,
    test_a_stop_while_a_round_is_being_saved_does_not_show_its_text_twice,
    test_a_stop_while_the_end_is_being_written_changes_nothing,
    test_a_turn_that_is_done_stays_done_when_the_stop_comes_late,
    test_an_unreadable_round_counts_with_its_tokens,
    test_decided_proposals_are_reported_once_in_the_next_question,
    test_display_items_tell_each_turn_in_order,
    test_first_question_carries_the_household_call_written_by_the_server,
    test_interrupted_turns_are_failed_on_startup,
    test_refusal_keeps_the_transcript_sendable_and_says_so,
    test_simple_answer_streams_text_and_is_stored,
    test_stop_in_the_middle_of_the_text_keeps_what_was_seen,
    test_stop_keeps_finished_rounds_and_closes_open_tool_uses,
    test_the_hard_time_limit_ends_the_answer_like_a_stop,
    test_the_next_tool_has_a_clean_session_after_a_database_error,
    transcript,
)
from tests.test_assistant_order import test_an_order_from_consumption_and_patterns  # noqa: F401

pytestmark = pytest.mark.skipif(
    "TEST_POSTGRES_URL" not in os.environ, reason="needs a throwaway Postgres"
)


@pytest_asyncio.fixture
async def assistant_env(monkeypatch) -> AssistantEnv:
    url = os.environ["TEST_POSTGRES_URL"]
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    env = make_env(monkeypatch, async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False), url)
    yield env
    await env.readonly.dispose()
    await engine.dispose()


async def test_the_protocol_keeps_what_a_text_column_would_not(assistant_env):
    env, thread_id = assistant_env, await assistant_env.thread()
    odd = "Reis\x00 \x1b und „Käse“ 🧀"
    turn = await env.ask(FakeStreamingAI([FakeResponse([text(odd)])]), thread_id)
    assert turn.status == "done"
    assert (await transcript(env, thread_id))[-1]["content"] == [text(odd)]


async def test_two_answers_at_once_do_not_mix(assistant_env):
    env = assistant_env
    threads = [await env.thread() for _ in range(2)]
    turns = [await env.start(FakeStreamingAI([FakeResponse([text(f"Antwort {t}")])]), t) for t in threads]
    for thread_id, turn_id in zip(threads, turns):
        await env.events(turn_id)
        assert (await transcript(env, thread_id))[-1]["content"] == [text(f"Antwort {thread_id}")]
