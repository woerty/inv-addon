"""„Mach die Picnic-Bestellung fertig“, from the question to the card, through the real tools.

The Claude of this test follows the recipe of the system prompt and knows nothing else:
each of its rounds is a function of the request, and reads only the results in there. So
whatever it puts on the card or says about it is in a tool's result.
"""

import json
import math
import re
from datetime import date, datetime, timedelta

from sqlalchemy import select

from app.models import (
    CatFeeding,
    Dish,
    DishIngredient,
    InventoryItem,
    InventoryLog,
    MealPlanEntry,
    PicnicEanLink,
    PicnicProduct,
)
from app.models.assistant import AssistantProposal
from app.services.assistant import loop
from app.services.assistant.picnic_reads import UNAVAILABLE_PRICE_CENTS, AssistantPicnic
from app.services.picnic.pacing import PicnicPacer
from tests.assistant_fakes import (
    NOW,
    FakeResponse,
    FakeStreamingAI,
    _no_pause,
    assistant_env,  # noqa: F401
    text,
    tool_use,
)
from tests.test_assistant_picnic_tools import Picnic, _line

QUESTION = ("Bitte eine Picnic-Bestellung fertig machen auf Grundlage von Verbräuchen und Mustern "
            "der letzten Zeit.")
TOMORROW = date(2026, 12, 22)


# --- The household ---


def _regular(barcode: str, name: str, *, every: int, stock: int) -> list:
    """An article of the product s<barcode>: for six weeks a pack is bought, and one used up,
    every so many days."""
    days = [NOW - timedelta(days=ago) for ago in range(41, 0, -every)]
    return [
        InventoryItem(barcode=barcode, name=name, quantity=stock, category="Vorrat"),
        PicnicEanLink(ean=barcode, picnic_id=f"s{barcode}"),
        *(InventoryLog(barcode=barcode, name=name, action=action, quantity_before=before,
                       quantity_after=3 - before, timestamp=day)
          for day in days for action, before in (("scan-in", 1), ("scan-out", 2))),
    ]


def _product(picnic_id: str, name: str, price: int | None, unit: str = "1 Stück") -> PicnicProduct:
    return PicnicProduct(picnic_id=picnic_id, name=name, unit_quantity=unit, last_price_cents=price)


def _household() -> list:
    chili = Dish(name="Chili", servings=2, ingredients=[
        DishIngredient(name="Bohnen", picnic_id="s1", packs=2, link_state="manual"),
        DishIngredient(name="Tofu", picnic_id="s2", packs=1, link_state="manual"),
        DishIngredient(name="Reis", amount="250 g"),                    # linked to nothing
    ])
    return [
        MealPlanEntry(day=TOMORROW, slot="abend", dish=chili, title="Chili", servings=2),
        _product("s1", "Kidneybohnen", 89), _product("s2", "Tofu", UNAVAILABLE_PRICE_CENTS),
        *_regular("3", "Hafermilch", every=4, stock=1), _product("s3", "Hafermilch", 149),
        *_regular("4", "Butter", every=6, stock=0), _product("s4", "Butter", UNAVAILABLE_PRICE_CENTS),
        *_regular("5", "Eier", every=7, stock=0),                       # not in the catalog
        *_regular("6", "Kaffee", every=10, stock=5), _product("s6", "Kaffee", 599),
        *_regular("7", "Joghurt", every=5, stock=0), _product("s7", "Joghurt", 129),    # in the cart
        *_regular("8", "Brot", every=5, stock=0), _product("s8", "Brot", 279),          # on its way
        InventoryItem(barcode="9", name="Felix Gelee", quantity=1, category="Tierbedarf"),
        PicnicEanLink(ean="9", picnic_id="s9"), _product("s9", "Felix Gelee", 749, "12 x 85 g"),
        *(CatFeeding(food="Felix", amount=1, unit="Beutel", fed_at=NOW - timedelta(days=ago, hours=hours))
          for ago in range(14) for hours in (1, 6, 10)),
    ]


