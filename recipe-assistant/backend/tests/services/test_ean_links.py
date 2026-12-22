"""Linking scanned EANs to Picnic products.

Private-label goods are sold under several EANs: the tracked Schlagsahne
rule sat on 4311596460540 while the packs at home scan as 4311501490426 --
both resolve to the same Picnic product, so restock never saw a decrement.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.inventory import InventoryItem
from app.models.picnic import PicnicEanLink, PicnicProduct
from app.models.tracked_product import TrackedProduct
from app.services.picnic.ean_links import (
    link_ean,
    linked_quantity,
    pair_by_hand,
    rule_for_barcode,
    store_answer,
    stored_picnic_id,
)
from app.services.tracked_products import resolve_picnic
from tests.conftest import TestingSessionLocal
from tests.fixtures.picnic.fake_client import FakePicnicClient

RULE_EAN = "4311596460540"
PACK_EAN = "4311501490426"


@pytest_asyncio.fixture
async def db() -> AsyncSession:
    async with TestingSessionLocal() as session:
        yield session


def _client() -> FakePicnicClient:
    client = FakePicnicClient()
    client.gtin_lookup[PACK_EAN] = {"id": "s1028032", "name": "Schlagsahne"}
    return client


async def _rule(db: AsyncSession, barcode: str = RULE_EAN) -> TrackedProduct:
    rule = TrackedProduct(
        barcode=barcode, picnic_id="s1028032", name="Schlagsahne",
        min_quantity=2, target_quantity=3,
    )
    db.add(rule)
    await db.flush()
    return rule


async def test_live_lookup_is_stored_and_reused(db: AsyncSession):
    client = _client()

    assert await link_ean(db, client, PACK_EAN) == "s1028032"
    assert await link_ean(db, client, PACK_EAN) == "s1028032"

    assert client.gtin_calls == [PACK_EAN]
    link = await db.get(PicnicEanLink, PACK_EAN)
    assert (link.picnic_id, link.source) == ("s1028032", "gtin")


async def test_catalog_pairing_answers_without_a_live_call(db: AsyncSession):
    db.add(PicnicProduct(picnic_id="s1028032", ean=RULE_EAN, name="Schlagsahne"))
    await db.flush()
    client = _client()

    assert await stored_picnic_id(db, RULE_EAN) == (True, "s1028032")
    assert await link_ean(db, client, RULE_EAN) == "s1028032"
    assert client.gtin_calls == []
    # A person has said so, not Picnic: they may say otherwise later.
    assert (await db.get(PicnicEanLink, RULE_EAN)).source == "paired"


@pytest.mark.parametrize("barcode", [PACK_EAN, "EIGEN-0001", "picnic:s7"])
async def test_a_pairing_says_more_than_a_stored_miss(db: AsyncSession, barcode):
    """A person has paired it in the import; "Picnic does not know this EAN"
    only is why nobody could look it up."""
    rule = await _rule(db, barcode="picnic:s1028032")
    db.add_all([
        PicnicEanLink(ean=barcode, picnic_id=None),
        PicnicProduct(picnic_id="s1028032", ean=barcode, name="Schlagsahne"),
    ])
    await db.flush()

    assert await stored_picnic_id(db, barcode) == (True, "s1028032")
    assert await rule_for_barcode(db, barcode) is rule


@pytest.mark.parametrize("source", ["gtin", "paired", "equivalent"])
async def test_a_link_to_a_product_says_more_than_a_pairing(db: AsyncSession, source):
    db.add_all([
        PicnicEanLink(ean=PACK_EAN, picnic_id="s1028032", source=source),
        PicnicProduct(picnic_id="s7", ean=PACK_EAN, name="Sahne, Doppelpack"),
    ])
    await db.flush()

    assert await stored_picnic_id(db, PACK_EAN) == (True, "s1028032")


async def test_stored_lookup_never_writes(db: AsyncSession):
    """Request paths use it; only the reconcile may write links."""
    db.add(PicnicProduct(picnic_id="s1028032", ean=RULE_EAN, name="Schlagsahne"))
    await db.flush()

    await stored_picnic_id(db, RULE_EAN)

    assert await db.get(PicnicEanLink, RULE_EAN) is None


async def test_a_miss_is_remembered_for_a_while(db: AsyncSession):
    client = _client()

    assert await link_ean(db, client, "4337256386500") is None
    assert await link_ean(db, client, "4337256386500") is None
    assert client.gtin_calls == ["4337256386500"]


async def test_an_old_miss_is_looked_up_again(db: AsyncSession):
    db.add(PicnicEanLink(
        ean=PACK_EAN, picnic_id=None,
        checked_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(days=31),
    ))
    await db.flush()

    assert await link_ean(db, _client(), PACK_EAN) == "s1028032"


async def test_lookup_failure_raises_and_stores_nothing(db: AsyncSession):
    """A throttled Picnic must never be recorded as "not on Picnic"."""
    class Failing(FakePicnicClient):
        async def gtin_picnic_id(self, ean):
            raise RuntimeError("HTTP_429")

    with pytest.raises(RuntimeError):
        await link_ean(db, Failing(), PACK_EAN)
    assert await db.get(PicnicEanLink, PACK_EAN) is None


async def test_custom_and_synthetic_barcodes_are_never_looked_up(db: AsyncSession):
    client = _client()

    assert await link_ean(db, client, "EIGEN-0001") is None
    assert await link_ean(db, client, "picnic:s1028032") is None
    assert client.gtin_calls == []


async def test_rule_is_found_through_another_ean_of_the_same_product(db: AsyncSession):
    rule = await _rule(db)
    db.add(PicnicEanLink(ean=PACK_EAN, picnic_id="s1028032"))
    await db.flush()

    assert await rule_for_barcode(db, RULE_EAN) is rule
    assert await rule_for_barcode(db, PACK_EAN) is rule
    assert await rule_for_barcode(db, "4014400900057") is None


async def test_unlinked_ean_finds_no_rule_until_linked(db: AsyncSession):
    """No live lookup on request paths: the reconcile links it first."""
    await _rule(db, barcode="picnic:s1028032")

    assert await rule_for_barcode(db, PACK_EAN) is None


async def test_linked_quantity_sums_every_ean_of_the_product(db: AsyncSession):
    rule = await _rule(db, barcode="picnic:s1028032")
    db.add_all([
        InventoryItem(barcode=PACK_EAN, name="E/Schlagsahne", quantity=3),
        InventoryItem(barcode=RULE_EAN, name="Schlagsahne", quantity=1),
        InventoryItem(barcode="4014400900057", name="Milch", quantity=7),
    ])
    db.add_all([
        PicnicEanLink(ean=PACK_EAN, picnic_id="s1028032"),
        PicnicEanLink(ean=RULE_EAN, picnic_id="s1028032"),
        PicnicEanLink(ean="4014400900057", picnic_id="s100"),
    ])
    await db.flush()

    assert await linked_quantity(db, rule) == 4
    assert await linked_quantity(db, rule, exclude_barcode=PACK_EAN) == 1


# ── "Gilt als": links the groomer chose for EANs Picnic does not know ────


def _days_ago(days: int) -> datetime:
    return datetime.now(UTC).replace(tzinfo=None) - timedelta(days=days)


async def test_an_equivalent_link_counts_even_for_a_custom_barcode(db: AsyncSession):
    rule = await _rule(db, barcode="picnic:s1028032")
    db.add_all([
        InventoryItem(barcode="EIGEN-0001", name="Sahne vom Hof", quantity=2),
        PicnicEanLink(ean="EIGEN-0001", picnic_id="s1028032", source="equivalent"),
        InventoryItem(barcode="EIGEN-0002", name="Kuchen", quantity=1),
        PicnicEanLink(ean="EIGEN-0002", picnic_id=None, equivalent_checked_at=_days_ago(0)),
    ])
    await db.flush()

    assert await stored_picnic_id(db, "EIGEN-0001") == (True, "s1028032")
    assert await stored_picnic_id(db, "EIGEN-0002") == (True, None)
    assert await rule_for_barcode(db, "EIGEN-0001") is rule
    assert await linked_quantity(db, rule) == 2


@pytest.mark.parametrize("source", ["paired", "equivalent"])
async def test_gtin_result_resets_the_source(db: AsyncSession, source):
    """Picnic's lookup finds the real product: it replaces a person's and the groomer's choice."""
    db.add(PicnicEanLink(ean=PACK_EAN, picnic_id="s-aehnlich", source=source,
                         equivalent_checked_at=_days_ago(40)))
    await db.flush()

    await store_answer(db, PACK_EAN, "s1028032")
    await store_answer(db, RULE_EAN, None)

    link = await db.get(PicnicEanLink, PACK_EAN)
    assert (link.picnic_id, link.source) == ("s1028032", "gtin")
    assert (await db.get(PicnicEanLink, RULE_EAN)).source == "gtin"


