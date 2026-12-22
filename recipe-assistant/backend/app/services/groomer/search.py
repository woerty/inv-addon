"""The groomer's Picnic searches: one PicnicSearch per task and run.

A few hundred Picnic requests in a row got the account locked once, so the
searches of a run keep a pause between them, the first failure ends them for
the run, and so does the ceiling of groomer.limits. Each search is noted
there, where the runs that start by themselves look before they search. The
searches go through the process's Picnic pacer (app.services.picnic.pacing),
which sleeps the pause and keeps them GAP_S away from everybody else's Picnic
requests.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.picnic import PicnicSearchResult
from app.services.groomer import limits
from app.services.picnic.catalog import search_products
from app.services.picnic.client import PicnicClientProtocol
from app.services.picnic.pacing import pacer

logger = logging.getLogger("groomer.search")


class PicnicSearch:
    """The Picnic searches of one run: a pause before each but the first, none
    after a failure (`failed`) or beyond the ceiling (`capped`)."""

    def __init__(self, db: AsyncSession, picnic: PicnicClientProtocol | None, pause_s: float,
                 *, hits: int) -> None:
        self.db, self.picnic, self.pause_s, self.hits = db, picnic, pause_s, hits
        self.count = 0
        self.failed = False
        self.capped = False

    @property
    def available(self) -> bool:
        return self.picnic is not None and not self.failed and not self.capped

    async def __call__(self, query: str) -> list[PicnicSearchResult] | None:
        """Up to `hits` products for `query`; None when Picnic failed or must be left alone."""
        if limits.picnic_free_in(limits.PICNIC_CEILING) > 0:
            self.capped = True
            return None
        self.count += 1
        limits.note_picnic_search()  # before it goes out: a failed search counts too
        try:
            hits = await search_products(self.db, self, query, limit=self.hits)
        except Exception:
            logger.warning("picnic search for %r failed", query, exc_info=True)
            self.failed = True
            # Caching a hit may be what failed; the session must stay usable
            # for the answers to the searches before.
            await self.db.rollback()
            return None
        # The hits went into the catalog cache: commit before the next pause,
        # so no write (and no row lock) is held while waiting.
        await self.db.commit()
        return hits

    async def search(self, query: str) -> list[dict[str, Any]]:
        """The request itself, for search_products. Only this is in the slot: the
        hits are written after it, and may wait for a row that somebody has locked
        who is waiting for a slot."""
        async with pacer.slot("groomer.search", self_paced=True,
                              pause_s=self.pause_s if self.count > 1 else None):
            return await self.picnic.search(query)
