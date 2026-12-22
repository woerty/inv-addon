"""„Bilder nachschlagen" on the inventory page: every product is looked up at Picnic
again, for its picture and for which product its barcode is.

That is two requests for each product, and three for one the catalog does not know
yet. A series like that without a pause got the household's Picnic account blocked
once. So it goes on in the background, PAUSE_S between the products, and ends at the
first request Picnic blocks, wants a login for or does not answer. The next press
goes on with what is left. All of it is kept in memory: after a restart it starts
over.

Whatever is found is committed before the next request goes out, so nobody who books
has to wait for Picnic.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import async_session
from app.models.inventory import InventoryItem
from app.models.picnic import PicnicProduct
from app.services.barcode import lookup_barcode
from app.services.inventory_ops import item_for_update
from app.services.picnic.catalog import PicnicProductData, get_product, picnic_image_url
from app.services.picnic.client import (
    PicnicClientProtocol,
    PicnicNotConfigured,
    PicnicReauthRequired,
    is_block,
)
from app.services.picnic.ean_links import has_gtin, keep_answer
from app.services.picnic.pacing import GAP_S

log = logging.getLogger("inventory.images")

T = TypeVar("T")

#: Between two products. The pacer spaces the requests only from everybody else's.
PAUSE_S = GAP_S
#: A press is answered after this long at the latest: that is enough to say that Picnic
#: refuses the first request, or how a short run ended.
ANSWER_WITHIN_S = 3.0

BLOCKED = "Picnic nimmt gerade keine Anfragen an."
NO_LOGIN = "Picnic-Anmeldung fehlt oder ist abgelaufen."
UNREACHABLE = "Picnic ist gerade nicht erreichbar."
CRASHED = "Unerwarteter Fehler; Einzelheiten stehen im Protokoll des Add-ons."


def _reason_to_stop(exc: Exception) -> str | None:
    """Why no further product is asked about after `exc`; None: it is about this one."""
    if isinstance(exc, PicnicReauthRequired):
        return NO_LOGIN
    # A block may also read like a search that brought something else than a result page.
    if is_block(exc) or getattr(exc, "code", None) == "NO_SEARCH_PAGE":
        return BLOCKED
    if isinstance(exc, OSError):  # requests' own errors too: no answer
        return UNREACHABLE
    return None


class ImageBackfill:
    def __init__(self, session_factory: Callable[[], AsyncSession]) -> None:
        self._sessions = session_factory
        self._task: asyncio.Task[None] | None = None
        #: What is left of the run: ("item", barcode), then ("product", picnic_id).
        self._left: deque[tuple[str, str]] = deque()
        self._total = 0
        self._counts: dict[str, int] = {}
        self._stopped_at: set[tuple[str, str]] = set()  # see _put_off
        self._given_up = 0
        #: Why it ended before the last product.
        self._reason: str | None = None
        self._told = True  # somebody has seen how the last one ended
        self._asked_at = 0.0

    async def press(self, picnic: PicnicClientProtocol | None) -> dict[str, Any]:
        """The button was pressed: start a run, or go on with the rest of the one that
        was stopped, and say how far it is. While one goes on, and once after its end,
        a press only says that. `picnic` None: only the open databases are asked."""
        stopped = None  # why the last one did, if nobody has been told
        if not self._running() and (self._left or self._told):
            if not self._told:
                stopped = self._reason
            self._told = False
            self._task = asyncio.create_task(self._run(picnic), name="image_backfill")
        await asyncio.wait([self._task], timeout=ANSWER_WITHIN_S)
        self._told = not self._running()
        report = self._report()
        if stopped is not None:
            report["message"] = f"Hatte angehalten: {stopped} Dieser Druck macht weiter. {report['message']}"
        return report

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def _running(self) -> bool:
        return self._task is not None and not self._task.done()

    def _report(self) -> dict[str, Any]:
        items, products, left = self._counts["inv_updated"], self._counts["tracked_updated"], len(self._left)
        updated = items + products
        images = f"{updated} Bilder aktualisiert (Inventar: {items}, Picnic-Produkte: {products})"
        looked_up = f"{self._total - left - self._given_up} von {self._total} Produkten nachgeschlagen"
        given_up = f", {self._given_up} aufgegeben" if self._given_up else ""
        done = f"{looked_up}, {left} übrig{given_up}"
        if self._running():
            message = f"Läuft im Hintergrund: {done}. Bisher {images}. Noch einmal drücken zeigt den Stand."
        elif self._reason is not None:
            again = "macht mit dem Rest weiter" if left else "fängt von vorn an"
            message = f"{self._reason} {done}. Bisher {images}. Noch einmal drücken {again}."
        elif given_up:
            message = f"{looked_up}{given_up}: {images}."
        else:
            message = f"{self._total} Produkte nachgeschlagen: {images}."
        return {"message": message, "updated": updated, "diagnostics": dict(self._counts)}

    # --- The run ---

    async def _run(self, picnic: PicnicClientProtocol | None) -> None:
        self._reason = CRASHED  # so also when it is cancelled
        try:
            if not self._left:
                await self._start_over()
            self._reason = await self._work(picnic)
        except Exception:
            log.exception("looking up images crashed")
        log.info("looking up images: %d of %d left, %s", len(self._left), self._total, self._reason or "done")

    async def _start_over(self) -> None:
        self._total, self._stopped_at, self._given_up = 0, set(), 0
        self._counts = dict.fromkeys((
            "total", "inv_total", "inv_updated", "gtin_hit", "gtin_miss", "gtin_err", "search_match",
            "search_no_match", "search_err", "off_hit", "off_miss", "tracked_total", "tracked_updated",
        ), 0)
        async with self._sessions() as db:
            items = list(await db.scalars(select(InventoryItem.barcode).order_by(InventoryItem.id)))
            products = list(await db.scalars(
                select(PicnicProduct.picnic_id)
                .where(PicnicProduct.image_id.is_(None)).order_by(PicnicProduct.picnic_id)
            ))
        self._left.extend(("item", barcode) for barcode in items)
        self._left.extend(("product", picnic_id) for picnic_id in products)
        self._total = len(self._left)
        self._counts.update(total=len(items), inv_total=len(items), tracked_total=len(products))

    async def _work(self, picnic: PicnicClientProtocol | None) -> str | None:
        """Through what is left; why it had to stop before the end."""
        while self._left:
            kind, key = one = self._left[0]
            try:
                await (self._item if kind == "item" else self._product)(picnic, key)
            except PicnicNotConfigured:
                picnic = None
                continue
            except Exception as exc:
                log.warning("looking up the image of %s failed", key, exc_info=True)
                if reason := _reason_to_stop(exc):
                    self._put_off(one)
                    return reason
            self._left.popleft()
        return None

    def _put_off(self, one: tuple[str, str]) -> None:
        """The run stops at `one`: next time it starts with another. Given up at the second
        time, or a product that nobody can ask about would keep the run from ever ending."""
        self._left.popleft()
        if one in self._stopped_at:
            self._given_up += 1
        else:
            self._stopped_at.add(one)
            self._left.append(one)

    async def _pause(self) -> None:
        """Before the first request about a product."""
        await asyncio.sleep(self._asked_at + PAUSE_S - time.monotonic())

    async def _item(self, picnic: PicnicClientProtocol | None, barcode: str) -> None:
        """Picnic's picture wins over any other, the open databases only fill a gap."""
        if not has_gtin(barcode):
            return  # made up here: nobody else knows it
        async with self._sessions() as db:
            item = (await db.execute(
                select(InventoryItem.name, InventoryItem.image_url).where(InventoryItem.barcode == barcode)
            )).one_or_none()
        if item is None or (picnic is None and item.image_url):
            return
        await self._pause()
        try:
            if picnic is not None and await self._from_picnic(picnic, barcode, item.name):
                return
            if not item.image_url:
                await self._from_databases(barcode)
        finally:
            self._asked_at = time.monotonic()

    async def _product(self, picnic: PicnicClientProtocol | None, picnic_id: str) -> None:
        """A product of the catalog without a picture: that covers the restock rules."""
        async with self._sessions() as db:
            product = await get_product(db, picnic_id)
        if picnic is None or product is None or product.image_id:
            return
        await self._pause()
        try:
            hit = await self._search(picnic, picnic_id, product.name)
        finally:
            self._asked_at = time.monotonic()
        if not hit.get("image_id"):
            return
        async with self._sessions() as db:
            if (product := await get_product(db, picnic_id)) is None:
                return
            product.image_id = hit["image_id"]
            product.unit_quantity = hit.get("unit_quantity") or product.unit_quantity
            product.last_price_cents = hit.get("display_price") or product.last_price_cents
            await db.commit()
        self._counts["tracked_updated"] += 1

    async def _from_picnic(self, picnic: PicnicClientProtocol, barcode: str, name: str) -> bool:
        """Keep what Picnic says about the barcode; whether it has a picture."""
        # Not get_article_by_gtin: that takes a block at its first step for "unknown".
        picnic_id = await self._asked(picnic.gtin_picnic_id(barcode), "gtin_err")
        if picnic_id is None:
            self._counts["gtin_miss"] += 1
            return False
        async with self._sessions() as db:
            known = await get_product(db, picnic_id)
        if known is not None:
            name = known.name
        elif article := await self._asked(picnic.get_article(picnic_id), "search_err"):
            name = article.get("name") or name
        hit = await self._search(picnic, picnic_id, name)
        image_id = hit.get("image_id")
        self._counts["gtin_hit"] += 1
        self._counts["search_match" if image_id else "search_no_match"] += 1
        async with self._sessions() as db:
            # The item before the catalog, as the import of a delivery takes them.
            item = await item_for_update(db, barcode)
            await keep_answer(db, PicnicProductData(
                picnic_id=picnic_id, ean=barcode, name=name, unit_quantity=hit.get("unit_quantity"),
                image_id=image_id, last_price_cents=hit.get("display_price"),
            ))
            changed = bool(image_id) and _set_image(item, picnic_image_url(image_id))
            await db.commit()
        self._counts["inv_updated"] += changed
        return bool(image_id)

    async def _from_databases(self, barcode: str) -> None:
        image_url = (await lookup_barcode(barcode)).get("image_url")
        self._counts["off_hit" if image_url else "off_miss"] += 1
        if image_url:
            async with self._sessions() as db:
                changed = _set_image(await item_for_update(db, barcode), image_url)
                await db.commit()
            self._counts["inv_updated"] += changed

    async def _search(self, picnic: PicnicClientProtocol, picnic_id: str, name: str) -> dict[str, Any]:
        """The product as a search for its name shows it, with its image; {} when it does not."""
        groups = await self._asked(picnic.search(name[:40]), "search_err") or []
        hits = (hit for group in groups for hit in group.get("items", []))
        return next((hit for hit in hits if hit.get("id") == picnic_id), {})

    async def _asked(self, request: Awaitable[T], failed: str) -> T | None:
        """Picnic's answer. None, and one more `failed`, when it is only this product that
        it can't say anything about; raises what ends the run."""
        try:
            return await request
        except Exception as exc:
            if isinstance(exc, PicnicNotConfigured) or _reason_to_stop(exc):
                raise
            log.warning("Picnic refused a request for an image", exc_info=True)
            self._counts[failed] += 1
            return None


def _set_image(item: InventoryItem | None, image_url: str) -> bool:
    """Whether the item got another image; not when it is gone meanwhile."""
    if item is None or item.image_url == image_url:
        return False
    item.image_url = image_url
    return True


_backfill = ImageBackfill(session_factory=async_session)


def get_image_backfill() -> ImageBackfill:
    """FastAPI dependency. Tests override it, for their database."""
    return _backfill
