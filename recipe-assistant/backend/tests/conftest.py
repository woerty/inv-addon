import asyncio
from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import main
from app.database import Base, get_db, get_session_factory
from app.main import app
from app.services import image_backfill, restock_queue
from app.services.assistant import picnic_reads
from app.services.assistant.hub import hub
from app.services.image_backfill import ImageBackfill, get_image_backfill
from app.services.picnic import searches
from app.services.picnic.client import get_picnic_client
from app.services.picnic.pacing import pacer
from app.services.restock_queue import RestockQueue, configured_picnic, get_api_queue
from tests.fixtures.picnic.wire import PicnicWire

TEST_DATABASE_URL = "sqlite+aiosqlite:///./test.db"

engine = create_async_engine(TEST_DATABASE_URL, echo=False)
TestingSessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


@pytest.fixture(scope="session")
def event_loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest_asyncio.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture(autouse=True)
def isolate_the_start(monkeypatch):
    """What the add-on writes at its start (main.lifespan) goes to the test database,
    not to the one a developer's .env names."""
    monkeypatch.setattr(main, "async_session", TestingSessionLocal)


@pytest.fixture(autouse=True)
def isolate_picnic_credentials(monkeypatch):
    """Keep a developer's real .env credentials out of the test suite.

    Settings reads backend/.env, which on a dev machine may contain real Picnic
    credentials + token path. That would flip the Picnic feature flag on and even
    let tests hit the live API. Force everything empty by default (env vars
    override .env); tests that need credentials set them explicitly afterward
    (pytest runs autouse fixtures before explicitly-requested ones).
    """
    from app.config import get_settings

    monkeypatch.setenv("PICNIC_MAIL", "")
    monkeypatch.setenv("PICNIC_EMAIL", "")
    monkeypatch.setenv("PICNIC_PASSWORD", "")
    monkeypatch.setenv("PICNIC_TOKEN_PATH", "/tmp/nonexistent-test-picnic-token.json")
    monkeypatch.setenv("ASS3_URL", "")
    monkeypatch.setenv("ASS3_TOKEN", "")
    monkeypatch.setenv("GROOMER_ENABLED", "true")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def picnic_wire(monkeypatch, tmp_path, isolate_picnic_credentials):
    """For tests of the real Picnic client: it has a token, and what it sends ends here."""
    from python_picnic_api2.session import PicnicAPISession

    from app.config import get_settings
    from app.services.picnic.client import reset_picnic_client

    token = tmp_path / "picnic_token.json"
    token.write_text('{"token": "old"}')
    monkeypatch.setenv("PICNIC_MAIL", "test@example.com")
    monkeypatch.setenv("PICNIC_PASSWORD", "secret")
    monkeypatch.setenv("PICNIC_TOKEN_PATH", str(token))
    get_settings.cache_clear()
    reset_picnic_client()
    wire = PicnicWire()
    monkeypatch.setattr(PicnicAPISession, "get_adapter", lambda session, url: wire)
    yield wire
    wire.over.set()
    reset_picnic_client()


@pytest.fixture(autouse=True)
def reset_picnic_pacer():
    """Every test starts with an empty Picnic pacer: no search notes, no last
    request (one left by an earlier test would make a groomer test wait for
    real), and a fresh lock (a lock must not outlive its test's event loop).
    Nor does the assistant rest from a failure in an earlier test, or anybody find the
    hits of an earlier search."""
    pacer.reset()
    picnic_reads.forget_rest()
    searches.forget_searches()


@pytest.fixture(autouse=True)
def reset_assistant_hub():
    """The database starts its ids anew in every test, so must the events of the turns."""
    hub.reset()


@pytest.fixture(autouse=True)
def mock_lookup_barcode():
    """Mock the barcode lookup to avoid real HTTP calls during tests."""
    found = AsyncMock(return_value={"name": "Testprodukt", "category": "Testkategorie"})
    with patch("app.routers.inventory.lookup_barcode", new=found), patch.object(
        image_backfill, "lookup_barcode", new=found
    ):
        yield


@pytest_asyncio.fixture(autouse=True)
async def page_queue(setup_db, isolate_picnic_credentials, monkeypatch):
    """What the page, the scanner and the assistant's cards leave short is checked against
    the restock rules in the background, on the test database, at the Picnic that the test
    has given the routes. A test that wants to see that sets RESTOCK_SETTLE_S to 0 and
    waits for `page_queue.idle()`."""
    queue = RestockQueue(
        session_factory=TestingSessionLocal,
        picnic_factory=lambda: app.dependency_overrides.get(get_picnic_client, configured_picnic)(),
    )
    app.dependency_overrides[get_api_queue] = lambda: queue
    monkeypatch.setattr(restock_queue, "_api_queue", queue)  # for calls without FastAPI
    yield queue
    await queue.aclose()


@pytest_asyncio.fixture(autouse=True)
async def images(setup_db, monkeypatch):
    """„Bilder nachschlagen" on the test database, without its pause; a press is answered
    when the run is over."""
    backfill = ImageBackfill(session_factory=TestingSessionLocal)
    app.dependency_overrides[get_image_backfill] = lambda: backfill
    monkeypatch.setattr(image_backfill, "PAUSE_S", 0)
    monkeypatch.setattr(image_backfill, "ANSWER_WITHIN_S", 60)
    yield backfill
    await backfill.aclose()


async def override_get_db() -> AsyncGenerator[AsyncSession, None]:
    async with TestingSessionLocal() as session:
        yield session


app.dependency_overrides[get_db] = override_get_db
app.dependency_overrides[get_session_factory] = lambda: TestingSessionLocal


@pytest_asyncio.fixture
async def client() -> AsyncGenerator[AsyncClient, None]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
