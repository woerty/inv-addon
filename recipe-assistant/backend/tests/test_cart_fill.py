"""Who may put a list into the Picnic cart or order it, and when.

Three can reach for the whole cart: "In den Picnic-Korb" on the planner page,
the cart job of the ass3 link (the apps on the phones) and the checkout. What
one of them must not do to the others is the same whoever comes first, so most
tests here run once for the page and once for the phone.
"""

import asyncio
from types import SimpleNamespace

import pytest
from httpx import AsyncClient

from app.main import app
from app.models.tracked_product import TrackedProduct
from app.routers import planner
from app.services import ass3_essen, ass3_link, plan_ops
from app.services.picnic.client import (
    PicnicAPIError,
    PicnicClient,
    PicnicReauthRequired,
    get_picnic_client,
)
from app.services.restock import reconcile_all, restock_lock
from tests.conftest import TestingSessionLocal
from tests.fixtures.picnic.fake_client import FakePicnicClient
from tests.test_ass3_essen import (
    NEEDS,
    _data,
    _fail_adds,
    _failed,
    _finish,
    _hold_adds,
    _lines,
    _link,
    _need_reads,
    _until,
)
from tests.test_ass3_link import Ass3Stub, _cmd

TO_CART = "/api/planner/needs/to-cart"
CHECKOUT = "/api/picnic/cart/checkout"
FILLING = "Gerade wird der Korb gefüllt – gleich noch einmal."
ORDERING = "Gerade wird bestellt – gleich noch einmal."

#: What each of them is told; the page gets it as a 409.
BUSY = {"phone": "busy", "page": FILLING}
ORDERED = {"phone": "busy", "page": ORDERING}
CHANGED = {
    "phone": "changed_meanwhile",
    "page": "Der Korb hat sich inzwischen geändert – bitte die Liste neu ansehen.",
}
UNREAD = {"phone": "cart_unknown", "page": "Der Korb ließ sich nicht lesen – bitte die Liste neu laden."}

both = pytest.mark.parametrize("by", ["phone", "page"])


@pytest.fixture
async def house(monkeypatch, client: AsyncClient):
    """The page, the link and Picnic, as after a start of the add-on."""
    monkeypatch.setenv("PICNIC_MAIL", "test@example.com")
    monkeypatch.setenv("PICNIC_PASSWORD", "secret")
    from app.config import get_settings

    get_settings.cache_clear()
    monkeypatch.setattr(planner, "CART_ADD_PAUSE", 0)
    monkeypatch.setattr(ass3_essen, "CART_JOB_PAUSE_S", 0)
    monkeypatch.setattr(plan_ops, "_live", None)
    monkeypatch.setattr(plan_ops, "_changed_since", False, raising=False)

    picnic, stub = FakePicnicClient(), Ass3Stub()
    picnic.deliveries_summary = []
    picnic.checkout_start_results = [{"order_id": f"ord-{n}", "total_price": 5000} for n in range(9)]
    app.dependency_overrides[get_picnic_client] = lambda: picnic
    link = _link(stub, picnic)
    yield SimpleNamespace(client=client, link=link, picnic=picnic, stub=stub)
    await link.aclose()
    app.dependency_overrides.pop(get_picnic_client, None)


async def _read(house, by: str) -> bool:
    """Read the need, as both do right before they send; whether the cart was in it."""
    if by == "phone":
        return (await _data(house.link, "needs_get", NEEDS))["picnic_live"]
    r = await house.client.get("/api/planner/needs", params=NEEDS)
    assert r.status_code == 200, r.text
    return r.json()["picnic_live"]


async def _send(house, by: str, *picnic_ids: str) -> str:
    """Send the list; "ok" or why not. For the phone the job goes on behind."""
    if by == "phone":
        result = await house.link.execute(_cmd("needs_to_cart", _lines(*picnic_ids)))
        return "ok" if result["ok"] else result["error"]
    r = await house.client.post(TO_CART, json=_lines(*picnic_ids))
    assert r.status_code in (200, 409), r.text
    return "ok" if r.status_code == 200 else r.json()["detail"]["error"]


