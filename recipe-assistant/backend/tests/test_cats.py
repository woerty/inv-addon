from datetime import datetime, timedelta, timezone

from httpx import AsyncClient


async def _food(client: AsyncClient, name="Nass", unit="Beutel", amounts=(0.5, 1, 2)):
    r = await client.post(
        "/api/cats/foods", json={"name": name, "unit": unit, "amounts": list(amounts)}
    )
    assert r.status_code == 201
    return r.json()


async def _feed(client: AsyncClient, food, amount, **extra):
    return await client.post(
        "/api/cats/feedings", json={"food_id": food["id"], "amount": amount, **extra}
    )


async def test_status_empty(client: AsyncClient):
    r = await client.get("/api/cats/status")
    assert r.status_code == 200
    assert r.json() == {"foods": [], "last": None, "today": []}


async def test_food_crud(client: AsyncClient):
    food = await _food(client, name=" Nass ", amounts=(2, 0.5, 1, 1))
    assert food["name"] == "Nass"
    assert food["unit"] == "Beutel"
    assert food["amounts"] == [0.5, 1, 2]          # sorted, no duplicates

    dup = await client.post("/api/cats/foods", json={"name": "Nass", "amounts": [1]})
    assert dup.status_code == 409

    r = await client.put(
        f"/api/cats/foods/{food['id']}",
        json={"name": "Nassfutter", "unit": "Dose", "amounts": [1]},
    )
    assert r.json() == {"id": food["id"], "name": "Nassfutter", "unit": "Dose", "amounts": [1]}
    assert (await client.delete(f"/api/cats/foods/{food['id']}")).status_code == 200
    assert (await client.delete(f"/api/cats/foods/{food['id']}")).status_code == 404
    assert (await client.get("/api/cats/foods")).json() == []


async def test_food_rejects_bad_input(client: AsyncClient):
    bad = [
        {"name": "  ", "amounts": [1]},
        {"name": "Nass", "amounts": []},
        {"name": "Nass", "amounts": [0]},
        {"name": "Nass", "amounts": [-1]},
        {"name": "Nass", "amounts": [1, 2, 3, 4, 5, 6]},
    ]
    for body in bad:
        assert (await client.post("/api/cats/foods", json=body)).status_code == 422, body


async def test_feeding_shows_in_status(client: AsyncClient):
    nass = await _food(client)
    r = await _feed(client, nass, 0.5)
    assert r.status_code == 201
    row = r.json()
    assert (row["food"], row["amount"], row["unit"]) == ("Nass", 0.5, "Beutel")

    status = (await client.get("/api/cats/status")).json()
    assert status["last"]["id"] == row["id"]
    assert 0 <= status["last"]["seconds_ago"] < 5
    assert status["today"] == [{"food": "Nass", "unit": "Beutel", "amount": 0.5, "count": 1}]


async def test_today_sums_per_food_in_order_of_the_day(client: AsyncClient):
    nass = await _food(client)
    trocken = await _food(client, "Trocken", "g", (10, 20))
    await _feed(client, nass, 1)
    await _feed(client, trocken, 20)
    await _feed(client, nass, 0.5)
    await _feed(client, trocken, 10)
    today = (await client.get("/api/cats/status")).json()["today"]
    assert today == [
        {"food": "Nass", "unit": "Beutel", "amount": 1.5, "count": 2},
        {"food": "Trocken", "unit": "g", "amount": 30, "count": 2},
    ]


async def test_feeding_rejects_bad_input(client: AsyncClient):
    nass = await _food(client)
    assert (await client.post("/api/cats/feedings",
                              json={"food_id": 999, "amount": 1})).status_code == 404
    assert (await _feed(client, nass, 0)).status_code == 422
    assert (await _feed(client, nass, -1)).status_code == 422
    assert (await client.get("/api/cats/feedings")).json() == []


async def test_free_amount_outside_the_buttons_is_allowed(client: AsyncClient):
    nass = await _food(client)
    assert (await _feed(client, nass, 0.75)).status_code == 201


async def test_backdated_feeding_and_last_is_newest(client: AsyncClient):
    nass = await _food(client)
    trocken = await _food(client, "Trocken", "g", (10, 20))
    await _feed(client, nass, 1)
    two_days = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    r = await _feed(client, trocken, 20, fed_at=two_days)
    assert r.status_code == 201
    assert r.json()["seconds_ago"] >= 2 * 86400 - 5

    status = (await client.get("/api/cats/status")).json()
    assert status["last"]["food"] == "Nass"        # newest by time, not by id
    assert [t["food"] for t in status["today"]] == ["Nass"]

    log = (await client.get("/api/cats/feedings")).json()
    assert [x["food"] for x in log] == ["Nass", "Trocken"]


async def test_future_feeding_rejected(client: AsyncClient):
    nass = await _food(client)
    later = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    assert (await _feed(client, nass, 1, fed_at=later)).status_code == 422


async def test_delete_feeding_is_the_undo(client: AsyncClient):
    nass = await _food(client)
    row = (await _feed(client, nass, 1)).json()
    assert (await client.delete(f"/api/cats/feedings/{row['id']}")).status_code == 200
    assert (await client.delete(f"/api/cats/feedings/{row['id']}")).status_code == 404
    status = (await client.get("/api/cats/status")).json()
    assert status["last"] is None and status["today"] == []


async def test_log_keeps_name_and_unit_after_food_changes(client: AsyncClient):
    nass = await _food(client)
    await _feed(client, nass, 1)
    await client.put(f"/api/cats/foods/{nass['id']}",
                     json={"name": "Nass", "unit": "g", "amounts": [85]})
    await client.delete(f"/api/cats/foods/{nass['id']}")
    row = (await client.get("/api/cats/feedings")).json()[0]
    assert (row["food"], row["amount"], row["unit"]) == ("Nass", 1, "Beutel")
