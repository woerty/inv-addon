"""The Picnic pacer: the gap between paced Picnic requests, and the one log of searches.

Each test has its own pacer on a clock moved by hand; its sleep only notes how
long it was asked to sleep and moves that clock. Nothing waits for real.
"""

import asyncio

import pytest

from app.services.picnic.pacing import GAP_S, SEARCH_WINDOW_S, PicnicPacer, SearchNote


class Paced:
    """A PicnicPacer on a hand-moved clock, with the sleeps it asked for."""

    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []
        self.pacer = PicnicPacer(clock=lambda: self.now, sleep=self._sleep)

    async def _sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)  # let others run meanwhile, as a real sleep would

    async def request(self, caller: str, *, takes: float = 1.0, **slot) -> None:
        """One paced request by `caller` that takes `takes` seconds."""
        async with self.pacer.slot(caller, **slot):
            self.now += takes


@pytest.fixture
def paced() -> Paced:
    return Paced()


def test_the_gap_and_the_window():
    assert (GAP_S, SEARCH_WINDOW_S) == (2.5, 1800)


# --- The gap ---


async def test_slot_waits_out_the_gap_since_the_last_request(paced: Paced):
    await paced.request("assistant.search")
    await paced.request("assistant.search")

    assert paced.sleeps == [2.5]                # counted from the end of the first, not its start


async def test_slot_does_not_sleep_when_the_gap_has_passed(paced: Paced):
    await paced.request("assistant.search")
    paced.now += 3
    await paced.request("assistant.search")

    assert paced.sleeps == []


async def test_kinds_are_spaced_from_each_other(paced: Paced):
    await paced.request("groomer.search", self_paced=True)
    await paced.request("assistant.search")
    assert paced.sleeps == [2.5]

    paced.now += 10
    paced.sleeps.clear()
    await paced.request("assistant.search")
    await paced.request("groomer.search", self_paced=True)
    assert paced.sleeps == [2.5]


async def test_a_self_paced_kind_is_not_spaced_from_itself(paced: Paced):
    await paced.request("groomer.search", self_paced=True)
    await paced.request("groomer.search", self_paced=True)

    assert paced.sleeps == []


@pytest.mark.parametrize("before, then, pause, slept", [
    ("groomer.search", 0.0, 2.5, [2.5]),        # right after its own request: its pause, nothing more
    ("groomer.search", 0.0, 0, [0]),            # a pause of 0 is still slept, once
    ("assistant.search", 1.0, 2.5, [2.5]),      # 1.5 s left of the gap: the pause is longer
    ("assistant.search", 0.5, 1.0, [2.0]),      # 2.0 s left of the gap: longer than the pause
])
async def test_a_given_pause_is_slept_exactly_once(paced: Paced, before, then, pause, slept):
    await paced.request(before, self_paced=before.startswith("groomer"))
    paced.now += then

    await paced.request("groomer.search", self_paced=True, pause_s=pause)

    assert paced.sleeps == slept


def test_pause_without_self_paced_is_refused(paced: Paced):
    with pytest.raises(ValueError):
        paced.pacer.slot("assistant.search", pause_s=2.5)


async def test_the_end_is_noted_even_when_the_request_fails(paced: Paced):
    with pytest.raises(RuntimeError, match="Picnic said no"):
        async with paced.pacer.slot("assistant.search"):
            paced.now += 1
            raise RuntimeError("Picnic said no")

    await paced.request("assistant.search")

    assert paced.sleeps == [2.5]


async def test_concurrent_slots_never_overlap(paced: Paced):
    blocks: list[tuple[str, float, float]] = []

    async def request(caller: str) -> None:
        async with paced.pacer.slot(caller):
            start = paced.now
            await asyncio.sleep(0)              # the other one tries its slot meanwhile
            paced.now += 1
            blocks.append((caller, start, paced.now))

    await asyncio.gather(request("assistant.a"), request("assistant.b"))

    (_, _, first_end), (_, second_start, _) = blocks
    assert [caller for caller, _, _ in blocks] == ["assistant.a", "assistant.b"]
    assert second_start >= first_end + 2.5
    assert paced.sleeps == [2.5]


# --- Whose turn it is ---


async def _asked(paced: Paced, served: list[str], caller: str, **slot) -> asyncio.Task:
    """`caller` asks for a slot now; `served` gets its name when it has had it."""
    async def request() -> None:
        await paced.request(caller, **slot)
        served.append(caller)

    task = asyncio.create_task(request())
    await asyncio.sleep(0)
    return task


