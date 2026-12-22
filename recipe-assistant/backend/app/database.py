from collections.abc import AsyncGenerator

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings


class Base(DeclarativeBase):
    pass


engine = create_async_engine(
    get_settings().database_url,
    echo=get_settings().environment == "development",
)

async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with async_session() as session:
        yield session


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """For work that outlives its request (FastAPI dependency, so that tests can swap it)."""
    return async_session


def is_deadlock(exc: DBAPIError) -> bool:
    """Whether Postgres broke this transaction off because it and another one
    waited for each other. Nothing of it is stored: it can start over."""
    return getattr(exc.orig, "sqlstate", None) == "40P01"
