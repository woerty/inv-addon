"""Free-text searches at Picnic for the page and the phone apps. Picnic's answer is
kept for ten minutes, for both, so the same search asks once. (The assistant and the
groomer have a memory and limits of their own.)"""

from __future__ import annotations

import time
from collections import OrderedDict, deque

from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.picnic import PicnicSearchResult
from app.services.picnic.catalog import search_products
from app.services.picnic.client import PicnicClientProtocol

SEARCH_MAX_AGE_S = 600.0
#: Searches kept at once; the oldest goes first.
SEARCH_KEEP = 50
#: Hits taken from one search: each is written to the catalog.
MAX_HITS = 50
#: Searches the page may send to Picnic within a minute, whoever has it open.
PAGE_SEARCHES_PER_MINUTE = 30

_clock = time.monotonic
#: Text -> when it was answered, and the hits; the oldest first.
_kept: OrderedDict[str, tuple[float, list[PicnicSearchResult]]] = OrderedDict()
#: When each of the page's searches within the last minute was let through.
_page: deque[float] = deque()


def _key(query: str) -> str:
    return " ".join(query.lower().split())


def kept_hits(query: str) -> list[PicnicSearchResult] | None:
    """What Picnic said to this search within the last ten minutes. Read it, don't change it."""
    answered_at, hits = _kept.get(_key(query), (0.0, None))
    return hits if hits is not None and _clock() - answered_at < SEARCH_MAX_AGE_S else None


async def search(db: AsyncSession, client: PicnicClientProtocol, query: str) -> list[PicnicSearchResult]:
    """Ask Picnic, and keep the answer; a failure is not kept. One request. Commits."""
    hits = await search_products(db, client, query, limit=MAX_HITS)
    await db.commit()  # search_products has written the hits to the catalog
    _kept.pop(_key(query), None)
    _kept[_key(query)] = (_clock(), hits)
    if len(_kept) > SEARCH_KEEP:
        _kept.popitem(last=False)
    return hits


def admit_page_search() -> bool:
    """Whether the page may send one more search to Picnic now; if so, it counts."""
    now = _clock()
    while _page and now - _page[0] >= 60:
        _page.popleft()
    if len(_page) >= PAGE_SEARCHES_PER_MINUTE:
        return False
    _page.append(now)
    return True


def forget_searches() -> None:
    """Start afresh (between tests)."""
    _kept.clear()
    _page.clear()