async def test_a_long_series_does_not_starve_the_others(paced: Paced):
    """A reconcile with its lookups. Whoever asks during one is next, and the
    series, which asks again after each, goes behind them."""
    served: list[str] = []

    async def series() -> None:
        for n in range(20):
            await paced.request("restock.get_article", self_paced=True)
            served.append("restock")
            if n == 0:
                waiters.append(await _asked(paced, served, "page.get_cart", self_paced=True))
                waiters.append(await _asked(paced, served, "assistant.cart"))

    waiters: list[asyncio.Task] = []
    started = paced.now
    await series()
    await asyncio.gather(*waiters)

    assert served == ["restock", "page.get_cart", "assistant.cart"] + ["restock"] * 19
    # Three gaps for the changes of kind, none within the series.
    assert paced.sleeps == [2.5] * 3
    assert paced.now - started == 22 + 3 * 2.5


async def test_waiters_are_served_in_the_order_they_asked(paced: Paced):
    served: list[str] = []
    async with paced.pacer.slot("groomer.search", self_paced=True):
        waiters = [await _asked(paced, served, caller, self_paced=caller != "assistant.cart")
                   for caller in ("assistant.cart", "groomer.search", "page.get_cart", "link.add_product")]
    await asyncio.gather(*waiters)

    assert served == ["assistant.cart", "groomer.search", "page.get_cart", "link.add_product"]


async def test_whoever_waits_out_the_gap_keeps_the_place(paced: Paced):
    """Also from the kind that had the last turn and would have no gap to wait for."""
    served: list[str] = []
    await paced.request("page.get_cart", self_paced=True)
    head = await _asked(paced, served, "assistant.cart")         # sleeping out the gap now
    late = await _asked(paced, served, "page.get_cart", self_paced=True)
    await asyncio.gather(head, late)
    assert served == ["assistant.cart", "page.get_cart"]


async def test_a_cancelled_head_makes_way(paced: Paced):
    served: list[str] = []
    asleep = asyncio.Event()
    sleep = paced._sleep

    async def forever(_seconds: float) -> None:
        asleep.set()
        await asyncio.Event().wait()

    await paced.request("page.get_cart", self_paced=True)
    paced.pacer._sleep = forever
    head = await _asked(paced, served, "assistant.cart")
    await asleep.wait()
    paced.pacer._sleep = sleep
    behind = await _asked(paced, served, "link.add_product", self_paced=True)
    head.cancel()
    async with asyncio.timeout(1):
        await behind

    assert head.cancelled()
    assert served == ["link.add_product"]
    assert paced.sleeps == [2.5]                # the gap to the page's request, kept all the same


# --- The searches ---


def test_search_notes_drop_after_the_window_and_count_by_prefix(paced: Paced):
    p = paced.pacer
    first = paced.now
    for caller in ("assistant.search", "groomer.search", "assistant.search", "groomer.search",
                   "assistant.search"):
        p.note_search(caller)                   # at the pacer's clock
        paced.now += 10

    assert p.search_count() == 5
    assert p.search_count(caller_prefix="assistant") == 3
    assert p.search_count(caller_prefix="groomer") == 2

    assert p.search_count(now=first + 1799) == 5
    assert p.search_count(now=first + 1800) == 4    # the first one has left
    assert p.search_count(caller_prefix="assistant", now=first + 1800) == 2
    assert p.search_count(now=first + 40 + 1800) == 0
    assert not p.searches                       # dropped, not kept for ever


def test_search_free_in_matches_the_groomer_rule(paced: Paced):
    p = paced.pacer
    start = paced.now
    for i in range(40):
        p.note_search("assistant.search", now=start + 10 * i)

    now = start + 390
    assert p.search_free_in(40, now=now) == 1410    # the first leaves at start + 1800
    assert p.search_free_in(41, now=now) == 0
    assert p.search_free_in(40, caller_prefix="groomer", now=now) == 0
    assert p.search_free_in(40, now=start + 1800) == 0


def test_a_note_says_when_and_who(paced: Paced):
    paced.pacer.note_search("assistant.search")

    assert list(paced.pacer.searches) == [SearchNote(at=100.0, caller="assistant.search")]


# --- Reset ---


async def test_reset_empties_the_same_log(paced: Paced):
    p = paced.pacer
    log = p.searches
    p.note_search("assistant.search")

    p.reset()

    assert log is p.searches
    assert not p.searches


async def test_reset_forgets_the_last_requests(paced: Paced):
    await paced.request("assistant.search")

    paced.pacer.reset()
    await paced.request("assistant.search")

    assert paced.sleeps == []
