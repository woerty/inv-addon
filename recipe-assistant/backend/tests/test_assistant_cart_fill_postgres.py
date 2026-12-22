"""The cart cards on Postgres: SQLite locks the whole file and never shows two taps
at once. These need a throwaway one: TEST_POSTGRES_URL=postgresql+asyncpg://...
"""

import asyncio
import os

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import tests.test_assistant_cart_fill as cards
from app.database import Base
from app.services.assistant.cart_fill import end_orphaned_fills, fill_cart, running_fills, start_fill
from app.services.assistant.proposals import ProposalConflict, apply_proposal
from app.services.cart_claim import claim_cart
from tests.test_assistant_cart_fill import (  # noqa: F401 - pytest finds the fixtures here
    BUSY,
    _card,
    _stored,
    clock,
    lock,
    locked,
    nothing_runs_on,
    pacer,
    picnic,
    shop,
)

pytestmark = pytest.mark.skipif(
    "TEST_POSTGRES_URL" not in os.environ, reason="needs a throwaway Postgres"
)


@pytest_asyncio.fixture(autouse=True)
async def sessions(monkeypatch):
    engine = create_async_engine(os.environ["TEST_POSTGRES_URL"], pool_size=20)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(cards, "TestingSessionLocal", sessions)
    yield sessions
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


async def test_a_tap_leaves_no_result_from_the_one_before(sessions, picnic):
    """SQL NULL, as on a new card, and not JSON null."""
    await _card(("s1", 1))
    with claim_cart("fill"):
        await fill_cart(1, session_factory=sessions, picnic=picnic)
    assert (await _stored()).result["summary"] == BUSY

    async with sessions() as db:
        await apply_proposal(db, 1, start_cart_fill=lambda _: None)
        assert await db.scalar(text("SELECT result IS NULL FROM assistant_proposals"))


async def test_of_several_taps_at_once_one_starts_the_job(sessions, picnic, shop):
    """With the page reading the conversation all the while."""
    await _card(("s1", 1), status="pending")
    started = []

    def start(proposal_id: int) -> None:
        started.append(start_fill(proposal_id, session_factory=sessions, picnic=picnic))

    async def tap() -> None:
        async with sessions() as db:
            await apply_proposal(db, 1, start_cart_fill=start)

    async def read() -> None:
        async with sessions() as db:
            for _ in range(20):
                await end_orphaned_fills(db)

    ended = await asyncio.wait_for(
        asyncio.gather(*(tap() for _ in range(5)), *(read() for _ in range(5)), return_exceptions=True), 10)
    assert [type(end) for end in ended if end is not None] == [ProposalConflict] * 4
    [job] = started
    await job
    assert running_fills in ({}, {1: job})
    assert shop.added_products == [("s1", 1)]
    assert (await _stored()).status == "done"
