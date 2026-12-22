import socket

import pytest
import requests
from python_picnic_api2.exceptions import PicnicAPIError as NoJson
from python_picnic_api2.session import PicnicAuthError
from urllib3.exceptions import MaxRetryError, NameResolutionError

from app.services.picnic.checkout import (
    PicnicCheckoutError,
    parse_delivery_slots,
    place_order,
)
from app.services.picnic.client import (
    PicnicAPIError,
    PicnicClient,
    PicnicNotConfigured,
    PicnicReauthRequired,
)
from tests.fixtures.picnic.fake_client import FakePicnicClient

SAMPLE_SLOTS = {
    "delivery_slots": [
        {
            "slot_id": "slot-b",
            "window_start": "2026-06-09T11:55:00.000+02:00",
            "window_end": "2026-06-09T13:45:00.000+02:00",
            "cut_off_time": "2026-06-08T13:00:00.000+02:00",
            "is_available": True,
            "selected": False,
            "reserved": False,
            "minimum_order_value": 4500,
        },
        {
            "slot_id": "slot-a",
            "window_start": "2026-06-08T15:45:00.000+02:00",
            "window_end": "2026-06-08T17:35:00.000+02:00",
            "cut_off_time": "2026-06-07T23:00:00.000+02:00",
            "is_available": True,
            "selected": True,
            "reserved": True,
            "minimum_order_value": 4500,
        },
    ]
}


async def _no_sleep(_seconds: float) -> None:
    return None


# ── parse_delivery_slots ──────────────────────────────────────────────


async def test_parse_delivery_slots_sorts_and_maps():
    client = FakePicnicClient()
    client.delivery_slots_raw = SAMPLE_SLOTS
    client.cart = {
        "items": [],
        "total_price": 1099,
        "selected_slot": {"slot_id": "slot-a", "state": "ACTIVE"},
    }
    result = await parse_delivery_slots(client)

    # Sorted by window_start ascending (raw order was b, a).
    assert [s.slot_id for s in result.slots] == ["slot-a", "slot-b"]
    first = result.slots[0]
    assert first.selected is True
    assert first.reserved is True
    assert first.minimum_order_value_cents == 4500
    assert result.selected_slot_id == "slot-a"
    assert result.cart_total_price_cents == 1099


async def test_parse_delivery_slots_empty():
    client = FakePicnicClient()
    client.delivery_slots_raw = {"delivery_slots": []}
    client.cart = {"items": [], "total_price": 0}
    result = await parse_delivery_slots(client)
    assert result.slots == []
    assert result.selected_slot_id is None
    assert result.cart_total_price_cents == 0


# ── place_order ───────────────────────────────────────────────────────


async def test_place_order_happy_path():
    client = FakePicnicClient()
    client.cart = {"items": [], "total_price": 5000, "mts": 777}
    client.checkout_start_results = [{"order_id": "ord-1", "total_price": 5000}]
    client.initiate_payment_result = {"transaction_id": "tx-1", "payment_id": "p1"}
    client.status_sequence = ["PENDING", "FINISHED"]

    result = await place_order(client, sleep=_no_sleep)

    assert result.order_id == "ord-1"
    assert result.status == "FINISHED"
    assert result.total_price_cents == 5000
    assert client.checkout_start_calls == [(777, None)]
    assert client.initiate_payment_calls == ["ord-1"]


async def test_place_order_retries_with_resolve_key():
    client = FakePicnicClient()
    client.cart = {"mts": 1}
    client.checkout_start_results = [
        {"error": {"code": "VERIFICATION_REQUIRED"}, "resolve_key": "age_verification"},
        {"order_id": "ord-2"},
    ]
    client.status_sequence = ["FINISHED"]

    result = await place_order(client, sleep=_no_sleep)

    assert result.order_id == "ord-2"
    # Second call carries the resolve key.
    assert client.checkout_start_calls == [(1, None), (1, "age_verified")]


async def test_place_order_checkout_error_raises():
    client = FakePicnicClient()
    client.cart = {"mts": 1}
    client.checkout_start_results = [
        {"error": {"code": "MIN_ORDER_VALUE", "message": "Mindestbestellwert nicht erreicht"}}
    ]

    with pytest.raises(PicnicCheckoutError):
        await place_order(client, sleep=_no_sleep)
    # Payment must never be attempted when checkout/start failed.
    assert client.initiate_payment_calls == []


