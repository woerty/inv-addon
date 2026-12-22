"""The demo server's stand-ins and sample data (dev/demo.py)."""

import json
import os
import socket
import subprocess
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import PlainTextResponse
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.models import (
    CatFeeding,
    CatFood,
    Dish,
    GroomLog,
    InventoryItem,
    InventoryLog,
    MealPlanEntry,
    Person,
    StorageLocation,
    TrackedProduct,
)
from app.services import plan_ops
from app.services import barcode
from app.services.groomer.inventory_prompt import CATEGORIES
from app.services.picnic import client as picnic_client
from app.services.picnic import offers
from dev import demo
from tests.conftest import TestingSessionLocal

BACKEND = Path(demo.__file__).parent.parent


@pytest.fixture
def fakes(monkeypatch):
    """The demo's stand-ins with Picnic switched on; put back afterwards."""
    monkeypatch.setenv("PICNIC_MAIL", "demo@example.invalid")
    monkeypatch.setenv("PICNIC_PASSWORD", "demo")
    get_settings.cache_clear()
    offers._reset_cache()
    plan_ops.forget_live_cart()
    restore = demo.install_fakes()
    yield
    restore()
    offers._reset_cache()
    plan_ops.forget_live_cart()


@pytest.fixture
async def seeded():
    async with TestingSessionLocal() as session:
        await demo.seed(session)


async def rows(model):
    async with TestingSessionLocal() as session:
        return (await session.execute(select(model))).scalars().all()


def this_week() -> dict[str, str]:
    today = demo.local_today()
    monday = today - timedelta(days=today.weekday())
    return {"start": monday.isoformat(), "end": (monday + timedelta(days=6)).isoformat()}


# --- Stand-ins ---


async def test_fakes_answer_without_network(fakes, monkeypatch):
    from app.routers import inventory as inventory_router
    from app.services.groomer import inventory as groomer_inventory

    def no_network(*args, **kwargs):
        raise AssertionError("the demo asked a barcode database")

    monkeypatch.setattr(barcode.httpx, "AsyncClient", no_network)

    assert isinstance(picnic_client.get_picnic_client(), demo.DemoPicnicClient)
    for module in (barcode, inventory_router, groomer_inventory):
        assert (await module.lookup_barcode("123"))["name"] == "Unbekanntes Produkt"


def test_fakes_are_put_back():
    before = (picnic_client._client_singleton, barcode.lookup_barcode)

    demo.install_fakes()()

    assert (picnic_client._client_singleton, barcode.lookup_barcode) == before


def test_start_refuses_without_the_fakes(fakes, monkeypatch):
    url = get_settings().database_url
    demo.require_fakes(url)  # everything in place

    with pytest.raises(SystemExit):
        demo.require_fakes("sqlite+aiosqlite:////elsewhere.db")
    monkeypatch.setattr(picnic_client, "_client_singleton", None)
    with pytest.raises(SystemExit):
        demo.require_fakes(url)


def test_an_existing_database_is_only_replaced_when_it_is_a_demo(tmp_path):
    (tmp_path / "demo.db").write_text("old")
    demo.remove_old_database(tmp_path / "demo.db")
    assert not (tmp_path / "demo.db").exists()

    (tmp_path / "recipe.db").write_text("the household's")
    with pytest.raises(SystemExit):
        demo.remove_old_database(tmp_path / "recipe.db")
    assert (tmp_path / "recipe.db").exists()


CUT_OFF = """
import json, socket, sys
from pathlib import Path
from dev import demo
demo.prepare_environment(Path("demo.db").resolve())
demo.block_network()
from app.config import get_settings
from app.database import engine
from app.services.ai_json import get_ai_client, has_key
errors = []
for attempt in (
    lambda: socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=2),
    lambda: socket.getaddrinfo("example.invalid", 443),
):
    try:
        attempt()
        errors.append(None)
    except OSError as exc:
        errors.append(str(exc))
print(json.dumps({**get_settings().model_dump(), "engine": str(engine.url),
                  "has_key": has_key(get_ai_client()), "errors": errors}))
"""