@pytest.mark.parametrize("source", ["paired", "equivalent"])
async def test_what_picnic_confirms_is_picnics_word_from_then_on(db: AsyncSession, source):
    """Or the next slip in an import would still replace it."""
    db.add(PicnicEanLink(ean=PACK_EAN, picnic_id="s1028032", source=source, checked_at=_days_ago(40)))
    await db.flush()

    await store_answer(db, PACK_EAN, "s1028032")
    await pair_by_hand(db, PACK_EAN, "s7")

    link = await db.get(PicnicEanLink, PACK_EAN)
    assert (link.picnic_id, link.source) == ("s1028032", "gtin")
    assert link.checked_at > _days_ago(1)


async def _eans_in_the_catalog(db: AsyncSession) -> dict[str, str | None]:
    return dict((await db.execute(select(PicnicProduct.picnic_id, PicnicProduct.ean))).all())


@pytest.mark.parametrize("answer, left", [("s1028032", None), (None, PACK_EAN)])
async def test_no_other_product_keeps_an_ean_that_picnic_has_named(db: AsyncSession, answer, left):
    """The import would suggest the wrong one again. That Picnic knows none says
    nothing against what a person has paired."""
    db.add_all([
        PicnicProduct(picnic_id="s1028032", name="Schlagsahne", ean=PACK_EAN),
        PicnicProduct(picnic_id="s7", name="Butter", ean=PACK_EAN),
        PicnicProduct(picnic_id="s8", name="Quark", ean=PACK_EAN),
        PicnicProduct(picnic_id="s9", name="Senf", ean=RULE_EAN),
    ])
    await db.flush()

    await store_answer(db, PACK_EAN, answer)

    assert await _eans_in_the_catalog(db) == {"s1028032": PACK_EAN, "s7": left, "s8": left, "s9": RULE_EAN}