def _shop() -> Picnic:
    shop = Picnic()
    shop.cart_items = {"s7": 1}
    shop.deliver("open", "CURRENT", "2026-12-23T18:00:00+01:00", lines=[_line("s8", "Brot", 1, 279)])

    def hits(*found: tuple[str, str, int]) -> list[dict]:
        return [{"type": "CATEGORY", "items": [
            {"id": picnic_id, "name": name, "display_price": price, "unit_quantity": "1 Stück"}
            for picnic_id, name, price in found
        ]}]
    shop.search_results = {
        "reis": hits(("s10", "Basmatireis", 199)),
        "butter": hits(("s4", "Butter", UNAVAILABLE_PRICE_CENTS), ("s11", "Süßrahmbutter", 259)),
        "eier": hits(("s5", "Eier", 299)),
        "tofu": hits(("s2", "Tofu", UNAVAILABLE_PRICE_CENTS)),
    }
    return shop


# --- The Claude of this test ---


def _results(request: dict, name: str) -> list[dict]:
    """What this tool has answered so far, the newest last."""
    blocks = [block for message in request["messages"] for block in message["content"]]
    ids = [block["id"] for block in blocks if block["type"] == "tool_use" and block["name"] == name]
    found = [block for block in blocks if block["type"] == "tool_result" and block["tool_use_id"] in ids]
    assert not any(block["is_error"] for block in found), found
    return [json.loads(block["content"]) for block in found]


def _calls(*inputs: tuple[str, dict]) -> FakeResponse:
    return FakeResponse([tool_use(f"toolu_{name}_{number}_{len(inputs)}", name, given)
                         for number, (name, given) in enumerate(inputs)], "tool_use")


class Claude:
    """`wanted` is its shopping list: name -> [picnic_id (None: to be searched), packs, reason]."""

    def __init__(self) -> None:
        self.wanted: dict[str, list] = {}
        self.missing: list[str] = []
        self.searched: list[str] = []

    def look(self, request: dict) -> FakeResponse:
        now = request["messages"][0]["content"][0]["text"]
        day, month, year = map(int, re.match(r"Jetzt: \w\w (\d+)\.(\d+)\.(\d+)", now).groups())
        today = date(year, month, day)
        return _calls(
            ("get_needs", {"start": today.isoformat(), "end": (today + timedelta(days=7)).isoformat()}),
            ("get_consumption", {"days": 42}), ("get_cat_food", {"days": 14}), ("get_cart", {}),
            ("get_orders", {}),
        )

    def search_what_is_missing(self, request: dict) -> FakeResponse:
        (needs,), (used,), (cats,) = (_results(request, f"get_{what}")
                                      for what in ("needs", "consumption", "cat_food"))
        (cart,), (orders,) = _results(request, "get_cart"), _results(request, "get_orders")
        there = {item["picnic_id"] for item in cart["items"]}
        there |= {item["picnic_id"] for order in orders["orders"] for item in order["items"]}

        for item in needs["items"]:
            if item["missing"]:
                self.wanted[item["name"]] = [item["picnic_id"], item["missing"], "für den Plan"]
        for item in needs["unlinked"]:
            self.wanted[item["name"]] = [None, 1, "für den Plan"]
        for item in used["products"]:
            left = item["days_left_estimate"]
            if (len(item["purchase_dates"]) > 1 and left is not None and left <= 7
                    and item["picnic_id"] not in there):
                packs = math.ceil(7 * item["consumed"] / used["days"])
                known = item["picnic_id"] if item["available"] is not False else None
                self.wanted[item["name"]] = [known, packs, "geht aus"]
        (felix,), (pack,) = cats["foods"], cats["stock_candidates"]
        per_pack = int(pack["unit_quantity"].split(" x ")[0])
        if pack["available"] and pack["quantity"] * per_pack / felix["per_day"] <= 7:
            self.wanted[pack["name"]] = [
                pack["picnic_id"], math.ceil(7 * felix["per_day"] / per_pack), "wird knapp"]
        return self._search(name for name, (picnic_id, *_) in self.wanted.items() if picnic_id is None)

    def _search(self, names) -> FakeResponse:
        self.searched = list(names)
        return _calls(*(("search_picnic", {"query": name}) for name in self.searched))

    def propose(self, request: dict) -> FakeResponse:
        for name, found in zip(self.searched, _results(request, "search_picnic")[-len(self.searched):]):
            offer = next((hit for hit in found["results"] if hit["available"]), None)
            if offer is None:
                self.missing.append(name)
                del self.wanted[name]
            else:
                self.wanted[name][0] = offer["picnic_id"]
        return _calls(("propose_cart", {"title": "Wocheneinkauf", "lines": [
            {"picnic_id": picnic_id, "count": packs, "reason": reason}
            for picnic_id, packs, reason in self.wanted.values()
        ]}))

    def search_what_the_card_lacks(self, request: dict) -> FakeResponse:
        *_, card = _results(request, "propose_cart")
        ids = [row["key"] for row in card["rejected"] if "muss erst gesucht werden" in row["why"]]
        ids += [line["picnic_id"] for line in card["unavailable"]]
        return self._search(name for name, (picnic_id, *_) in self.wanted.items() if picnic_id in ids)

    def tell(self, request: dict) -> FakeResponse:
        *_, card = _results(request, "propose_cart")
        assert card["rejected"] == card["unavailable"] == []
        total = f"{card['total_cents'] / 100:.2f}".replace(".", ",")
        return FakeResponse([text(
            f"{card['line_count']} Positionen, ungefähr {total} €. Es fehlt: {', '.join(self.missing)}. "
            "Tipp auf die Karte, dann in der Picnic-App prüfen und abschicken.")])