async def test_place_order_3ds_raises():
    client = FakePicnicClient()
    client.cart = {"mts": 1}
    client.checkout_start_results = [{"order_id": "ord-3"}]
    client.initiate_payment_result = {
        "issuer_authentication_url": "https://3ds.example/auth",
        "transaction_id": "tx",
    }

    with pytest.raises(PicnicCheckoutError):
        await place_order(client, sleep=_no_sleep)


async def test_place_order_poll_timeout_returns_processing():
    """If the order was submitted (order_id + payment accepted) but no terminal
    status arrives, report it as submitted/PROCESSING — never as a failure, since
    the order has in fact been placed (verified live: the cart is cleared)."""
    client = FakePicnicClient()
    client.cart = {"mts": 1}
    client.checkout_start_results = [{"order_id": "ord-4"}]
    client.initiate_payment_result = {"transaction_id": "tx-4"}
    client.status_sequence = ["PENDING"]  # never reaches a terminal status

    result = await place_order(client, sleep=_no_sleep, max_attempts=3)
    assert result.order_id == "ord-4"
    assert result.status == "PROCESSING"


async def test_place_order_finished_via_alternate_status_field():
    """Accept a terminal status reported under "status" (not just "checkout_status")
    and case-insensitively — the live status shape was not pinned down."""
    client = FakePicnicClient()
    client.cart = {"mts": 1}
    client.checkout_start_results = [{"order_id": "ord-5"}]
    client.initiate_payment_result = {"transaction_id": "tx-5"}
    client.status_responses = [{"status": "completed"}]

    result = await place_order(client, sleep=_no_sleep)
    assert result.status == "FINISHED"


async def test_place_order_failed_status_raises():
    client = FakePicnicClient()
    client.cart = {"mts": 1}
    client.checkout_start_results = [{"order_id": "ord-6"}]
    client.initiate_payment_result = {"transaction_id": "tx-6"}
    client.status_sequence = ["FAILED"]

    with pytest.raises(PicnicCheckoutError):
        await place_order(client, sleep=_no_sleep)


# ── Answers that never came ───────────────────────────────────────────

LOST = [
    requests.ReadTimeout("Read timed out."),
    requests.ConnectionError("Connection aborted."),
    NoJson("Picnic API returned a non-JSON response (HTTP 504)", status_code=504, body="Gateway Timeout"),
]


def _refused() -> requests.ConnectionError:
    """The real thing, from a port of this machine nobody listens on."""
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    with pytest.raises(requests.ConnectionError) as refused:
        requests.post(f"http://127.0.0.1:{port}/", timeout=5)
    return refused.value


#: What `requests` raises when no connection came about: nothing was sent.
NEVER_ASKED = {
    "connect timeout": lambda: requests.ConnectTimeout("Connection to picnic.app timed out."),
    "refused": _refused,
    "no such host": lambda: requests.ConnectionError(MaxRetryError(
        None, "/", NameResolutionError("picnic.app", None, socket.gaierror(-2, "Name or service not known")))),
}


def _ready_to_pay() -> FakePicnicClient:
    client = FakePicnicClient()
    client.cart = {"mts": 1}
    client.checkout_start_results = [{"order_id": "ord-7", "total_price": 5000}]
    return client


def _failing(client: FakePicnicClient, method: str, failure: Exception) -> list[str]:
    """`method` raises `failure`; the order ids it was called with."""
    calls: list[str] = []

    async def fails(order_id: str) -> dict:
        calls.append(order_id)
        raise failure

    setattr(client, method, fails)
    return calls


@pytest.mark.parametrize("failure", LOST, ids=lambda e: type(e).__name__)
async def test_place_order_without_an_answer_to_the_payment_is_processing(failure):
    """The order may exist: an error would invite ordering it again."""
    client = _ready_to_pay()
    payments = _failing(client, "initiate_payment", failure)

    result = await place_order(client, sleep=_no_sleep)

    assert (result.order_id, result.status, result.total_price_cents) == ("ord-7", "PROCESSING", 5000)
    assert payments == ["ord-7"]                              # never paid twice