@pytest.mark.parametrize("by", ["reconcile", "rule"])
async def test_picnics_answer_wins_over_a_pairing_made_meanwhile(db: AsyncSession, by):
    """In the catalog as well, whoever has asked."""
    class PairedMeanwhile(FakePicnicClient):
        async def _pair(self) -> None:
            async with TestingSessionLocal() as person:
                person.add(PicnicProduct(picnic_id="s7", name="Butter", ean=PACK_EAN))
                await pair_by_hand(person, PACK_EAN, "s7")
                await person.commit()

        async def gtin_picnic_id(self, ean):
            await self._pair()
            return await super().gtin_picnic_id(ean)

        async def get_article_by_gtin(self, ean):
            await self._pair()
            return await super().get_article_by_gtin(ean)

    client = PairedMeanwhile()
    client.gtin_lookup[PACK_EAN] = {"id": "s1028032", "name": "Schlagsahne"}
    await (link_ean if by == "reconcile" else resolve_picnic)(db, client, PACK_EAN)
    await db.commit()

    async with TestingSessionLocal() as fresh:
        link = await fresh.get(PicnicEanLink, PACK_EAN)
        assert (link.picnic_id, link.source) == ("s1028032", "gtin")
        assert (await fresh.get(PicnicProduct, "s7")).ean is None