def test_the_demo_process_is_cut_off(tmp_path):
    """No .env, no key of the shell and no login gets in, and no connection gets out."""

    secrets = {
        "DATABASE_URL": "postgresql+asyncpg://real", "PICNIC_MAIL": "real", "PICNIC_EMAIL": "real",
        "PICNIC_PASSWORD": "real", "ANTHROPIC_API_KEY": "real", "ANTHROPIC_AUTH_TOKEN": "real",
        "OPENAI_API_KEY": "real", "SCANNER_TOKEN": "real", "ASS3_URL": "http://real", "ASS3_TOKEN": "real",
        "GROOMER_ENABLED": "true",
    }
    (tmp_path / ".env").write_text(
        "".join(f"{k}={v}\n" for k, v in {**secrets, "PICNIC_COUNTRY_CODE": "NL"}.items())
    )
    # A login of `ant auth login`; the SDK would complain about this one if it looked.
    (tmp_path / ".config" / "anthropic").mkdir(parents=True)
    (tmp_path / ".config" / "anthropic" / "active_config").write_text("default")
    with socket.create_server(("127.0.0.1", 0)) as listening:
        done = subprocess.run(
            [sys.executable, "-c", CUT_OFF, str(listening.getsockname()[1])],
            cwd=tmp_path, env={**os.environ, **secrets, "HOME": str(tmp_path), "PYTHONPATH": str(BACKEND)},
            capture_output=True, text=True, timeout=60,
        )
    assert done.returncode == 0, done.stderr
    result = json.loads(done.stdout)

    assert result["database_url"] == result["engine"] == f"sqlite+aiosqlite:///{tmp_path / 'demo.db'}"
    assert (result["picnic_email"], result["picnic_password"]) == ("demo@example.invalid", "demo")
    assert result["picnic_country_code"] == "DE"
    assert result["groomer_enabled"] is False and result["has_key"] is False
    for name in ("anthropic_api_key", "openai_api_key", "scanner_token", "ass3_url", "ass3_token"):
        assert result[name] == "", name
    assert result["errors"] == [f"[Errno 111] {demo.CUT_OFF}"] * 2


async def test_pictures_come_from_the_demo_itself():
    app = FastAPI()
    app.middleware("http")(demo.local_pictures)

    @app.get("/assets/app.js", response_class=PlainTextResponse)
    async def script():
        return "src=`https://storefront-prod.de.picnicinternational.com/static/images/${id}/small.png`"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        assert (await http.get("/assets/app.js")).text == "src=`/static/images/${id}/small.png`"
        picture = await http.get("/static/images/hafer/small.png")
    assert picture.status_code == 200
    assert picture.headers["content-type"].startswith("image/svg+xml")


# --- Picnic as the app sees it ---


async def test_picnic_has_a_cart_orders_offers_and_finds_everything(fakes, client):
    cart = (await client.get("/api/picnic/cart")).json()
    assert len(cart["items"]) == 3
    assert all(item["price_cents"] and item["name"] != item["picnic_id"] for item in cart["items"])

    for query in ("milch", "Quittengelee"):
        results = (await client.get("/api/picnic/search", params={"q": query})).json()["results"]
        assert len(results) >= 5
        assert query.lower() in results[0]["name"].lower()
    added = (await client.post(
        "/api/picnic/cart/add", json={"picnic_id": results[0]["picnic_id"], "count": 2}
    )).json()
    assert added["items"][-1]["name"] == results[0]["name"]

    found = (await client.get("/api/picnic/offers")).json()["offers"]
    assert len(found) >= 6
    assert all(offer["promo_label"] for offer in found)

    slots = (await client.get("/api/picnic/cart/delivery-slots")).json()
    assert slots["selected_slot_id"] in {slot["slot_id"] for slot in slots["slots"]}


async def test_one_delivery_is_on_its_way_and_two_are_done(fakes, client):
    orders = (await client.get("/api/picnic/orders/recent")).json()["orders"]

    assert [order["status"] for order in orders] == ["CURRENT", "COMPLETED", "COMPLETED"]
    upcoming, *delivered = orders
    now = datetime.now(UTC)
    assert now < datetime.fromisoformat(upcoming["slot_start"]) < datetime.fromisoformat(upcoming["slot_end"])
    assert (upcoming["slot_start"] < upcoming["eta_start"] < upcoming["eta_end"] < upcoming["slot_end"])
    assert all(datetime.fromisoformat(order["delivered_at"]) < now for order in delivered)
    assert all(order["items"] and order["total_price_cents"] for order in orders)


async def test_order_and_login_can_be_played_through(fakes, client):
    placed = await client.post("/api/picnic/cart/checkout")
    assert placed.json()["status"] == "FINISHED"
    assert (await client.get("/api/picnic/cart")).json()["items"] == []

    assert (await client.post("/api/picnic/login/start")).json() == {"status": "awaiting_2fa"}
    assert (await client.post("/api/picnic/login/send-code", json={"channel": "SMS"})).status_code == 200
    assert (await client.post("/api/picnic/login/verify", json={"code": "000000"})).status_code == 400
    assert (await client.post("/api/picnic/login/verify", json={"code": "123456"})).status_code == 200
    assert isinstance(picnic_client.get_picnic_client(), demo.DemoPicnicClient)


# --- Sample data ---