async def test_an_order_from_consumption_and_patterns(assistant_env, monkeypatch):
    monkeypatch.setattr(loop, "utc_now", lambda: NOW)
    env, shop = assistant_env, _shop()
    env.picnic = AssistantPicnic(shop, pacer=PicnicPacer(sleep=_no_pause))
    async with env.sessions() as db:
        db.add_all(_household())
        await db.commit()
    thread_id, claude = await env.thread(), Claude()
    ai = FakeStreamingAI([claude.look, claude.search_what_is_missing, claude.propose,
                          claude.search_what_the_card_lacks, claude.propose, claude.tell])
    turn = await env.ask(ai, thread_id, QUESTION)

    assert (turn.status, turn.error) == ("done", "")
    async with env.sessions() as db:
        first, card = await db.scalars(select(AssistantProposal).order_by(AssistantProposal.id))
    assert (first.status, card.status) == ("superseded", "pending")
    assert {line["name"]: (line["picnic_id"], line["count"]) for line in card.payload["lines"]} == {
        "Kidneybohnen": ("s1", 2), "Basmatireis": ("s10", 1), "Hafermilch": ("s3", 2),
        "Süßrahmbutter": ("s11", 2), "Eier": ("s5", 1), "Felix Gelee": ("s9", 2),
    }
    total = 2 * 89 + 199 + 2 * 149 + 2 * 259 + 299 + 2 * 749
    assert card.payload["total_cents"] == total == 2990
    (*_, said) = (await env.messages(thread_id))[-1].content
    assert said["text"].startswith("6 Positionen, ungefähr 29,90 €. Es fehlt: Tofu. ")
    # Four searches, the cart and the orders once each, and nothing is in the cart yet.
    assert sorted(shop.calls) == ["cart", "deliveries", "delivery open", "search Butter", "search Eier",
                                  "search Reis", "search Tofu"]
    assert shop.added_products == [] and shop.cart_items == {"s7": 1}
