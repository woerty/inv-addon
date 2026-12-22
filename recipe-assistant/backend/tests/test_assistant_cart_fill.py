"""The cart job: what a tap on a cart card puts into the Picnic cart, and what the card says after.

Picnic is a fake, the pacer sleeps on a clock moved by hand. Nothing waits,
nothing leaves the machine.
"""

import asyncio
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
import requests
from sqlalchemy.exc import OperationalError

from app import main
from app.config import Settings
from app.models import TrackedProduct
from app.models.assistant import AssistantProposal, AssistantThread, AssistantTurn
from app.services import ass3_essen, plan_ops, restock, restock_queue
from app.services.assistant import cart_fill, picnic_reads
from app.services.assistant.cart_fill import (
    end_interrupted_fills,
    end_orphaned_fills,
    fill_cart,
    is_filling,
    running_fills,
    start_fill,
    stop_fills,
)
from app.services.assistant.limits import PICNIC_REST_S
from app.services.assistant.picnic_reads import AssistantPicnic, rest, resting_for
from app.services.assistant.proposals import ProposalConflict, apply_proposal, card, dismiss_proposal
from app.services.cart_claim import CartBusy, claim_cart
from app.services.picnic.client import PicnicAPIError, PicnicReauthRequired
from app.services.picnic.pacing import GAP_S, PicnicPacer
from app.services.restock import reconcile_all
from tests.conftest import TestingSessionLocal
from tests.fixtures.picnic.fake_client import FakePicnicClient
from tests.test_assistant_picnic_tools import NEW_LOGIN, Clock

DECIDED = datetime(2026, 12, 21, 12, 0)
BUSY = "Gerade wird der Korb gefüllt – gleich noch einmal."
INTERRUPTED = "Unterbrochen — schau in den Korb"
CRASHED = "Unerwarteter Fehler; Einzelheiten stehen im Protokoll des Add-ons."
NO_ANSWER = "Picnic hat nicht geantwortet."


class Shop(FakePicnicClient):
    """The fake client with prices, writing down every request. An error in `fails` is
    raised instead of adding; one in `loses` after it: only the answer is lost."""

    def __init__(self) -> None:
        super().__init__()
        self.deliveries_summary = []
        self.calls: list[str] = []
        self.prices: dict[str, int] = {}
        self.fails: dict[str, BaseException] = {}
        self.loses: dict[str, BaseException] = {}
        self.unreadable: BaseException | None = None

    async def get_cart(self):
        self.calls.append("cart")
        if self.unreadable is not None:
            raise self.unreadable
        return {"items": [
            {"id": picnic_id, "name": picnic_id, "quantity": count, "price": self.prices.get(picnic_id, 100)}
            for picnic_id, count in self.cart_items.items()
        ]}

    async def add_product(self, picnic_id, count=1):
        self.calls.append(f"add {picnic_id}")
        if picnic_id in self.fails:
            raise self.fails[picnic_id]
        await super().add_product(picnic_id, count)
        if picnic_id in self.loses:
            raise self.loses[picnic_id]


@pytest.fixture
def shop() -> Shop:
    return Shop()