@pytest.mark.parametrize("source", ["paired", "equivalent"])
async def test_a_gtin_miss_never_wipes_a_link_to_a_product(db: AsyncSession, source):
    db.add(PicnicEanLink(ean=PACK_EAN, picnic_id="s1028032", source=source,
                         checked_at=_days_ago(40)))
    await db.flush()

    await store_answer(db, PACK_EAN, None)

    link = await db.get(PicnicEanLink, PACK_EAN)
    assert (link.picnic_id, link.source) == ("s1028032", source)


async def test_a_link_the_groomer_writes_during_the_lookup_is_respected(db: AsyncSession):
    """The reconcile asks Picnic about an old miss; the groomer links the EAN before the answer comes."""
    class GroomedMeanwhile(FakePicnicClient):
        async def gtin_picnic_id(self, ean):
            async with TestingSessionLocal() as groomer:
                link = await groomer.get(PicnicEanLink, ean)
                link.picnic_id, link.source = "s-aehnlich", "equivalent"
                await groomer.commit()
            return await super().gtin_picnic_id(ean)

    # The session keeps the old rows, as a caller holding them would.
    held = [PicnicEanLink(ean=ean, picnic_id=None, checked_at=_days_ago(31))
            for ean in (PACK_EAN, "4337256386500")]
    db.add_all(held)
    await db.commit()
    client = GroomedMeanwhile()
    client.gtin_lookup[PACK_EAN] = {"id": "s1028032", "name": "Schlagsahne"}

    assert await link_ean(db, client, PACK_EAN) == "s1028032"        # a hit replaces it
    await db.commit()                                                 # as the reconcile does
    assert await link_ean(db, client, "4337256386500") is None        # a miss leaves it
    await db.commit()

    async with TestingSessionLocal() as fresh:
        hit = await fresh.get(PicnicEanLink, PACK_EAN)
        kept = await fresh.get(PicnicEanLink, "4337256386500")
        assert (hit.picnic_id, hit.source) == ("s1028032", "gtin")
        assert (kept.picnic_id, kept.source) == ("s-aehnlich", "equivalent")


async def test_a_pairing_made_during_the_lookup_is_respected(db: AsyncSession):
    """Picnic does not know the EAN, but a person has just said which product it is."""
    class PairedMeanwhile(FakePicnicClient):
        async def gtin_picnic_id(self, ean):
            async with TestingSessionLocal() as person:
                person.add(PicnicEanLink(ean=ean, picnic_id="s1028032", source="paired"))
                await person.commit()

    assert await link_ean(db, PairedMeanwhile(), PACK_EAN) is None
    await db.commit()

    async with TestingSessionLocal() as fresh:
        assert (await fresh.get(PicnicEanLink, PACK_EAN)).picnic_id == "s1028032"


async def test_an_old_miss_is_looked_up_again_and_keeps_its_equivalent_check(db: AsyncSession):
    """The groomer found nothing equivalent; Picnic's answer still changes nothing about that."""
    checked = _days_ago(31)
    for ean in (PACK_EAN, "4337256386500"):
        db.add(PicnicEanLink(ean=ean, picnic_id=None, checked_at=checked, equivalent_checked_at=checked))
    await db.flush()
    client = _client()

    assert await link_ean(db, client, PACK_EAN) == "s1028032"
    assert await link_ean(db, client, "4337256386500") is None

    assert client.gtin_calls == [PACK_EAN, "4337256386500"]
    for ean, picnic_id in ((PACK_EAN, "s1028032"), ("4337256386500", None)):
        link = await db.get(PicnicEanLink, ean)
        assert (link.picnic_id, link.source, link.equivalent_checked_at) == (picnic_id, "gtin", checked)