@pytest.mark.parametrize("failure", NEVER_ASKED.values(), ids=NEVER_ASKED)
async def test_place_order_that_never_reached_picnic_with_the_payment_raises(failure):
    """Nothing was sent, so nothing was ordered: that outcome is known too."""
    error = failure()
    client = _ready_to_pay()
    payments = _failing(client, "initiate_payment", error)

    with pytest.raises(type(error)) as raised:
        await place_order(client, sleep=_no_sleep)

    assert raised.value is error
    assert payments == ["ord-7"]


@pytest.mark.parametrize("failure", NEVER_ASKED.values(), ids=NEVER_ASKED)
async def test_place_order_that_never_reached_picnic_for_the_status_is_processing(failure):
    """By then the payment is accepted: it is the poll that wasn't sent."""
    client = _ready_to_pay()
    _failing(client, "get_checkout_status", failure())

    assert (await place_order(client, sleep=_no_sleep)).status == "PROCESSING"


@pytest.mark.parametrize("refusal", [
    NoJson("(HTTP 403)", status_code=403, body="Forbidden"), NoJson("(HTTP 429)", status_code=429, body=""),
    PicnicAuthError("Picnic authentication error"), PicnicReauthRequired("2FA"), PicnicNotConfigured("not set")],
    ids=str)
async def test_place_order_with_a_refused_payment_raises(refusal):
    """Picnic said no, or there is no login to ask with: that outcome is known."""
    client = _ready_to_pay()
    _failing(client, "initiate_payment", refusal)

    with pytest.raises(type(refusal)) as raised:
        await place_order(client, sleep=_no_sleep)

    assert raised.value is refusal


@pytest.mark.parametrize("error, message", [
    ({"code": "PAYMENT_REFUSED", "message": "Zahlung abgelehnt"}, "Zahlung abgelehnt"),
    ({"code": "PAYMENT_REFUSED"}, "Checkout fehlgeschlagen"),
])
async def test_place_order_with_an_error_code_for_the_payment_says_so_at_once(error, message):
    client = _ready_to_pay()
    client.initiate_payment_result = {"error": error}
    polls = _failing(client, "get_checkout_status", AssertionError("nothing to wait for"))

    with pytest.raises(PicnicCheckoutError) as raised:
        await place_order(client, sleep=_no_sleep)

    assert (str(raised.value), polls) == (message, [])


START, PAY = "/cart/checkout/start", "/cart/checkout/initiate_payment"
STATUS = "/cart/checkout/order/ord-7/status"
#: Answers nobody can read, as the far end sends them: (HTTP status, body).
UNREADABLE = {
    "200 empty": (200, ""), "204": (204, ""), "200 HTML": (200, "<html>Einen Moment bitte</html>"),
    "null": (200, "null"), "list": (200, "[]"), "string": (200, '""'), "number": (200, "7"),
    "null error": (200, '{"error": null}'),
}


@pytest.mark.parametrize("page", UNREADABLE.values(), ids=UNREADABLE)
async def test_place_order_with_an_unreadable_answer_to_the_payment_is_processing(picnic_wire, page):
    """The payment went out, and that is no refusal: the order may exist."""
    picnic_wire.answers = {START: {"order_id": "ord-7", "total_price": 5000}}
    picnic_wire.pages = {PAY: page}

    result = await place_order(PicnicClient(), sleep=_no_sleep)

    assert (result.order_id, result.status, result.total_price_cents) == ("ord-7", "PROCESSING", 5000)
    assert picnic_wire.paths == ["/cart", START, PAY]


@pytest.mark.parametrize("page", [*UNREADABLE.values(), (200, '{"checkout_status": 7}')], ids=[*UNREADABLE, "no text"])
async def test_place_order_with_an_unreadable_status_is_processing(picnic_wire, page):
    picnic_wire.answers = {START: {"order_id": "ord-7", "total_price": 5000}}
    picnic_wire.pages = {STATUS: page}

    result = await place_order(PicnicClient(), max_attempts=2, sleep=_no_sleep)

    assert (result.order_id, result.status, result.total_price_cents) == ("ord-7", "PROCESSING", 5000)
    assert picnic_wire.paths.count(PAY) == 1


@pytest.mark.parametrize("failure", [
    *LOST, NoJson("(HTTP 403)", status_code=403, body="Forbidden"), PicnicReauthRequired("2FA")],
    ids=lambda e: type(e).__name__)