async def test_seed_fills_the_inventory(seeded):
    items = await rows(InventoryItem)
    today = demo.local_today()

    assert len(await rows(StorageLocation)) == 3
    assert len(items) == 40
    assert len({item.barcode for item in items}) == 40
    assert [len(item.name) for item in items if len(item.name) >= 60] == [80]
    unknown = [item for item in items if item.name == "Unbekanntes Produkt"]
    assert len(unknown) == 2
    assert sum(item.quantity == 0 for item in items) == 3
    expiring = [item.expiration_date for item in items if item.expiration_date]
    assert len(expiring) == 5
    assert sum(today <= day <= today + timedelta(days=3) for day in expiring) == 2
    assert sum(item.is_pinned for item in items) == 2
    categories = {item.category for item in items if item not in unknown}
    assert categories <= set(CATEGORIES)
    assert len(categories) >= 10
    # A browser on the demo must not load pictures from a shop either.
    assert {item.image_url.split("/")[1] for item in items if item.image_url} == {"static"}


async def test_seed_fills_dishes_and_two_weeks(seeded):
    dishes = await rows(Dish)
    entries = await rows(MealPlanEntry)
    today = demo.local_today()
    monday = today - timedelta(days=today.weekday())

    assert len(await rows(Person)) == 2
    assert len(dishes) == 8
    assert max(len(dish.ingredients) for dish in dishes) == 20
    states = {row.link_state for dish in dishes for row in dish.ingredients}
    assert {"auto", "unsure", "new", "manual"} <= states
    assert all(bool(row.picnic_id) == (row.link_state in ("auto", "unsure", "manual"))
               for dish in dishes for row in dish.ingredients)

    weeks = Counter((entry.day - monday).days // 7 for entry in entries)
    assert set(weeks) == {0, 1} and min(weeks.values()) >= 7
    cells = Counter((entry.day, entry.slot) for entry in entries)
    assert cells.most_common(2)[0] == ((today, "abend"), 6)
    assert cells.most_common(2)[1][1] < 6
    assert sum(entry.proposed for entry in entries) == 2
    assert sum(entry.dish_id is None for entry in entries) == 2


async def test_seed_fills_rules_cats_and_logs(seeded):
    now = datetime.now(UTC).replace(tzinfo=None)
    stock = {item.barcode: item.quantity for item in await rows(InventoryItem)}

    rules = await rows(TrackedProduct)
    assert len(rules) == 2
    assert sum(stock[rule.barcode] < rule.min_quantity for rule in rules) == 1

    assert len(await rows(CatFood)) >= 2
    fed = [feeding.fed_at for feeding in await rows(CatFeeding)]
    assert len(fed) >= 6
    assert now - timedelta(days=2) <= min(fed) and max(fed) <= now

    history = await rows(InventoryLog)
    assert {"scan-in", "scan-out", "restock_auto"} <= {entry.action for entry in history}
    assert all(entry.timestamp <= now for entry in history)
    assert len({entry.timestamp.date() for entry in history}) >= 7
    # The newest entry of an article leaves off at what is there now.
    last = {entry.barcode: entry for entry in sorted(history, key=lambda e: e.timestamp)}
    assert all(entry.quantity_after == stock[code] for code, entry in last.items())

    groomed = await rows(GroomLog)
    assert len(groomed) == 6
    assert {entry.status for entry in groomed} == {"applied", "suggested", "undone"}
    assert any(entry.unsure and entry.status == "applied" for entry in groomed)


async def test_needs_of_the_running_week(fakes, seeded, client):
    resp = await client.get("/api/planner/needs", params=this_week())

    assert resp.status_code == 200
    needs = resp.json()
    assert needs["picnic_live"] is True
    assert needs["items"] and needs["unlinked"]


async def test_every_page_of_the_app_has_something_to_show(fakes, seeded, client):
    for path in ("inventory/", "storage-locations/", "persons/", "dashboard/summary", "cats/status",
                 "cats/feedings", "planner/dishes", "tracked-products", "groomer/log"):
        resp = await client.get(f"/api/{path}")
        assert resp.status_code == 200 and resp.json(), path


async def test_the_groomers_entries_can_be_acted_on(fakes, seeded, client):
    for entry in (await client.get("/api/groomer/log")).json():
        for action in ("accept", "undo"):
            if entry[f"can_{action}"]:
                resp = await client.post(f"/api/groomer/log/{entry['id']}/{action}")
                assert resp.status_code == 200, (entry["summary"], resp.text)


async def test_the_scheduled_reconcile_leaves_the_demo_as_it_is(fakes, seeded, client):
    """It runs a minute after the start: pictures taken before and after must match."""
    resp = await client.post("/api/tracked-products/reconcile")

    assert resp.status_code == 200
    assert resp.json()["added"] == [] and resp.json()["skipped"] == []
    assert picnic_client.get_picnic_client().gtin_calls == []