@pytest.fixture
def clock(monkeypatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(picnic_reads, "_clock", clock)
    return clock


@pytest.fixture(autouse=True)
def lock(monkeypatch) -> asyncio.Lock:
    """restock_lock, fresh: one that somebody has waited for belongs to its event loop."""
    lock = asyncio.Lock()
    monkeypatch.setattr(restock, "restock_lock", lock)
    monkeypatch.setattr(picnic_reads, "restock_lock", lock)
    return lock


@pytest.fixture
def locked() -> list[bool]:
    """Whether restock_lock was taken, for each sleep of the pacer."""
    return []


@pytest.fixture
def pacer(clock, lock, locked) -> PicnicPacer:
    async def sleep(seconds: float) -> None:
        locked.append(lock.locked())
        await clock.sleep(seconds)

    return PicnicPacer(clock=clock, sleep=sleep)


@pytest.fixture
def picnic(shop, clock, pacer) -> AssistantPicnic:
    return AssistantPicnic(shop, pacer=pacer, clock=clock)


@pytest_asyncio.fixture(autouse=True)
async def nothing_runs_on():
    yield
    await stop_fills()
    claim_cart("fill").release()                # nobody has kept the cart


async def _card(*lines: tuple, status: str = "running", result: dict | None = None,
                thread_id: int = 1) -> int:
    """A cart card of (picnic_id, count[, in_cart_before]); its number."""
    async with TestingSessionLocal() as db:
        if await db.get(AssistantThread, thread_id) is None:
            db.add(AssistantThread(id=thread_id, title="Einkauf"))
            await db.flush()
            db.add(AssistantTurn(id=thread_id, thread_id=thread_id, question="?", status="done"))
            await db.flush()
        p = AssistantProposal(
            thread_id=thread_id, turn_id=thread_id, tool_use_id="toolu_01", kind="cart", status=status,
            payload={"title": "Bestellung", "rejected": [], "total_cents": 0, "lines": [
                {"picnic_id": picnic_id, "name": picnic_id, "unit_quantity": None, "count": count,
                 "price_cents": 100, "available": True, "reason": "leer",
                 "in_cart_before": before[0] if before else 0}
                for picnic_id, count, *before in lines
            ]},
            result=result, decided_at=None if status == "pending" else DECIDED,
            expires_at=DECIDED + timedelta(days=3650),
        )
        db.add(p)
        await db.commit()
        return p.id


async def _stored(proposal_id: int = 1) -> AssistantProposal:
    async with TestingSessionLocal() as db:
        return await db.get(AssistantProposal, proposal_id)


async def _fill(picnic: AssistantPicnic, *lines: tuple) -> AssistantProposal:
    """The card of these lines after its job."""
    proposal_id = await _card(*lines)
    await fill_cart(proposal_id, session_factory=TestingSessionLocal, picnic=picnic)
    return await _stored(proposal_id)


def _lines(p: AssistantProposal) -> dict[str, tuple[bool, str]]:
    assert all(set(line) == {"key", "ok", "message"} for line in p.result["lines"])
    return {line["key"]: (line["ok"], line["message"]) for line in p.result["lines"]}


async def _until(condition) -> None:
    async with asyncio.timeout(2):
        while not condition():
            await asyncio.sleep(0.005)


# ── Line by line ─────────────────────────────────────────────────────


async def test_fill_adds_each_line_with_the_shared_pause(picnic, shop, clock):
    p = await _fill(picnic, ("s1", 2), ("s2", 1))

    assert shop.added_products == [("s1", 2), ("s2", 1)]
    assert shop.calls == ["cart", "add s1", "add s2", "cart"]
    assert clock.sleeps == [GAP_S] * 3
    assert p.status == "done"
    assert p.result == {
        "lines": [{"key": "s1", "ok": True, "message": "2 dazugelegt"},
                  {"key": "s2", "ok": True, "message": "1 dazugelegt"}],
        "summary": "2 von 2 im Warenkorb · Korb jetzt 3,00 €",
    }


async def test_fill_adds_only_what_is_missing_since_the_proposal(picnic, shop):
    shop.cart_items = {"s1": 2, "s2": 1}
    p = await _fill(picnic, ("s1", 2, 1), ("s2", 1, 0))

    assert shop.added_products == [("s1", 1)]
    assert _lines(p) == {"s1": (True, "1 dazugelegt"), "s2": (True, "schon im Korb")}
    assert p.status == "done"


async def test_fill_without_known_cart_adds_the_count(picnic, shop):
    shop.cart_items = {"s1": 1}
    await _fill(picnic, ("s1", 2, None))
    assert shop.added_products == [("s1", 2)]


async def test_what_somebody_took_out_since_the_proposal_is_not_put_back(picnic, shop):
    shop.cart_items = {"s1": 1}                 # three at the proposal
    p = await _fill(picnic, ("s1", 2, 3), ("s2", 1, 4))
    assert shop.added_products == [("s1", 2), ("s2", 1)]
    assert p.status == "done"


async def test_a_rejected_line_is_named_and_the_rest_continues(picnic, shop):
    shop.fails = {"s2": PicnicAPIError("X", "Nicht lieferbar")}
    p = await _fill(picnic, ("s1", 1), ("s2", 1), ("s3", 1))

    assert shop.added_products == [("s1", 1), ("s3", 1)]
    assert p.status == "partial"
    assert _lines(p)["s2"] == (False, "Picnic hat abgelehnt: Nicht lieferbar")
    assert p.result["summary"] == "2 von 3 im Warenkorb · Korb jetzt 2,00 €"
    assert shop.calls.count("cart") == 2        # a refusal is no reason to look again
    assert resting_for() == 0


@pytest.mark.parametrize("status", [403, 429])
async def test_a_block_stops_and_rests(picnic, shop, status):
    shop.fails = {"s2": PicnicAPIError(f"HTTP_{status}", "Forbidden", status_code=status)}
    p = await _fill(picnic, ("s1", 1), ("s2", 1), ("s3", 1))

    assert shop.calls == ["cart", "add s1", "add s2"]
    assert (p.status, _lines(p)["s3"]) == ("partial", (False, "nicht mehr versucht"))
    assert p.result["summary"] == "1 von 3 im Warenkorb. Picnic hat abgelehnt: Forbidden"
    assert resting_for() > 0


async def test_an_unexpected_error_stops_and_marks_the_rest_untried(picnic, shop):
    shop.raise_on_add = {"s2": "boom"}
    p = await _fill(picnic, ("s1", 1), ("s2", 1), ("s3", 1))

    assert shop.added_products == [("s1", 1)]
    assert p.status == "partial"
    assert _lines(p) == {
        "s1": (True, "1 dazugelegt"),
        "s2": (False, "keine Antwort von Picnic, jetzt 0 im Korb"),
        "s3": (False, "nicht mehr versucht"),
    }
    assert p.result["summary"] == f"1 von 3 im Warenkorb. {CRASHED}"


async def test_fill_stops_when_picnic_wants_a_new_login(picnic, shop):
    shop.fails = {"s2": PicnicReauthRequired("2FA")}
    p = await _fill(picnic, ("s1", 1), ("s2", 1), ("s3", 1))

    assert shop.cart_items == {"s1": 1}
    assert p.status == "partial"
    assert _lines(p) == {
        "s1": (True, "1 dazugelegt"), "s2": (False, NEW_LOGIN), "s3": (False, "nicht mehr versucht"),
    }
    assert p.result["summary"] == f"1 von 3 im Warenkorb. {NEW_LOGIN}"
    assert shop.calls == ["cart", "add s1", "add s2"]
    assert resting_for() > 0


async def test_fill_does_not_start_while_picnic_rests(picnic, shop):
    rest()
    p = await _fill(picnic, ("s1", 1), ("s2", 1))

    assert shop.calls == []
    assert p.status == "failed"
    assert "Pause" in p.result["summary"]
    assert set(_lines(p).values()) == {(False, "nicht mehr versucht")}


async def test_fill_does_not_start_without_an_account(shop):
    p = await _fill(None, ("s1", 1))
    assert (p.status, p.result["summary"]) == ("failed", "Picnic ist im Add-on nicht eingerichtet.")


async def test_fill_names_lines_picnic_cannot_deliver(picnic, shop):
    shop.prices = {"s1": 1234, "s2": 99999}
    p = await _fill(picnic, ("s1", 2), ("s2", 1))

    assert _lines(p) == {"s1": (True, "2 dazugelegt"), "s2": (False, "nicht lieferbar")}
    assert p.status == "partial"
    assert p.result["summary"] == "1 von 2 im Warenkorb · Korb jetzt 24,68 €"


async def test_what_somebody_takes_out_during_the_job_is_only_reported(picnic, shop):
    add = shop.add_product

    async def meanwhile(picnic_id, count=1):
        await add(picnic_id, count)
        if picnic_id == "s3":                   # in the Picnic app; the add-on does not hear of it
            del shop.cart_items["s1"]
            shop.cart_items["s2"] = 1

    shop.add_product = meanwhile
    p = await _fill(picnic, ("s1", 1), ("s2", 3), ("s3", 1))

    assert shop.added_products == [("s1", 1), ("s2", 3), ("s3", 1)]
    assert _lines(p) == {
        "s1": (False, "nicht im Korb"), "s2": (True, "jetzt 1 im Korb"), "s3": (True, "1 dazugelegt"),
    }
    assert p.status == "partial"


async def test_an_unreadable_cart_in_the_end_costs_only_the_total(picnic, shop):
    add = shop.add_product

    async def last(picnic_id, count=1):
        await add(picnic_id, count)
        shop.unreadable = requests.ReadTimeout("Read timed out.")

    shop.add_product = last
    p = await _fill(picnic, ("s1", 1))
    assert (p.status, _lines(p)) == ("done", {"s1": (True, "1 dazugelegt")})
    assert p.result["summary"] == "1 von 1 im Warenkorb. Am Ende ließ sich der Korb nicht mehr lesen."


async def test_restock_lock_is_free_during_pauses(picnic, locked):
    await _fill(picnic, ("s1", 1), ("s2", 1), ("s3", 1))
    assert locked == [False] * 4


async def test_fill_never_touches_slot_checkout_or_payment(picnic, shop):
    await _fill(picnic, ("s1", 1), ("s2", 1))
    assert shop.set_slot_calls == shop.checkout_start_calls == shop.initiate_payment_calls == []
    assert shop.removed_products == []


async def test_progress_is_written_after_each_line(picnic, shop):
    seen, add = [], shop.add_product

    async def look_first(picnic_id, count=1):
        seen.append((await _stored()).result)
        await add(picnic_id, count)

    shop.add_product = look_first
    await _fill(picnic, ("s1", 1), ("s2", 1), ("s3", 1))

    assert [result["progress"] for result in seen] == [{"done": n, "total": 3} for n in range(3)]
    assert [[line["key"] for line in result["lines"]] for result in seen] == [[], ["s1"], ["s1", "s2"]]


async def test_result_waits_to_be_reported_in_the_next_question(picnic):
    p = await _fill(picnic, ("s1", 1))
    assert p.reported_at is None
    assert p.decided_at == DECIDED
    assert card(p)["result"]["summary"].startswith("1 von 1 im Warenkorb")


# ── An answer that got lost ──────────────────────────────────────────

lost = pytest.mark.parametrize("error", [
    requests.ReadTimeout("Read timed out."),
    requests.ConnectionError("Connection aborted."),
    TimeoutError(),
    PicnicAPIError("HTTP_502", "Bad Gateway", status_code=502),
], ids=["read timeout", "connection", "timeout", "502"])


@lost
async def test_a_lost_answer_is_settled_by_a_look_into_the_cart(picnic, shop, error):
    shop.loses = {"s1": error}                  # it arrived
    shop.fails = {"s3": error}                  # it did not
    p = await _fill(picnic, ("s1", 2), ("s2", 1), ("s3", 2), ("s4", 1))

    assert shop.calls == ["cart", "add s1", "cart", "add s2", "add s3", "cart", "add s4", "cart"]
    assert shop.cart_items == {"s1": 2, "s2": 1, "s4": 1}
    assert _lines(p) == {
        "s1": (True, "2 dazugelegt"),
        "s2": (True, "1 dazugelegt"),
        "s3": (False, "keine Antwort von Picnic, jetzt 0 im Korb"),
        "s4": (True, "1 dazugelegt"),
    }
    assert p.status == "partial"
    assert resting_for() == 0                   # Picnic has answered since


@lost
async def test_a_lost_answer_without_a_look_ends_the_job(picnic, shop, error):
    shop.loses = {"s2": error}
    add = shop.add_product

    async def then_down(picnic_id, count=1):
        if picnic_id == "s2":
            shop.unreadable = requests.ConnectTimeout("Connection timed out.")
        await add(picnic_id, count)

    shop.add_product = then_down
    p = await _fill(picnic, ("s1", 1), ("s2", 1), ("s3", 1))

    assert shop.calls == ["cart", "add s1", "add s2", "cart"]
    assert _lines(p) == {
        "s1": (True, "1 dazugelegt"),
        "s2": (False, "unklar, ob es im Korb ist"),
        "s3": (False, "nicht mehr versucht"),
    }
    assert p.status == "partial"
    assert p.result["summary"].startswith("1 von 3 im Warenkorb. Picnic hat ")
    assert p.result["summary"].endswith(" Schau in den Korb.")
    assert resting_for() == PICNIC_REST_S


@lost
async def test_two_lost_answers_in_a_row_end_the_job(picnic, shop, error):
    """Picnic is in trouble: thirty lines would make sixty requests."""
    shop.loses = {"s2": error}                  # what came of them does not matter
    shop.fails = {f"s{n}": error for n in range(3, 31)}
    p = await _fill(picnic, *((f"s{n}", 1) for n in range(1, 31)))

    assert shop.calls == ["cart", "add s1", "add s2", "cart", "add s3", "cart"]
    lines = _lines(p)
    assert [lines[f"s{n}"] for n in range(1, 5)] == [
        (True, "1 dazugelegt"), (True, "1 dazugelegt"),
        (False, "keine Antwort von Picnic, jetzt 0 im Korb"), (False, "nicht mehr versucht"),
    ]
    assert p.status == "partial"
    assert p.result["summary"].startswith("2 von 30 im Warenkorb. Picnic hat ")


async def test_a_refusal_is_an_answer(picnic, shop):
    """Of two lost ones with it in between, neither is the second in a row."""
    lost_answer = requests.ReadTimeout("Read timed out.")
    shop.fails = {"s1": lost_answer, "s2": PicnicAPIError("X", "Nicht lieferbar"), "s3": lost_answer}
    await _fill(picnic, *((f"s{n}", 1) for n in range(1, 5)))
    assert shop.cart_items == {"s4": 1}


async def test_a_lost_answer_after_which_somebody_took_one_out(picnic, shop):
    """Three were there and two arrived, then one went: that is no loss of ours, and no 'four of five'."""
    shop.cart_items = {"s1": 3}
    shop.loses = {"s1": requests.ReadTimeout("Read timed out.")}
    add = shop.add_product

    async def then_one_goes(picnic_id, count=1):
        try:
            await add(picnic_id, count)
        finally:
            shop.cart_items["s1"] = 4

    shop.add_product = then_one_goes
    p = await _fill(picnic, ("s1", 2, 3))
    assert _lines(p) == {"s1": (True, "jetzt 4 im Korb")}
    assert shop.calls == ["cart", "add s1", "cart", "cart"]


async def test_a_request_that_never_went_out_is_not_unclear(picnic, shop):
    shop.fails = {"s1": requests.ConnectTimeout("Connection timed out.")}
    p = await _fill(picnic, ("s1", 1), ("s2", 1))
    assert shop.calls == ["cart", "add s1"]
    assert (p.status, _lines(p)) == ("failed", {
        "s1": (False, NO_ANSWER), "s2": (False, "nicht mehr versucht"),
    })


async def test_an_addition_that_arrives_late_counts_in_the_end(picnic, shop):
    shop.fails = {"s1": requests.ReadTimeout("Read timed out.")}
    add = shop.add_product

    async def late(picnic_id, count=1):
        await add(picnic_id, count)
        shop.cart_items["s1"] = 1               # after the look that followed s1

    shop.add_product = late
    p = await _fill(picnic, ("s1", 1), ("s2", 1))
    assert _lines(p) == {"s1": (True, "dazugelegt"), "s2": (True, "1 dazugelegt")}
    assert shop.calls.count("add s1") == 1
    assert p.status == "done"


# ── Others at the same cart ──────────────────────────────────────────


async def test_the_job_has_the_cart_to_itself_until_its_end(picnic, shop):
    taken, add = [], shop.add_product

    async def ask(picnic_id, count=1):
        try:
            claim_cart("checkout").release()
        except CartBusy as busy:
            taken.append(str(busy))
        await add(picnic_id, count)

    shop.add_product = ask
    await _fill(picnic, ("s1", 1), ("s2", 1))
    assert taken == [BUSY, BUSY]
    claim_cart("checkout").release()


@pytest.mark.parametrize("use, says", [
    ("fill", BUSY), ("checkout", "Gerade wird bestellt – gleich noch einmal."),
])
async def test_a_taken_cart_leaves_the_card_waiting(picnic, shop, use, says):
    with claim_cart(use):
        p = await _fill(picnic, ("s1", 1))
    assert shop.calls == []
    assert (p.status, p.decided_at) == ("pending", None)
    assert p.result == {"lines": [], "summary": says}

    # Tapped again, it is as new.
    started = []
    async with TestingSessionLocal() as db:
        p = await apply_proposal(db, 1, start_cart_fill=started.append)
    assert (started, p.status, p.result) == ([1], "running", None)
    await fill_cart(1, session_factory=TestingSessionLocal, picnic=picnic)
    assert (await _stored()).status == "done"
    assert shop.added_products == [("s1", 1)]


@pytest.mark.parametrize("newer, thread_id, status", [
    ("pending", 1, "superseded"), ("done", 1, "pending"), ("pending", 2, "pending"),
])
async def test_a_card_that_comes_back_makes_way_for_a_newer_one(picnic, newer, thread_id, status):
    await _card(("s0", 1), status="pending")
    card_id = await _card(("s1", 1))
    newer_id = await _card(("s2", 1), status=newer, thread_id=thread_id)
    with claim_cart("fill"):
        await fill_cart(card_id, session_factory=TestingSessionLocal, picnic=picnic)
    p = await _stored(card_id)
    assert (p.status, p.decided_at) == (status, None)
    assert (await _stored(newer_id)).status == newer


async def test_a_card_put_aside_after_that_has_no_result(picnic):
    with claim_cart("fill"):
        await _fill(picnic, ("s1", 1))
    async with TestingSessionLocal() as db:
        p = await dismiss_proposal(db, 1)
    assert (p.status, p.result) == ("dismissed", None)


async def test_a_reconcile_that_does_not_end_leaves_the_card_waiting(picnic, shop, lock, monkeypatch):
    monkeypatch.setattr(picnic_reads, "CART_LOCK_WAIT_S", 0.05)
    async with lock:
        p = await _fill(picnic, ("s1", 1))
    assert (p.status, p.result["summary"]) == ("pending", BUSY)
    assert shop.added_products == []


@pytest.mark.parametrize("before", [0, None])
async def test_what_a_reconcile_adds_meanwhile_is_not_added_again(picnic, shop, lock, before):
    """It takes no claim; the job's next addition waits for its lock."""
    async with TestingSessionLocal() as db:
        db.add(TrackedProduct(barcode="401", picnic_id="s2", name="Milch", min_quantity=1, target_quantity=3))
        await db.commit()
    add, reconciles = shop.add_product, []

    async def reconcile() -> None:
        async with TestingSessionLocal() as db:
            await reconcile_all(db, shop, lookup_delay_s=0)
            await db.commit()

    async def meanwhile(picnic_id, count=1):
        if picnic_id == "s1":
            assert lock.locked()
            reconciles.append(asyncio.create_task(reconcile()))
            await asyncio.sleep(0.05)           # it is waiting for the lock now
        await add(picnic_id, count)

    shop.add_product = meanwhile
    p = await _fill(picnic, ("s1", 1, before), ("s2", 2, before))
    await asyncio.gather(*reconciles)

    assert shop.added_products == [("s1", 1), ("s2", 3)]        # three by the reconcile, none by the job
    assert _lines(p)["s2"] == (True, "schon im Korb")


async def test_with_an_unknown_cart_the_first_look_is_the_base_until_the_end(picnic, shop):
    """Somebody taps „+“ on the page during the job: that is the card's pack, not one more."""
    shop.cart_items = {"s2": 1}
    add = shop.add_product

    async def meanwhile(picnic_id, count=1):
        await add(picnic_id, count)
        if picnic_id == "s1":
            shop.cart_items["s2"] += 1
            plan_ops.forget_live_cart()

    shop.add_product = meanwhile
    p = await _fill(picnic, ("s1", 1, None), ("s2", 2, None))
    assert shop.added_products == [("s1", 1), ("s2", 1)]
    assert shop.cart_items["s2"] == 3
    assert p.status == "done"


async def test_more_than_the_card_wants_is_nothing_to_miss(picnic, shop):
    """Five are there, the card wants two. When one goes, that is no shortage."""
    shop.cart_items = {"s1": 5}
    add = shop.add_product

    async def meanwhile(picnic_id, count=1):
        await add(picnic_id, count)
        shop.cart_items["s1"] = 4

    shop.add_product = meanwhile
    p = await _fill(picnic, ("s1", 2, 0), ("s2", 1))
    assert _lines(p)["s1"] == (True, "schon im Korb")


async def test_every_change_makes_the_planner_and_the_assistant_look_again(picnic, shop, monkeypatch):
    async def planners_view() -> None:
        async with TestingSessionLocal() as db:
            await plan_ops.cart_and_orders(db, shop, enabled=True)

    monkeypatch.setattr(plan_ops, "_live", None)
    await planners_view()
    assert plan_ops.live_cart_fresh()
    await _fill(picnic, ("s1", 1))
    assert not plan_ops.live_cart_fresh()

    asked = shop.calls.count("cart")
    await picnic.cart(None)
    await picnic.cart(None)
    assert shop.calls.count("cart") == asked + 1


# ── Every other writer of the cart ───────────────────────────────────


async def _link_job(shop) -> None:
    job = ass3_essen.CartJob(id="1", total=1, started_at=DECIDED)
    await ass3_essen.run_cart_job(job, [("s9", 1, "x")], picnic_factory=lambda: shop, pause_s=0)


async def _restock_queue(shop) -> None:
    async with TestingSessionLocal() as db:
        db.add(TrackedProduct(barcode="401", picnic_id="s9", name="Milch", min_quantity=1, target_quantity=1))
        await db.commit()
    queue = restock_queue.RestockQueue(session_factory=TestingSessionLocal, picnic_factory=lambda: shop)
    queue.note("401")
    await queue.idle()


@pytest.mark.parametrize("change", [_link_job, _restock_queue])
async def test_the_assistant_forgets_its_cart_whoever_changes_it(picnic, shop, monkeypatch, change):
    monkeypatch.setattr(restock_queue, "RESTOCK_SETTLE_S", 0)
    assert (await picnic.cart(None))["items"] == []
    await change(shop)
    assert [item["id"] for item in (await picnic.cart(None))["items"]] == ["s9"]


# ── Cut off ──────────────────────────────────────────────────────────


async def test_a_job_of_the_background_is_known_while_it_runs(picnic, shop, lock):
    going, add = asyncio.Event(), shop.add_product

    async def slow(picnic_id, count=1):
        await going.wait()
        await add(picnic_id, count)

    shop.add_product = slow
    proposal_id = await _card(("s1", 1))
    task = start_fill(proposal_id, session_factory=TestingSessionLocal, picnic=picnic)
    assert running_fills == {proposal_id: task}
    assert is_filling(1) and is_filling(2)      # whose it is, it does not know yet
    await _until(lambda: shop.calls == ["cart"] and lock.locked())
    assert is_filling(1) and not is_filling(2)

    going.set()
    await task
    await asyncio.sleep(0)
    assert running_fills == cart_fill._threads == {}
    assert not is_filling(1)
    assert (await _stored(proposal_id)).status == "done"


async def test_a_shutdown_ends_the_card_and_frees_the_cart(picnic, shop):
    add = shop.add_product

    async def hang(picnic_id, count=1):
        await add(picnic_id, count)
        if picnic_id == "s2":
            await asyncio.Event().wait()

    shop.add_product = hang
    task = start_fill(await _card(("s1", 1), ("s2", 1), ("s3", 1)),
                      session_factory=TestingSessionLocal, picnic=picnic)
    await _until(lambda: "add s2" in shop.calls)
    await stop_fills()

    assert task.cancelled()
    claim_cart("checkout").release()
    p = await _stored()
    assert (p.status, p.result["summary"]) == ("partial", INTERRUPTED)
    assert _lines(p) == {
        "s1": (True, "1 dazugelegt"),
        "s2": (False, "unklar, ob es im Korb ist"),
        "s3": (False, "nicht mehr versucht"),
    }
    for sent in picnic._tasks:                  # the request nobody waits for any more
        sent.cancel()


async def test_every_line_changes_the_cart_for_everybody(picnic, shop):
    """As those of the page and the apps do (tests/test_cart_fill.py): a top-up that has
    read the cart between two lines reads it again. A lost answer counts as well."""
    generations, add = [], shop.add_product

    async def add_product(picnic_id, count=1):
        generations.append(plan_ops.cart_generation())
        await add(picnic_id, count)

    shop.add_product, shop.loses = add_product, {"s2": requests.ReadTimeout()}
    before = plan_ops.cart_generation()
    await _fill(picnic, ("s1", 1), ("s2", 1), ("s3", 1))
    assert generations == [before, before + 1, before + 2]
    assert plan_ops.cart_generation() > before + 2


async def test_a_job_cancelled_before_its_first_step_leaves_the_cart_free(picnic, shop):
    start_fill(await _card(("s1", 1)), session_factory=TestingSessionLocal, picnic=picnic)
    await stop_fills()
    claim_cart("checkout").release()
    assert (await _stored()).status == "running"        # for the next start

    await end_interrupted_fills(TestingSessionLocal)
    p = await _stored()
    assert (p.status, p.result["summary"]) == ("failed", INTERRUPTED)
    assert shop.calls == []


class Flaky:
    """A session factory whose database is away for the next `down` sessions."""

    def __init__(self) -> None:
        self.down = 0

    def __call__(self):
        if self.down > 0:
            self.down -= 1
            raise OperationalError("SELECT 1", {}, Exception("the database is away"))
        return TestingSessionLocal()


@pytest.fixture
def pauses(monkeypatch) -> list[float]:
    """The pauses between two tries to write, slept in no time."""
    slept = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        await asyncio.sleep(0)

    monkeypatch.setattr(cart_fill, "_sleep", sleep)
    return slept


def test_a_write_is_tried_for_about_two_minutes():
    assert 110 <= sum(cart_fill.WRITE_PAUSES_S) <= 130
    assert list(cart_fill.WRITE_PAUSES_S) == sorted(cart_fill.WRITE_PAUSES_S)


async def _fill_and_lose_the_database(picnic, shop, down: int) -> AssistantProposal:
    database, add = Flaky(), shop.add_product

    async def then_away(picnic_id, count=1):
        await add(picnic_id, count)
        if picnic_id == "s2":
            database.down = down

    shop.add_product = then_away
    await fill_cart(await _card(("s1", 1), ("s2", 1), ("s3", 1)), session_factory=database, picnic=picnic)
    return await _stored()


async def test_the_final_write_is_tried_until_the_database_is_back(picnic, shop, pauses):
    p = await _fill_and_lose_the_database(picnic, shop, down=5)
    assert p.status == "failed"
    assert p.result["summary"] == CRASHED
    assert [ok for ok, _ in _lines(p).values()] == [True, True, False]      # what is in the cart is told
    assert shop.added_products == [("s1", 1), ("s2", 1)]
    assert pauses == list(cart_fill.WRITE_PAUSES_S[:4])


async def test_nobody_waits_for_the_cart_meanwhile(picnic, shop, monkeypatch):
    free = []

    async def sleep(seconds: float) -> None:
        with claim_cart("checkout"):
            free.append(seconds)

    monkeypatch.setattr(cart_fill, "_sleep", sleep)
    await _fill_and_lose_the_database(picnic, shop, down=3)
    assert len(free) == 2


async def test_the_way_back_to_pending_is_tried_again_too(picnic, pauses):
    database = Flaky()
    card_id = await _card(("s1", 1))
    claim = claim_cart("fill")
    with _taken_and_away(database, claim):
        await fill_cart(card_id, session_factory=database, picnic=picnic)
    assert (await _stored(card_id)).status == "pending"
    assert len(pauses) == 2


@contextmanager
def _taken_and_away(database: Flaky, claim):
    """The cart is taken, and once the job finds out the database is away, too."""
    ask = cart_fill.claim_cart

    def refused(use):
        database.down = 2
        return ask(use)

    cart_fill.claim_cart = refused
    try:
        yield
    finally:
        cart_fill.claim_cart = ask
        claim.release()


async def test_the_start_of_the_addon_waits_for_the_database(pauses):
    database = Flaky()
    database.down = 3
    await _card(("s1", 1))
    await end_interrupted_fills(database)
    assert (await _stored()).status == "failed"
    assert pauses == list(cart_fill.WRITE_PAUSES_S[:3])


async def _tap(db, proposal_id):
    return await apply_proposal(db, proposal_id, start_cart_fill=lambda _: None)


async def _read_the_conversation(db, proposal_id):
    await end_orphaned_fills(db)


@pytest.mark.parametrize("does", [_tap, dismiss_proposal, _read_the_conversation])
@pytest.mark.parametrize("which", ["the card itself", "another one"])
async def test_a_card_without_its_job_does_not_stay(picnic, shop, pauses, does, which):
    """Every write of its job has failed, and nobody restarts the add-on."""
    p = await _fill_and_lose_the_database(picnic, shop, down=1000)
    assert p.status == "running"
    assert running_fills == {}
    other = await _card(("s9", 1), status="pending", thread_id=2)

    async with TestingSessionLocal() as db:
        with suppress(ProposalConflict):        # „Schon erledigt.“
            await does(db, p.id if which == "the card itself" else other)

    p = await _stored(p.id)
    assert (p.status, p.result["summary"]) == ("partial", INTERRUPTED)
    assert _lines(p) == {
        "s1": (True, "1 dazugelegt"),
        "s2": (False, "unklar, ob es im Korb ist"),
        "s3": (False, "nicht mehr versucht"),
    }


async def test_a_card_with_its_job_stays(picnic, shop):
    going, add = asyncio.Event(), shop.add_product

    async def slow(picnic_id, count=1):
        await going.wait()
        await add(picnic_id, count)

    shop.add_product = slow
    task = start_fill(await _card(("s1", 1)), session_factory=TestingSessionLocal, picnic=picnic)
    await _until(lambda: shop.calls == ["cart"])
    async with TestingSessionLocal() as db:
        await end_orphaned_fills(db)
    assert (await _stored()).status == "running"
    going.set()
    await task
    assert (await _stored()).status == "done"


async def test_a_card_whose_job_is_just_being_started_stays(picnic, monkeypatch):
    """The page reads the conversation every two seconds, also between the commit of the
    tap and the start of its job."""
    await _card(("s1", 1), status="pending")
    seen = []

    async with TestingSessionLocal() as db:
        commit = db.commit

        async def commit_and_be_read() -> None:
            await commit()
            async with TestingSessionLocal() as reader:
                await end_orphaned_fills(reader)
            seen.append((await _stored()).status)

        monkeypatch.setattr(db, "commit", commit_and_be_read)
        await apply_proposal(db, 1, start_cart_fill=lambda n: start_fill(
            n, session_factory=TestingSessionLocal, picnic=picnic))
    assert seen == ["running"]
    await running_fills[1]
    assert (await _stored()).status == "done"


ADDED = {"key": "s1", "ok": True, "message": "1 dazugelegt"}
REFUSED = {"key": "s1", "ok": False, "message": "Picnic hat abgelehnt: X"}


@pytest.mark.parametrize("known, status, s1, s2", [
    (None, "failed", (False, "nicht mehr versucht"), (False, "nicht mehr versucht")),
    ([], "failed", (False, "unklar, ob es im Korb ist"), (False, "nicht mehr versucht")),
    ([REFUSED], "failed", (False, "Picnic hat abgelehnt: X"), (False, "unklar, ob es im Korb ist")),
    ([ADDED], "partial", (True, "1 dazugelegt"), (False, "unklar, ob es im Korb ist")),
])
async def test_a_restart_ends_the_card_by_what_it_says(shop, known, status, s1, s2):
    result = known if known is None else {"progress": {"done": len(known), "total": 2}, "lines": known}
    await _card(("s1", 1), ("s2", 1), result=result)
    await _card(("s1", 1), status="pending")

    await end_interrupted_fills(TestingSessionLocal)

    p = await _stored()
    assert (p.status, p.decided_at, p.reported_at) == (status, DECIDED, None)
    assert p.result["summary"] == INTERRUPTED
    assert _lines(p) == {"s1": s1, "s2": s2}
    assert (await _stored(2)).status == "pending"
    assert shop.calls == []


async def test_the_addon_ends_cart_cards_at_its_start_and_at_its_shutdown(picnic, shop, monkeypatch):
    settings = Settings(database_url="postgresql+asyncpg://unused/unused", groomer_enabled=False)
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    add = shop.add_product

    async def hang(picnic_id, count=1):
        await add(picnic_id, count)
        await asyncio.Event().wait()

    shop.add_product = hang
    left_over = await _card(("s1", 1))
    async with main.lifespan(main.app):         # which does not wait for the database
        async with asyncio.timeout(2):
            while (await _stored(left_over)).status == "running":
                await asyncio.sleep(0.005)
        assert (await _stored(left_over)).status == "failed"
        cut_off = await _card(("s2", 1))
        task = start_fill(cut_off, session_factory=TestingSessionLocal, picnic=picnic)
        await _until(lambda: "add s2" in shop.calls)
    assert task.cancelled()
    assert (await _stored(cut_off)).result["summary"] == INTERRUPTED
    for sent in picnic._tasks:
        sent.cancel()


async def test_the_start_of_the_addon_survives_a_broken_database(pauses, caplog):
    def broken():
        raise RuntimeError("no database")

    await end_interrupted_fills(broken)
    assert "could not be ended" in caplog.text
    assert pauses == list(cart_fill.WRITE_PAUSES_S)


async def test_a_crash_of_the_job_ends_the_card(picnic, shop, monkeypatch, caplog):
    def crash(self, raw):
        raise KeyError("boom")

    monkeypatch.setattr(cart_fill._Fill, "_compare", crash)
    p = await _fill(picnic, ("s1", 1))
    assert (p.status, p.result["summary"]) == ("failed", CRASHED)
    assert "crashed" in caplog.text
    claim_cart("checkout").release()