async def test_place_order_with_a_failed_status_poll_is_processing(failure):
    """The payment was accepted; why the poll failed changes nothing about that."""
    client = _ready_to_pay()
    polls = _failing(client, "get_checkout_status", failure)

    result = await place_order(client, sleep=_no_sleep)

    assert (result.order_id, result.status, result.total_price_cents) == ("ord-7", "PROCESSING", 5000)
    assert polls == ["ord-7"]                                 # don't keep knocking


# ── Refusals in JSON, whose HTTP status the library drops ─────────────

FORBIDDEN = '{"message": "Forbidden"}'
MOV = '{"error": {"code": "MINIMUM_ORDER_VALUE", "message": "Mindestbestellwert nicht erreicht"}}'


def _order(picnic_wire, **pages: tuple[int, str]) -> None:
    picnic_wire.answers = {START: {"order_id": "ord-7", "total_price": 5000}}
    picnic_wire.pages = {{"start": START, "pay": PAY, "status": STATUS}[k]: v for k, v in pages.items()}


@pytest.mark.parametrize("status", [403, 429, 500])
async def test_a_json_block_at_the_start_never_gets_to_the_payment(picnic_wire, status):
    _order(picnic_wire, start=(status, FORBIDDEN))
    with pytest.raises(PicnicAPIError, match="Forbidden") as raised:
        await place_order(PicnicClient(), sleep=_no_sleep)
    assert raised.value.status_code == status
    assert picnic_wire.paths == ["/cart", START]


@pytest.mark.parametrize("status", [200, 400, 422])
async def test_picnics_own_words_reach_the_household_whatever_the_status(picnic_wire, status):
    _order(picnic_wire, start=(status, MOV))
    with pytest.raises(PicnicCheckoutError, match="Mindestbestellwert"):
        await place_order(PicnicClient(), sleep=_no_sleep)

    _order(picnic_wire, pay=(status, MOV))
    with pytest.raises(PicnicCheckoutError, match="Mindestbestellwert"):
        await place_order(PicnicClient(), sleep=_no_sleep)
    assert picnic_wire.paths.count(PAY) == 1


@pytest.mark.parametrize("body", [
    '{"resolve_key": "age_verified"}', '{"error": {"resolve_key": "age_verified", "message": "Alter bestätigen"}}'])
async def test_a_resolve_key_is_followed_whatever_the_status(picnic_wire, body):
    _order(picnic_wire, start=(409, body))
    with pytest.raises(PicnicCheckoutError):
        await place_order(PicnicClient(), sleep=_no_sleep)
    assert picnic_wire.paths == ["/cart", START, START]


@pytest.mark.parametrize("status", [403, 429])
async def test_a_payment_refused_in_json_is_a_sure_refusal(picnic_wire, status):
    _order(picnic_wire, pay=(status, FORBIDDEN))
    with pytest.raises(PicnicAPIError, match="Forbidden"):
        await place_order(PicnicClient(), sleep=_no_sleep)
    assert picnic_wire.paths == ["/cart", START, PAY]


@pytest.mark.parametrize("body", [FORBIDDEN, "{}", '{"error": {"code": "INTERNAL", "message": "oops"}}'])
async def test_a_payment_that_ends_in_a_json_500_is_processing(picnic_wire, body):
    """It may have gone through all the same, and is never sent again."""
    _order(picnic_wire, pay=(500, body))
    result = await place_order(PicnicClient(), sleep=_no_sleep)
    assert (result.order_id, result.status, result.total_price_cents) == ("ord-7", "PROCESSING", 5000)
    assert picnic_wire.paths == ["/cart", START, PAY]


@pytest.mark.parametrize("status, polls", [(403, 1), (429, 1), (500, 1), (404, 3)])
async def test_a_status_refused_in_json_is_processing(picnic_wire, status, polls):
    """A block ends the polling; "not known yet" doesn't."""
    _order(picnic_wire, status=(status, FORBIDDEN))
    result = await place_order(PicnicClient(), max_attempts=3, sleep=_no_sleep)
    assert (result.order_id, result.status) == ("ord-7", "PROCESSING")
    assert picnic_wire.paths == ["/cart", START, PAY, *[STATUS] * polls]
