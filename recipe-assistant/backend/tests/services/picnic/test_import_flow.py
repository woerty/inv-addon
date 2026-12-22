import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models.inventory import InventoryItem
from app.models.log import InventoryLog
from app.models.picnic import (
    PicnicDeliveryImport,
    PicnicEanLink,
    PicnicProduct,
)
from app.models.tracked_product import TrackedProduct
from app.services.meal_plan import stock_by_picnic_id
from app.services.picnic.ean_links import linked_quantity, rule_for_barcode
from app.services.picnic.import_flow import (
    commit_import_decisions,
    fetch_import_candidates,
    merged_lines,
)
from app.schemas.picnic import ImportDecision
from tests.fixtures.picnic.fake_client import FakePicnicClient

TEST_DB = "sqlite+aiosqlite:///./test_import_flow.db"


@pytest_asyncio.fixture
async def session():
    engine = create_async_engine(TEST_DB, echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with Session() as s:
        yield s
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest.fixture
def fake_client() -> FakePicnicClient:
    return FakePicnicClient()


@pytest.mark.asyncio
async def test_fetch_returns_candidates_with_fuzzy_match_suggestions(session, fake_client):
    # Pre-existing inventory with a Vollmilch that should fuzzy-match "Ja! Vollmilch 1L"
    session.add(
        InventoryItem(barcode="4014400900057", name="Vollmilch 3,5%", quantity=1, category="Milch")
    )
    await session.commit()

    response = await fetch_import_candidates(session, fake_client)

    assert len(response.deliveries) == 1
    delivery = response.deliveries[0]
    assert delivery.delivery_id == "del-1"
    assert len(delivery.items) == 2
    milk_item = next(i for i in delivery.items if i.picnic_id == "s100")
    assert milk_item.ordered_quantity == 2
    assert milk_item.best_confidence >= 92
    top = milk_item.match_suggestions[0]
    assert top.inventory_barcode == "4014400900057"


@pytest.mark.asyncio
async def test_fetch_skips_already_imported_deliveries(session, fake_client):
    session.add(PicnicDeliveryImport(delivery_id="del-1", item_count=2))
    await session.commit()

    response = await fetch_import_candidates(session, fake_client)
    assert response.deliveries == []


@pytest.mark.asyncio
async def test_fetch_uses_cached_ean_pairing_for_deterministic_match(session, fake_client):
    """When picnic_products has an ean column set (learned from prior cart-sync
    or scan), the import flow short-circuits fuzzy matching for that SKU."""
    # Prior state: picnic_id s100 is already in cache with ean "999"
    session.add(PicnicProduct(picnic_id="s100", ean="999", name="Ja! Vollmilch 1 L"))
    session.add(InventoryItem(barcode="999", name="Milk (ancient mislabel)", quantity=1, category="x"))
    await session.commit()

    response = await fetch_import_candidates(session, fake_client)
    milk_item = next(i for i in response.deliveries[0].items if i.picnic_id == "s100")
    assert milk_item.best_confidence == 100.0
    assert milk_item.match_suggestions[0].inventory_barcode == "999"
    assert "known mapping" in milk_item.match_suggestions[0].reason


@pytest.mark.asyncio
async def test_commit_match_existing_increments_quantity_and_caches_ean(session, fake_client):
    session.add(InventoryItem(barcode="4014400900057", name="Vollmilch 3,5%", quantity=3, category="Milch"))
    await session.commit()

    result = await commit_import_decisions(
        session,
        fake_client,
        delivery_id="del-1",
        decisions=[
            ImportDecision(
                picnic_id="s100",
                action="match_existing",
                target_barcode="4014400900057",
            ),
            ImportDecision(picnic_id="s200", action="skip"),
        ],
    )
    await session.commit()

    from sqlalchemy import select
    row = (await session.execute(
        select(InventoryItem).where(InventoryItem.barcode == "4014400900057")
    )).scalar_one()
    assert row.quantity == 5  # was 3, delivery had 2

    # The match action should have cached the ean on picnic_products.s100
    cached = (await session.execute(
        select(PicnicProduct).where(PicnicProduct.picnic_id == "s100")
    )).scalar_one()
    assert cached.ean == "4014400900057"

    # Dedup record written
    imp = (await session.execute(
        select(PicnicDeliveryImport).where(PicnicDeliveryImport.delivery_id == "del-1")
    )).scalar_one()
    assert imp.item_count == 2  # both decisions counted (match + skip)

    assert result.imported == 1
    assert result.skipped == 1


@pytest.mark.asyncio
async def test_commit_create_new_with_synthetic_barcode(session, fake_client):
    await commit_import_decisions(
        session,
        fake_client,
        delivery_id="del-1",
        decisions=[
            ImportDecision(
                picnic_id="s100",
                action="create_new",
                storage_location="Küche",
            ),
            ImportDecision(picnic_id="s200", action="skip"),
        ],
    )
    await session.commit()

    from sqlalchemy import select
    row = (await session.execute(
        select(InventoryItem).where(InventoryItem.barcode == "picnic:s100")
    )).scalar_one()
    assert row.name == "Ja! Vollmilch 1 L"
    assert row.quantity == 2


@pytest.mark.asyncio
async def test_commit_scanned_ean_during_create_promotes_and_caches(session, fake_client):
    await commit_import_decisions(
        session,
        fake_client,
        delivery_id="del-1",
        decisions=[
            ImportDecision(
                picnic_id="s100",
                action="create_new",
                scanned_ean="4014400900057",
                storage_location="Küche",
            ),
            ImportDecision(picnic_id="s200", action="skip"),
        ],
    )
    await session.commit()

    from sqlalchemy import select
    row = (await session.execute(
        select(InventoryItem).where(InventoryItem.barcode == "4014400900057")
    )).scalar_one()
    assert row.quantity == 2

    cached = (await session.execute(
        select(PicnicProduct).where(PicnicProduct.picnic_id == "s100")
    )).scalar_one()
    assert cached.ean == "4014400900057"


@pytest.mark.parametrize("barcode,decision", [
    ("b1", {"action": "match_existing", "target_barcode": "b1"}),
    ("b1", {"action": "create_new", "scanned_ean": "b1"}),
    ("picnic:s100", {"action": "create_new"}),
])
async def test_a_delivery_fills_a_row_from_zero(session, fake_client, barcode, decision):
    """Rows below 0 are left from before scan-outs stopped at 0."""
    session.add(InventoryItem(barcode=barcode, name="Milch", quantity=-1))
    await session.commit()

    await commit_import_decisions(session, fake_client, "del-1", [ImportDecision(picnic_id="s100", **decision)])
    await session.commit()

    assert (await session.scalar(select(InventoryItem))).quantity == 2


@pytest.mark.parametrize("decision", [
    {"action": "match_existing", "target_barcode": "b1"},
    {"action": "create_new", "scanned_ean": "b1"},
])
@pytest.mark.parametrize("before,after,source", [
    (None, "s100", "paired"),  # never looked up
    ({"picnic_id": None}, "s100", "paired"),  # Picnic does not know the EAN
    ({"picnic_id": "s7", "source": "paired"}, "s100", "paired"),  # what a person said before
    ({"picnic_id": "s7"}, "s7", "gtin"),  # Picnic's own answer, or a pairing the reconcile stored before 2.66
    ({"picnic_id": "s7", "source": "equivalent"}, "s7", "equivalent"),  # the groomer's choice
    ({"picnic_id": "s100"}, "s100", "gtin"),  # Picnic says the same
])
async def test_a_pairing_counts_for_the_restock_at_once(session, fake_client, decision, before, after, source):
    """But it takes no packs away from the rule of another product, unless a
    person had given them to it: then the catalog forgets that as well."""
    rule = TrackedProduct(barcode="picnic:s100", picnic_id="s100", name="Milch", min_quantity=1, target_quantity=2)
    session.add_all([
        rule, InventoryItem(barcode="b1", name="Milch", quantity=3),
        PicnicProduct(picnic_id="s7", ean="b1", name="Butter"),
    ])
    if before is not None:
        session.add(PicnicEanLink(ean="b1", **before))
    await session.commit()

    await commit_import_decisions(session, fake_client, "del-1", [ImportDecision(picnic_id="s100", **decision)])
    await session.commit()

    link = await session.get(PicnicEanLink, "b1", populate_existing=True)
    assert (link.picnic_id, link.source) == (after, source)
    assert await linked_quantity(session, rule) == (5 if after == "s100" else 0)
    assert (await session.get(PicnicProduct, "s7", populate_existing=True)).ean == (None if after == "s100" else "b1")


async def test_picnics_own_answer_stands_in_the_catalog_as_well(session, fake_client):
    """Or the next import would suggest the wrong product again, and the page show its image."""
    session.add_all([
        InventoryItem(barcode="b1", name="Butter", quantity=3), PicnicEanLink(ean="b1", picnic_id="s7"),
        PicnicProduct(picnic_id="s7", ean="b1", name="Butter"), PicnicProduct(picnic_id="s100", ean="b0", name="Milch"),
    ])
    await session.commit()
    await commit_import_decisions(session, fake_client, "del-1", [
        ImportDecision(picnic_id="s100", action="match_existing", target_barcode="b1"),
    ])
    await session.commit()
    eans = dict((await session.execute(select(PicnicProduct.picnic_id, PicnicProduct.ean))).all())
    assert (eans["s7"], eans["s100"]) == ("b1", "b0")
    assert (await session.scalar(select(InventoryItem))).quantity == 5  # the person's word for the packs


async def test_two_lines_go_to_the_same_new_row(session, fake_client):
    await commit_import_decisions(session, fake_client, "del-1", [
        ImportDecision(picnic_id="s100", action="create_new", scanned_ean="b1"),
        ImportDecision(picnic_id="s200", action="create_new", scanned_ean="b1"),
    ])
    await session.commit()
    assert (await session.scalar(select(InventoryItem))).quantity == 2 + 1
    # Of two products for one barcode the last one said is the one.
    assert (await session.get(PicnicEanLink, "b1")).picnic_id == "s200"
    assert (await session.get(PicnicProduct, "s200", populate_existing=True)).ean == "b1"


@pytest.mark.asyncio
async def test_commit_idempotent_on_already_imported_delivery(session, fake_client):
    session.add(PicnicDeliveryImport(delivery_id="del-1", item_count=2))
    await session.commit()

    with pytest.raises(ValueError, match="already imported"):
        await commit_import_decisions(
            session,
            fake_client,
            delivery_id="del-1",
            decisions=[],
        )


def _line(picnic_id: str, name: str, quantity: int) -> dict:
    return {"price": 99 * quantity, "items": [{
        "id": picnic_id, "name": name, "decorators": [{"type": "QUANTITY", "quantity": quantity}]}]}


#: s100 on three lines, as Picnic does with an offer.
SPLIT = {"delivery_id": "del-1", "status": "COMPLETED", "orders": [
    {"items": [_line("s100", "Milch", 1), _line("s200", "Nudeln", 1), _line("s100", "Milch", 1)]},
    {"items": [_line("s100", "Milch", 2)]},
]}


def test_lines_of_one_product_are_added_up():
    lines = merged_lines(SPLIT)
    assert [(line["picnic_id"], line["quantity"], line["price_cents"]) for line in lines] == [
        ("s100", 4, 99), ("s200", 1, 99),
    ]


async def test_the_page_books_all_units_of_a_product(session, fake_client):
    fake_client.delivery_details["del-1"] = SPLIT
    session.add(InventoryItem(barcode="b1", name="Milch", quantity=1))
    await session.commit()
    [delivery] = (await fetch_import_candidates(session, fake_client)).deliveries
    assert [(i.picnic_id, i.ordered_quantity) for i in delivery.items] == [("s100", 4), ("s200", 1)]

    match = ImportDecision(picnic_id="s100", action="match_existing", target_barcode="b1")
    # Three times: a page that was open since before had one line for each of Picnic's.
    await commit_import_decisions(session, fake_client, "del-1", [match] * 3)
    await session.commit()
    assert (await session.scalar(select(InventoryItem))).quantity == 5
    [entry] = await session.scalars(select(InventoryLog))
    assert (entry.action, entry.details, entry.name, entry.quantity_before, entry.quantity_after) == (
        "import", "Picnic-Lieferung", "Milch", 1, 5)


async def test_packs_without_an_ean_count_for_the_rule_and_the_planner(session, fake_client):
    """Else both would buy them again."""
    rule = TrackedProduct(barcode="4014400900057", picnic_id="s100", name="Milch", min_quantity=1, target_quantity=5)
    session.add(rule)
    await session.commit()
    await commit_import_decisions(session, fake_client, "del-1", [ImportDecision(picnic_id="s100", action="create_new")])
    await session.commit()
    assert await linked_quantity(session, rule) == 2
    assert await rule_for_barcode(session, "picnic:s100") is rule
    assert await stock_by_picnic_id(session, ["s100", "s200"]) == ({"s100": 2}, {"4014400900057", "picnic:s100"})


async def test_a_placeholder_is_not_remembered_as_an_ean(session, fake_client):
    session.add_all([InventoryItem(barcode="picnic:s100", name="Milch", quantity=1),
                     PicnicProduct(picnic_id="s100", ean="b1", name="Milch")])
    await session.commit()
    await commit_import_decisions(session, fake_client, "del-1", [
        ImportDecision(picnic_id="s100", action="match_existing", target_barcode="picnic:s100")])
    await session.commit()
    assert (await session.get(PicnicProduct, "s100", populate_existing=True)).ean == "b1"
    assert (await session.scalar(select(InventoryItem))).quantity == 3


@pytest.mark.asyncio
async def test_a_product_on_several_lines_is_booked_in_completely(session, fake_client):
    """Picnic has a line per unit for some products."""
    line = {"type": "ORDER_LINE", "price": 109, "items": [
        {"type": "ORDER_ARTICLE", "id": "s100", "name": "Vollmilch", "decorators": [{"type": "QUANTITY", "quantity": 1}]},
    ]}
    fake_client.delivery_details = {"del-1": {"delivery_id": "del-1", "orders": [{"items": [line, line, line]}]}}

    items = (await fetch_import_candidates(session, fake_client)).deliveries[0].items
    assert [(i.picnic_id, i.ordered_quantity) for i in items] == [("s100", 3)]

    await commit_import_decisions(session, fake_client, "del-1", [ImportDecision(picnic_id="s100", action="create_new")])
    row = await session.scalar(select(InventoryItem).where(InventoryItem.barcode == "picnic:s100"))
    assert row.quantity == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("status, offered", [("COMPLETED", 1), ("CURRENT", 0), ("CANCELLED", 0)])
async def test_only_what_was_delivered_can_be_booked_in(session, fake_client, status, offered):
    fake_client.deliveries_summary = [{"delivery_id": "del-1", "status": status}]
    assert len((await fetch_import_candidates(session, fake_client)).deliveries) == offered
