"""The assistant's endpoints on a real Postgres, where several sessions are at work at once
and SQL is taken more strictly: TEST_POSTGRES_URL=postgresql+asyncpg://... (a throwaway one)."""

import os

import pytest

from app.database import get_db, get_session_factory
from app.main import app
from tests.test_assistant_loop_postgres import assistant_env as postgres_env  # noqa: F401
from tests.test_assistant_router import (  # noqa: F401 - the same tests, with the fixture below
    env,
    slow_questions,
    test_a_card_whose_time_is_over_is_expired,
    test_a_tap_and_a_delete_at_once,
    test_a_third_running_turn_is_refused,
    test_a_turn_cut_off_by_a_restart_ends_as_failed,
    test_ask_runs_a_turn_and_the_thread_shows_question_and_answer,
    test_author_comes_from_the_ingress_header,
    test_delete_is_refused_while_a_cart_fill_runs,
    test_delete_removes_the_thread,
    test_of_three_questions_at_once_two_are_asked,
    test_of_two_questions_at_once_one_is_asked,
    test_pages_come_and_go_and_miss_nothing,
    test_reading_a_thread_ends_what_nobody_works_on,
    test_stop_ends_a_running_turn,
    test_threads_are_listed_newest_first,
    test_two_taps_on_one_card_add_once,
    test_whole_flow_never_orders,
)

pytestmark = pytest.mark.skipif(
    "TEST_POSTGRES_URL" not in os.environ, reason="needs a throwaway Postgres"
)


@pytest.fixture
def assistant_env(postgres_env, monkeypatch):  # noqa: F811
    async def db():
        async with postgres_env.sessions() as session:
            yield session
    monkeypatch.setitem(app.dependency_overrides, get_db, db)
    monkeypatch.setitem(app.dependency_overrides, get_session_factory, lambda: postgres_env.sessions)
    return postgres_env