async def _fill(house, by: str, *picnic_ids: str) -> str:
    """Send the list and wait until it is in the cart."""
    said = await _send(house, by, *picnic_ids)
    if by == "phone" and said == "ok":
        await _finish(house.link)
    return said


def _sending(house, by: str, *picnic_ids: str) -> asyncio.Task[str]:
    return asyncio.create_task(_fill(house, by, *picnic_ids))


async def _checkout(house) -> str:
    r = await house.client.post(CHECKOUT)
    return r.json()["status"] if r.status_code == 200 else f"{r.status_code} {r.json()['detail']['error']}"


def _unreadable(house, monkeypatch):
    async def get_cart() -> dict:
        raise TimeoutError

    monkeypatch.setattr(house.picnic, "get_cart", get_cart)


def _count_reads(house) -> list[str]:
    reads: list[str] = []
    get_cart = house.picnic.get_cart

    async def counted() -> dict:
        reads.append("cart")
        return await get_cart()

    house.picnic.get_cart = counted
    return reads


# ── Only a list counted with the cart as it is ──


@both
async def test_after_a_lost_answer_the_same_list_is_not_bought_again(house, by, monkeypatch):
    asked = _fail_adds(house.picnic, {"s2": TimeoutError()})
    await _read(house, by)
    assert await _fill(house, by, "s1", "s2", "s3") == "ok"

    with monkeypatch.context() as broken:
        _unreadable(house, broken)
        assert await _read(house, by) is False          # so everything counts as missing again
        assert await _fill(house, by, "s1", "s2", "s3") == UNREAD[by]
    assert asked == ["s1", "s2"]

    assert await _read(house, by) is True
    assert await _fill(house, by, "s3") == "ok"
    assert asked == ["s1", "s2", "s3"]


@both
async def test_after_the_start_nobody_knows_the_cart(house, by):
    assert await _fill(house, by, "s1") == UNREAD[by]
    assert house.picnic.added_products == []


@both
@pytest.mark.parametrize("change", ["page", "phone", "fill of the page", "fill of the phone", "order"])
async def test_a_list_from_before_a_change_is_refused(house, by, change):
    await _read(house, by)
    if change == "page":
        await house.client.post("/api/picnic/cart/add", json={"picnic_id": "s1", "count": 1})
    elif change == "phone":
        await _data(house.link, "cart_add", {"picnic_id": "s1", "count": 1})
    elif change == "order":
        assert await _checkout(house) == "FINISHED"
    else:
        assert await _fill(house, change.rpartition(" ")[2], "s1") == "ok"
    before = list(house.picnic.added_products)

    for _ in range(2):  # trying again doesn't help, looking does
        assert await _fill(house, by, "s1") == CHANGED[by]
    assert house.picnic.added_products == before

    await _read(house, by)
    assert await _fill(house, by, "s2") == "ok"
    assert house.picnic.added_products == [*before, ("s2", 1)]


@both
async def test_an_old_list_is_checked_once_more_instead_of_refused(house, by, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(plan_ops, "time", SimpleNamespace(monotonic=lambda: now))
    house.picnic.cart_items = {"s9": 1}
    reads = _count_reads(house)

    await _read(house, by)
    now += 120
    assert await _send(house, by, "s1") == "ok"
    if by == "phone":
        await _finish(house.link)
        reads.remove("cart")                            # the push after the job
    assert reads == ["cart"]                            # two minutes old is good enough

    await _read(house, by)
    now += 121
    assert await _send(house, by, "s2") == "ok"
    if by == "phone":
        await _finish(house.link)
        assert _need_reads(house.link) == 3
    assert reads == ["cart"] * 3

    # Somebody used Picnic's own app meanwhile.
    await _read(house, by)
    now += 121
    house.picnic.cart_items["s3"] = 2
    for _ in range(2):
        assert await _fill(house, by, "s3") == CHANGED[by]
    assert reads == ["cart"] * 5

    await _read(house, by)
    now += 121
    _unreadable(house, monkeypatch)
    assert await _fill(house, by, "s4") == UNREAD[by]
    assert house.picnic.added_products == [("s1", 1), ("s2", 1)]


async def test_the_second_look_counts_as_a_read_of_the_need(house, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(plan_ops, "time", SimpleNamespace(monotonic=lambda: now))
    await _read(house, "phone")
    while _need_reads(house.link) < 10:
        house.link._admit(house.link._need_reads, ass3_link.NEED_READS_PER_WINDOW, 1)
    now += 121
    assert await _fill(house, "phone", "s1") == "rate_limited"
    assert house.picnic.added_products == []

    # And a need that had to do without the cart is no list for it.
    assert await _read(house, "phone") is False
    assert await _fill(house, "phone", "s1") == UNREAD["phone"]


@both
async def test_a_need_read_during_a_fill_is_no_list_for_the_next(house, by):
    """It has half of the cart in it."""
    asked, answer = _hold_adds(house.picnic)
    await _read(house, by)
    filling = _sending(house, by, "s1", "s2")
    await _until(lambda: asked == ["s1"])
    plan_ops.forget_live_cart()                         # a minute later, say: the next need is read live
    reading = asyncio.create_task(_read(house, by))     # the page's comes right after the first add
    await asyncio.sleep(0.05)
    answer.set()
    assert await reading is True
    assert await filling == "ok"

    assert await _fill(house, by, "s2") == CHANGED[by]
    assert house.picnic.added_products == [("s1", 1), ("s2", 1)]


@both
async def test_every_line_of_a_fill_changes_the_cart(house, by):
    """Whoever has read it between two lines, a top-up or the assistant, reads it again.
    A lost answer counts as well."""
    await _read(house, by)
    generations, add = [plan_ops.cart_generation()], house.picnic.add_product

    async def add_product(picnic_id, count=1):
        generations.append(plan_ops.cart_generation())
        if picnic_id == "s3":
            raise TimeoutError
        return await add(picnic_id, count)

    house.picnic.add_product = add_product
    assert await _fill(house, by, "s1", "s2", "s3") == "ok"
    first, *between = generations
    assert [*between, plan_ops.cart_generation()] == [first, first + 1, first + 2, first + 3]


async def test_a_top_up_the_page_waited_for_makes_its_list_old(house):
    await _read(house, "page")
    async with restock_lock:
        filling = _sending(house, "page", "s1")
        await asyncio.sleep(0.05)
        plan_ops.forget_live_cart()                     # what every top-up does
    assert await filling == CHANGED["page"]
    assert house.picnic.added_products == []


# ── One at a time ──


@both
@pytest.mark.parametrize("first", ["phone", "page"])
async def test_a_second_fill_is_told_to_wait(house, by, first):
    asked, answer = _hold_adds(house.picnic)
    await _read(house, first)
    filling = _sending(house, first, "s1", "s2")
    await _until(lambda: asked == ["s1"])

    assert await _send(house, by, "s1", "s2") == BUSY[by]
    answer.set()
    assert await filling == "ok"
    assert house.picnic.added_products == [("s1", 1), ("s2", 1)]

    assert await _fill(house, by, "s1", "s2") == CHANGED[by]  # the first has bought it
    assert len(house.picnic.added_products) == 2


@both
@pytest.mark.parametrize("other", ["phone", "page"])
async def test_of_two_at_the_same_moment_one_is_told_to_wait(house, by, other):
    _asked, answer = _hold_adds(house.picnic)
    await _read(house, by)
    sending = [_sending(house, by, "s1"), _sending(house, other, "s1")]
    # Only the refused one is through before Picnic has answered.
    [refused], [accepted] = await asyncio.wait(sending, timeout=1, return_when=asyncio.FIRST_COMPLETED)
    assert refused.result() in (BUSY[by], BUSY[other])
    answer.set()
    assert await accepted == "ok"
    assert house.picnic.added_products == [("s1", 1)]


@both
async def test_a_cancelled_fill_leaves_the_cart_to_the_next(house, by):
    """The link is closed, the browser goes away."""
    asked, answer = _hold_adds(house.picnic)
    await _read(house, by)
    filling = _sending(house, by, "s1", "s2")
    await _until(lambda: asked == ["s1"])
    cancelled = house.link._cart_task if by == "phone" else filling
    cancelled.cancel()
    await asyncio.gather(cancelled, filling, return_exceptions=True)
    assert cancelled.cancelled()
    if by == "phone":
        job = house.link._cart_job
        assert (job.state, job.failed) == ("stopped", _failed(s1="nicht mehr versucht", s2="nicht mehr versucht"))

    answer.set()
    for next_one in ("phone", "page"):
        assert await _fill(house, next_one, "s2") == CHANGED[next_one]
    await _read(house, by)
    assert await _fill(house, by, "s2") == "ok"
    assert house.picnic.added_products == [("s2", 1)]


async def test_a_job_cancelled_before_its_first_step_leaves_the_cart_too(house):
    await _read(house, "phone")
    assert await _send(house, "phone", "s1") == "ok"
    house.link._cart_task.cancel()
    await asyncio.gather(house.link._cart_task, return_exceptions=True)
    assert await _fill(house, "page", "s1") == "ok"
    assert house.picnic.added_products == [("s1", 1)]


async def test_a_page_fill_that_loses_its_login_leaves_the_cart_to_the_next(house):
    _fail_adds(house.picnic, {"s2": PicnicReauthRequired("no login")})
    await _read(house, "page")
    r = await house.client.post(TO_CART, json=_lines("s1", "s2"))
    assert (r.status_code, r.json()["detail"]["error"]) == (503, "picnic_reauth_required")

    assert await _fill(house, "phone", "s1") == CHANGED["phone"]
    await _read(house, "phone")
    assert await _fill(house, "phone", "s3") == "ok"
    assert house.picnic.added_products == [("s1", 1), ("s3", 1)]


async def test_a_job_that_cannot_start_leaves_the_cart_to_the_next(house):
    await _read(house, "phone")
    house.link._take_picnic_slots(40)
    assert await _fill(house, "phone", "s1") == "rate_limited"
    assert await _fill(house, "page", "s1") == "ok"


# ── Nobody orders half a list ──


@both
async def test_no_order_while_the_cart_is_being_filled(house, by):
    asked, answer = _hold_adds(house.picnic)
    await _read(house, by)
    filling = _sending(house, by, "s1", "s2", "s3")
    await _until(lambda: asked == ["s1"])

    assert await _checkout(house) == f"409 {FILLING}"
    assert house.picnic.checkout_start_calls == []

    answer.set()
    assert await filling == "ok"
    assert await _checkout(house) == "FINISHED"


@both
async def test_no_fill_and_no_second_order_during_an_order(house, by):
    paying, answer = asyncio.Event(), asyncio.Event()
    pay = house.picnic.initiate_payment

    async def held(order_id: str) -> dict:
        paying.set()
        await answer.wait()
        return await pay(order_id)

    house.picnic.initiate_payment = held
    await _read(house, by)
    ordering = asyncio.create_task(_checkout(house))
    await asyncio.wait_for(paying.wait(), 1)

    assert await _send(house, by, "s1") == ORDERED[by]
    assert await _checkout(house) == f"409 {ORDERING}"
    answer.set()
    assert await ordering == "FINISHED"
    assert house.picnic.initiate_payment_calls == ["ord-0"]
    assert await _fill(house, by, "s1") == CHANGED[by]  # it was counted with the ordered cart
    assert house.picnic.added_products == []


async def test_a_refused_order_leaves_the_cart_to_the_next(house):
    house.picnic.checkout_start_results = [{"error": {"code": "MIN_ORDER_VALUE", "message": "Zu wenig"}}]
    assert await _checkout(house) == "409 Zu wenig"
    await _read(house, "page")
    assert await _fill(house, "page", "s1") == "ok"


# ── A block in JSON stops everybody ──

FORBIDDEN = '{"message": "Forbidden"}'
ADD = "/cart/add_product"
blocked = pytest.mark.parametrize("status", [403, 429, 500])
# The library warns on every read of the deliveries.
quiet = pytest.mark.filterwarnings("ignore:The option to show unsummarized deliveries")


@pytest.fixture
def wired(house, picnic_wire):
    """The house with the real client; what it asks ends at `wire`."""
    picnic_wire.answers = {"/deliveries/summary": []}
    picnic = PicnicClient()
    app.dependency_overrides[get_picnic_client] = lambda: picnic
    house.link._picnic_factory = lambda: picnic
    house.wire = picnic_wire
    return house


@quiet
@blocked
async def test_a_blocked_job_stops_and_leaves_picnic_alone(wired, status):
    assert await _read(wired, "phone") is True
    wired.wire.pages = {ADD: (status, FORBIDDEN)}
    wired.wire.paths.clear()
    assert await _fill(wired, "phone", "s1", "s2", "s3") == "ok"

    job = (await _data(wired.link, "cart_job_get"))["job"]
    why = "Picnic nimmt gerade keine Anfragen an"
    assert (job["state"], job["reason"], job["done"], job["added"]) == ("stopped", why, 1, [])
    assert job["failed"] == _failed(s1=why, s2="nicht mehr versucht", s3="nicht mehr versucht")
    assert wired.wire.paths == [ADD]                    # nor for the push after it
    assert ["cart" in snapshot for snapshot in wired.stub.snapshots] == [False]
    assert wired.link._picnic_push_due() is False


@quiet
@blocked
async def test_a_blocked_page_fill_stops(wired, status):
    assert await _read(wired, "page") is True
    wired.wire.pages = {ADD: (status, FORBIDDEN)}
    wired.wire.paths.clear()
    r = await wired.client.post(TO_CART, json=_lines("s1", "s2", "s3"))
    assert r.json() == {"added": [], "failed": [
        {"picnic_id": "s1", "error": f"HTTP_{status}: Forbidden"},
        {"picnic_id": "s2", "error": "nicht mehr versucht"},
        {"picnic_id": "s3", "error": "nicht mehr versucht"},
    ]}
    assert wired.wire.paths == [ADD]


@quiet
@both
@pytest.mark.parametrize("path", ["/cart", "/deliveries/summary"])
@blocked
async def test_a_blocked_read_is_no_empty_cart(wired, by, status, path):
    wired.wire.pages = {path: (status, FORBIDDEN)}
    assert await _read(wired, by) is False
    assert await _fill(wired, by, "s1") == UNREAD[by]
    assert ADD not in wired.wire.paths


@quiet
@blocked
async def test_the_mirror_gets_no_empty_cart_from_a_block(wired, status):
    wired.wire.pages = {"/cart": (status, FORBIDDEN)}
    await wired.link.push_snapshot(picnic=True)
    [snapshot] = wired.stub.snapshots
    assert "cart" not in snapshot


@blocked
async def test_a_blocked_cart_command_is_no_success(wired, status):
    wired.wire.pages = {ADD: (status, FORBIDDEN)}
    result = await wired.link.execute(_cmd("cart_add", {"picnic_id": "s1", "count": 1}))
    # After a 500 it may be in the cart: ass3 takes picnic_error for an open outcome.
    assert result["error"] == ("picnic_error" if status == 500 else "picnic_rejected: Forbidden")
    assert wired.wire.paths == [ADD]


@quiet
@blocked
async def test_a_blocked_reconcile_stops(wired, status):
    async with TestingSessionLocal() as db:
        for n in (1, 2, 3):
            db.add(TrackedProduct(barcode=f"b{n}", picnic_id=f"s{n}", name=f"Ware {n}",
                                  min_quantity=1, target_quantity=2))
        await db.commit()
        wired.wire.pages = {ADD: (status, FORBIDDEN)}
        summary = await reconcile_all(db, PicnicClient())
    assert summary.failed == ["Ware 1", "Ware 2", "Ware 3"]
    assert wired.wire.paths.count(ADD) == 1


@both
async def test_a_refusal_of_one_product_in_json_goes_on(house, by):
    asked = _fail_adds(house.picnic, {"s1": PicnicAPIError("UNAVAILABLE", "Nicht lieferbar", status_code=404)})
    await _read(house, by)
    assert await _fill(house, by, "s1", "s2") == "ok"
    assert asked == ["s1", "s2"]
