"""The app with sample data and nobody to talk to, for looking at the UI.

    python -m dev.demo [--port 8771] [--db ./demo.db]

starts the real app on a fresh SQLite file, filled with a made-up household.
Picnic, its login and the barcode databases are stand-ins, there is no Claude
key, no .env is read, and block_network() stops whatever would still try to
get out. Everything the household does in the browser works on the demo's own
data (Picnic's in memory) and is gone with the next start.

seed() and install_fakes() are used on their own by tests/test_demo.py.
"""

from __future__ import annotations

import argparse
import asyncio
import errno
import os
import random
import sys
import tempfile
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, NamedTuple
from zlib import crc32
from zoneinfo import ZoneInfo

from fastapi import Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.services.picnic import client as picnic_client, login as picnic_login
from tests.fixtures.picnic.fake_client import FakePicnicClient

# Everything that leads to app.database (models, routers, most services) builds
# the engine from the settings when it is imported. main() has to set the
# environment before that, so those imports are inside the functions.

BERLIN = ZoneInfo("Europe/Berlin")
CUT_OFF = "Die Demo spricht mit niemandem draußen."


def local_today() -> date:
    return datetime.now(BERLIN).date()


def _utcnow() -> datetime:
    """Naive UTC, as the database keeps it."""
    return datetime.now(UTC).replace(tzinfo=None)


# --- Sample data: what Picnic sells ---


class Product(NamedTuple):
    name: str
    unit: str
    cents: int


#: By Picnic id.
PRODUCTS: dict[str, Product] = {
    "vollmilch": Product("Frische Vollmilch 3,5 %", "1 l", 119),
    "haferdrink": Product("Haferdrink Barista", "1 l", 189),
    "butter": Product("Süßrahmbutter", "250 g", 219),
    "eier": Product("Eier aus Freilandhaltung", "10 Stück", 299),
    "joghurt": Product("Naturjoghurt 3,8 %", "500 g", 109),
    "sahne": Product("Schlagsahne 30 %", "200 g", 99),
    "feta": Product("Feta aus Schafsmilch", "200 g", 229),
    "gouda": Product("Junger Gouda, gerieben", "250 g", 219),
    "parmesan": Product("Parmigiano Reggiano am Stück", "200 g", 459),
    "mozzarella": Product("Mozzarella", "125 g", 95),
    "raeuchertofu": Product("Räuchertofu", "2 x 175 g", 279),
    "hackfleisch": Product("Rinderhackfleisch", "500 g", 549),
    "lachs": Product("Lachsfilets, tiefgekühlt", "250 g", 599),
    "spinat": Product("Blattspinat, tiefgekühlt", "450 g", 149),
    "erbsen": Product("Junge Erbsen, tiefgekühlt", "750 g", 229),
    "vanilleeis": Product("Bourbon-Vanilleeis", "900 ml", 349),
    "karotten": Product("Karotten", "1 kg", 129),
    "zwiebeln": Product("Gelbe Zwiebeln", "1 kg", 139),
    "knoblauch": Product("Knoblauch", "3 Knollen", 119),
    "kartoffeln": Product("Kartoffeln, vorwiegend festkochend", "2 kg", 299),
    "paprika": Product("Paprika-Mix", "500 g", 199),
    "zucchini": Product("Zucchini", "500 g", 149),
    "aubergine": Product("Aubergine", "1 Stück", 119),
    "champignons": Product("Braune Champignons", "250 g", 179),
    "bananen": Product("Bio-Bananen", "1 kg", 199),
    "aepfel": Product("Äpfel Elstar", "1 kg", 249),
    "zitronen": Product("Bio-Zitronen", "4 Stück", 179),
    "spaghetti": Product("Spaghetti Nr. 5", "500 g", 129),
    "lasagneplatten": Product("Lasagneplatten", "500 g", 159),
    "basmatireis": Product("Basmatireis", "1 kg", 279),
    "haferflocken": Product("Haferflocken, zart", "500 g", 89),
    "linsen": Product("Rote Linsen", "500 g", 199),
    "tomaten-passiert": Product("Passierte Tomaten", "500 g", 89),
    "tomaten-gehackt": Product("Gehackte Tomaten", "400 g", 79),
    "kokosmilch": Product("Kokosmilch", "400 ml", 169),
    "kichererbsen": Product("Kichererbsen", "400 g", 99),
    "gemuesebruehe": Product("Gemüsebrühe, gekörnt", "250 g", 349),
    "olivenoel": Product("Natives Olivenöl extra", "750 ml", 899),
    "mehl": Product("Weizenmehl Type 405", "1 kg", 85),
    "schokolade": Product("Zartbitterschokolade 70 %", "100 g", 149),
    "erdnussbutter": Product("Erdnussbutter, cremig", "350 g", 299),
    "kaffee": Product("Kaffeebohnen, kräftig geröstet", "1 kg", 1399),
    "mineralwasser": Product("Mineralwasser Medium", "6 x 1,5 l", 294),
    "spuelmaschinentabs": Product("Spülmaschinentabs", "40 Stück", 499),
}

CART = {"haferdrink": 6, "bananen": 1, "mozzarella": 3}
OFFERS = {  # by Picnic id: the price before, what the badge says
    "kaffee": (1799, "22 % Rabatt"),
    "lachs": (799, "25 % Rabatt"),
    "paprika": (249, "20 % Rabatt"),
    "vanilleeis": (None, "2 für 5,00 €"),
    "gouda": (269, "jetzt 2,19 €"),
    "raeuchertofu": (349, "20 % Rabatt"),
    "schokolade": (None, "3 + 1 gratis"),
    "olivenoel": (1199, "25 % Rabatt"),
}


def _next_evening(now: datetime) -> date:
    """The day of the next delivery: today, unless it is evening already."""
    return now.date() + timedelta(days=0 if now.hour < 16 else 1)


def _iso(day: date, hour: int, minute: int = 0) -> str:
    return datetime.combine(day, time(hour, minute), BERLIN).isoformat()


class DemoPicnicClient(FakePicnicClient):
    """A Picnic shop in memory: finds something for every query, has a cart,
    a delivery on its way, two delivered ones, delivery slots and offers."""

    def __init__(self) -> None:
        super().__init__()
        now = datetime.now(BERLIN)
        evening = _next_evening(now)
        self.products = dict(PRODUCTS)
        self.user = {"user_id": "demo", "firstname": "Demo", "lastname": "Haushalt",
                     "contact_email": "demo@example.invalid"}
        self.gtin_lookup = {}
        self.cart_items = dict(CART)
        self.slot_id = "demo-slot-2"
        deliveries = [
            self._delivery("demo-lieferung-3", evening, "CURRENT",
                           {"vollmilch": 2, "paprika": 2, "hackfleisch": 1, "kartoffeln": 1, "zitronen": 1}),
            self._delivery("demo-lieferung-2", now.date() - timedelta(days=3), "COMPLETED",
                           {"spaghetti": 2, "champignons": 1, "joghurt": 3, "kaffee": 1}),
            self._delivery("demo-lieferung-1", now.date() - timedelta(days=10), "COMPLETED",
                           {"vollmilch": 2, "eier": 1, "mineralwasser": 2, "karotten": 1, "butter": 1}),
        ]
        self.deliveries_summary = deliveries
        self.delivery_details = {delivery["delivery_id"]: delivery for delivery in deliveries}
        self.delivery_slots_raw = {"delivery_slots": [
            {"slot_id": f"demo-slot-{number}", "window_start": _iso(day, hour), "window_end": _iso(day, hour + 1),
             "cut_off_time": _iso(day - timedelta(days=1), 22), "is_available": number != 3,
             "minimum_order_value": 4500}
            for number, (day, hour) in enumerate(
                ((evening + timedelta(days=ahead), hour) for ahead in (1, 2, 3) for hour in (10, 18)), start=1
            )
        ]}
        self.promo_page = {"type": "PAGE", "children": [
            node for picnic_id, (before, label) in OFFERS.items() for node in (
                {"type": "PML", "analytics": {"contexts": [
                    {"data": {"product_id": picnic_id}},
                    {"data": {"promotion_label": label, "strikethrough_price": before}},
                ]}},
                {"type": "SELLING_UNIT_TILE", "sellingUnit": self._selling_unit(picnic_id)},
            )
        ]}

    def _selling_unit(self, picnic_id: str) -> dict[str, Any]:
        product = self.products[picnic_id]
        return {"id": picnic_id, "name": product.name, "unit_quantity": product.unit,
                "display_price": product.cents, "image_id": picnic_id}

    def _line(self, picnic_id: str, count: int) -> dict[str, Any]:
        """A line of the cart or of an order."""
        product = self.products[picnic_id]
        return {"type": "ORDER_LINE", "id": f"line-{picnic_id}", "price": product.cents * count, "items": [{
            "type": "ORDER_ARTICLE", "id": picnic_id, "name": product.name, "unit_quantity": product.unit,
            "image_id": picnic_id, "price": product.cents,
            "decorators": [{"type": "QUANTITY", "quantity": count}],
        }]}

    def _delivery(self, delivery_id: str, day: date, status: str, items: dict[str, int]) -> dict[str, Any]:
        """Summary and detail in one: 18 to 19 h, there at 18:20 or expected about then."""
        lines = [self._line(picnic_id, count) for picnic_id, count in items.items()]
        around = {"start": _iso(day, 18, 20), "end": _iso(day, 18, 40)}
        return {
            "type": "DELIVERY", "delivery_id": delivery_id, "status": status,
            "creation_time": _iso(day - timedelta(days=1), 20),
            "slot": {"window_start": _iso(day, 18), "window_end": _iso(day, 19)},
            "delivery_time" if status == "COMPLETED" else "eta2": around,
            "orders": [{"type": "ORDER", "id": f"order-{delivery_id}", "items": lines,
                        "total_price": sum(line["price"] for line in lines)}],
        }

    async def search(self, query: str) -> list[dict[str, Any]]:
        """What the shop has under one of the words, filled up with made-up
        products of that name, so every query finds something."""
        words, wanted = query.lower().split(), query.strip()
        hits = [picnic_id for picnic_id, product in self.products.items()
                if not picnic_id.startswith("suche-") and any(word in product.name.lower() for word in words)]
        variants = ("", " Bio", " Familienpackung", " aus der Region", " Klassik", " extra fein")
        for number, variant in enumerate(variants):
            picnic_id = f"suche-{crc32(wanted.lower().encode()):08x}-{number}"
            self.products[picnic_id] = Product(
                f"{wanted[:1].upper()}{wanted[1:]}{variant}", ("500 g", "250 g", "1 kg")[number % 3], 129 + 70 * number
            )
            hits.append(picnic_id)
        hits.sort(key=lambda picnic_id: wanted.lower() not in self.products[picnic_id].name.lower())
        return [{"type": "CATEGORY", "items": [self._selling_unit(picnic_id) for picnic_id in hits]}]

    async def get_cart(self) -> dict[str, Any]:
        lines = [self._line(picnic_id, count) for picnic_id, count in self.cart_items.items()]
        return {"items": lines, "total_price": sum(line["price"] for line in lines),
                "selected_slot": {"slot_id": self.slot_id}, **self.delivery_slots_raw}

    async def get_article(self, article_id: str) -> dict[str, Any]:
        product = self.products[article_id]
        return {"id": article_id, "name": product.name, "unit_quantity": product.unit, "image_id": article_id,
                "description": f"{product.name} für den ganzen Haushalt. Kühl und trocken lagern."}

    async def set_delivery_slot(self, slot_id: str) -> dict[str, Any]:
        self.slot_id = slot_id
        return await self.get_cart()

    async def checkout_start(self, mts: int, resolve_key: str | None = None) -> dict[str, Any]:
        total = (await self.get_cart())["total_price"]
        self.cart_items.clear()
        return {"order_id": "200-000-0001", "total_price": total}


class DemoLoginSession:
    """Picnic's login with a code: takes every code but 000000."""

    async def start(self) -> picnic_login.LoginStatus:
        return "awaiting_2fa"

    async def send_code(self, channel: picnic_login.Channel) -> None:
        return None

    async def verify(self, code: str) -> None:
        if code == "000000":
            raise picnic_login.PicnicLoginInvalidCode("000000")


# --- Nobody to talk to ---


async def _unknown_barcode(barcode: str) -> dict[str, str | None]:
    from app.services.barcode import FALLBACK

    return dict(FALLBACK)


def install_fakes() -> Callable[[], None]:
    """Put the stand-ins into the app; the returned function takes them out again."""
    from app.routers import inventory as inventory_router
    from app.services import barcode
    from app.services.groomer import inventory as groomer_inventory
    from app.services.picnic import catalog

    replacements: list[tuple[Any, str, Any]] = [
        (picnic_client, "_client_singleton", DemoPicnicClient()),
        (picnic_login, "_session_singleton", DemoLoginSession()),
        # The two modules imported the function by name.
        (barcode, "lookup_barcode", _unknown_barcode),
        (inventory_router, "lookup_barcode", _unknown_barcode),
        (groomer_inventory, "lookup_barcode", _unknown_barcode),
        (catalog, "_IMAGE_BASE", PICTURES),
    ]
    originals = [(module, name, getattr(module, name)) for module, name, _ in replacements]
    for module, name, value in replacements:
        setattr(module, name, value)

    def restore() -> None:
        for module, name, value in originals:
            setattr(module, name, value)

    return restore


def require_fakes(database_url: str) -> None:
    """Exit unless the app would talk to the stand-ins and to the demo's database."""
    if not isinstance(picnic_client.get_picnic_client(), DemoPicnicClient):
        sys.exit("Demo nicht gestartet: Die App bekäme den echten Picnic-Zugang.")
    if get_settings().database_url != database_url:  # e.g. /data/options.json of a real add-on
        sys.exit("Demo nicht gestartet: Die App nimmt andere Einstellungen als die der Demo.")


def block_network() -> None:
    """From now on this process opens no connection, whichever library tries.

    Serving needs none. An audit hook cannot be removed, so this is for the
    demo's own process only. uvloop would bypass it, hence loop="asyncio".
    """
    outward = {"socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.sendto", "socket.sendmsg"}

    def refuse(event: str, args: tuple) -> None:
        if event in outward:
            raise ConnectionRefusedError(errno.ECONNREFUSED, CUT_OFF)

    sys.addaudithook(refuse)


#: Picnic's picture server, as the frontend has it built in, and the path below it.
PICTURE_SERVER = "https://storefront-prod.de.picnicinternational.com"
PICTURES = "/static/images"


def _picture(image_id: str) -> str:
    """A packet in a colour of its own, transparent around it like Picnic's pictures."""
    hue = crc32(image_id.encode()) % 360
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
        f'<rect x="24" y="8" width="52" height="84" rx="7" fill="hsl({hue} 55% 48%)"/>'
        f'<rect x="24" y="34" width="52" height="30" fill="hsl({hue} 60% 86%)"/>'
        f'<circle cx="50" cy="49" r="9" fill="hsl({hue} 55% 38%)"/></svg>'
    )


async def local_pictures(request: Request, call_next) -> Response:
    """Middleware that keeps the browser at home too: takes Picnic's picture
    server out of the scripts, so the pictures are asked for here, and draws them."""
    path = request.url.path
    if path.startswith(f"{PICTURES}/"):
        return Response(_picture(path.split("/")[3]), media_type="image/svg+xml")
    response = await call_next(request)
    if not path.endswith(".js"):
        return response
    script = b"".join([part async for part in response.body_iterator])
    return Response(script.replace(PICTURE_SERVER.encode(), b""),
                    status_code=response.status_code, media_type=response.headers.get("content-type"))


# --- Sample data: the household ---


class Article(NamedTuple):
    name: str
    quantity: int
    category: str
    location: str | None
    product: str | None = None        # the Picnic product it is, or counts as
    expires_in: int | None = None     # days
    pinned: bool = False
    own: bool = False                 # made by the household: no EAN, stays at 0
    equivalent: bool = False          # from another shop; the groomer said it counts as `product`


FRIDGE, CUPBOARD, FREEZER = "Kühlschrank", "Vorratsschrank", "Gefriertruhe"
LONG_NAME = "Knuspermüsli mit Dinkelflocken, gerösteten Haselnüssen, Honig und Apfelstückchen"
UNKNOWN = "Unbekanntes Produkt"

INVENTORY = (
    Article("Vollmilch 3,5 %", 2, "Milchprodukte & Eier", FRIDGE, "vollmilch", expires_in=6),
    Article("Butter", 1, "Milchprodukte & Eier", FRIDGE, "butter"),
    Article("Eier Freiland", 1, "Milchprodukte & Eier", FRIDGE, "eier", expires_in=11),
    Article("Naturjoghurt", 3, "Milchprodukte & Eier", FRIDGE, "joghurt", expires_in=1),
    Article("Feta", 1, "Käse", FRIDGE, "feta", expires_in=24),
    Article("Gouda gerieben", 2, "Käse", FRIDGE, "gouda"),
    Article("Parmesan", 1, "Käse", FRIDGE, "parmesan"),
    Article("Räuchertofu", 2, "Fleischersatz", FRIDGE, "raeuchertofu", expires_in=3),
    Article("Rinderhack", 1, "Fleisch & Fisch", FREEZER, "hackfleisch"),
    Article("Lachsfilets", 2, "Tiefkühl", FREEZER, "lachs"),
    Article("Blattspinat", 1, "Tiefkühl", FREEZER, "spinat"),
    Article("Erbsen", 2, "Tiefkühl", FREEZER, "erbsen"),
    Article("Vanilleeis", 1, "Tiefkühl", FREEZER, "vanilleeis"),
    Article("Möhren vom Discounter", 1, "Obst & Gemüse", FRIDGE, "karotten", equivalent=True),
    Article("Zwiebeln", 1, "Obst & Gemüse", CUPBOARD, "zwiebeln"),
    Article("Kartoffeln festkochend", 1, "Obst & Gemüse", CUPBOARD, "kartoffeln"),
    Article("Äpfel vom Markt", 0, "Obst & Gemüse", CUPBOARD, own=True),
    Article("Brot vom Bäcker", 0, "Brot & Backwaren", CUPBOARD, own=True),
    Article("Knäckebrot Roggen", 2, "Brot & Backwaren", CUPBOARD),
    Article("Spaghetti", 5, "Nudeln, Reis & Getreide", CUPBOARD, "spaghetti", pinned=True),
    Article("Basmatireis", 2, "Nudeln, Reis & Getreide", CUPBOARD, "basmatireis"),
    Article("Rote Linsen", 2, "Nudeln, Reis & Getreide", CUPBOARD, "linsen"),
    Article("Passierte Tomaten", 4, "Konserven & Fertiggerichte", CUPBOARD, "tomaten-passiert"),
    Article("Kokosmilch", 2, "Konserven & Fertiggerichte", CUPBOARD, "kokosmilch"),
    Article("Kichererbsen aus dem Glas", 3, "Konserven & Fertiggerichte", CUPBOARD),
    Article("Gemüsebrühe", 1, "Saucen & Gewürze", CUPBOARD, "gemuesebruehe"),
    Article("Currypulver", 1, "Saucen & Gewürze", CUPBOARD),
    Article("Olivenöl", 1, "Saucen & Gewürze", CUPBOARD, "olivenoel"),
    Article("Weizenmehl", 2, "Backzutaten", CUPBOARD, "mehl"),
    Article("Zartbitterschokolade", 3, "Süßes & Snacks", CUPBOARD, "schokolade"),
    Article(LONG_NAME, 1, "Frühstück & Aufstriche", CUPBOARD),
    Article("Erdnussbutter", 1, "Frühstück & Aufstriche", CUPBOARD, "erdnussbutter"),
    Article("Haferdrink Barista", 0, "Getränke", CUPBOARD, "haferdrink", pinned=True),
    Article("Kaffeebohnen", 2, "Getränke", CUPBOARD, "kaffee"),
    Article("Mineralwasser Medium", 6, "Getränke", CUPBOARD, "mineralwasser"),
    Article("Rotwein Montepulciano", 2, "Alkohol", CUPBOARD),
    Article("Nassfutter Huhn", 14, "Tierbedarf", CUPBOARD),
    Article("Spülmaschinentabs", 1, "Haushalt & Drogerie", CUPBOARD, "spuelmaschinentabs"),
    Article(UNKNOWN, 1, "Unbekannt", None),
    Article(UNKNOWN, 2, "Unbekannt", FRIDGE),
)

#: Restock rules by article: minimum and target. The Haferdrink is below its
#: minimum, and what is missing is in the cart already, so the scheduled
#: reconcile has nothing to add.
RULES = {"Haferdrink Barista": (2, 6), "Spaghetti": (2, 4)}


def _barcode(article: Article) -> str:
    number = INVENTORY.index(article) + 1
    # EANs starting with 2 belong to the shops themselves: never a real product.
    return f"EIGEN-DEMO{number:04d}" if article.own else f"2{number:012d}"


def _article(name: str) -> Article:
    return next(article for article in INVENTORY if article.name == name)


PERSONS = {
    "Alex": "Vegetarisch, keine Pilze. Mag es scharf.",
    "Kim": "Isst alles, unter der Woche gern schnell und leicht. Keine Rosinen.",
}


class Ingredient(NamedTuple):
    name: str
    amount: str
    product: str | None
    packs: float = 1.0
    state: str = "auto"      # DishIngredient.link_state


def _staple(name: str, amount: str = "") -> Ingredient:
    return Ingredient(name, amount, None, state="staple")


DISHES: dict[str, tuple[int, str, str, tuple[Ingredient, ...]]] = {
    "Spaghetti Bolognese": (4, "Der Klassiker, lange geschmort.", (
        "1. Zwiebeln und Karotten fein würfeln und in Olivenöl anschwitzen.\n"
        "2. Hackfleisch dazugeben und kräftig anbraten.\n"
        "3. Mit passierten Tomaten auffüllen und **mindestens 45 Minuten** leise köcheln lassen.\n"
        "4. Spaghetti kochen, mit Parmesan servieren."
    ), (
        Ingredient("Spaghetti", "500 g", "spaghetti"),
        Ingredient("Rinderhackfleisch", "500 g", "hackfleisch", state="manual"),
        Ingredient("Passierte Tomaten", "500 g", "tomaten-passiert"),
        Ingredient("Zwiebeln", "2 Stück", "zwiebeln", 0.2),
        Ingredient("Karotten", "2 Stück", "karotten", 0.25, "unsure"),
        Ingredient("Parmesan", "50 g", "parmesan", 0.25),
        _staple("Olivenöl", "2 EL"), _staple("Salz und Pfeffer"),
    )),
    "Rotes Linsen-Dal": (3, "Cremig, in einer halben Stunde fertig.", (
        "Linsen mit Brühe und Currypulver 15 Minuten kochen, Kokosmilch und Spinat unterrühren, "
        "mit Zitronensaft abschmecken. Dazu Reis."
    ), (
        Ingredient("Rote Linsen", "250 g", "linsen", 0.5),
        Ingredient("Kokosmilch", "1 Dose", "kokosmilch"),
        Ingredient("Blattspinat", "200 g", "spinat", 0.45),
        Ingredient("Basmatireis", "250 g", "basmatireis", 0.25),
        Ingredient("Zitronen", "1/2", "zitronen", 0.13),
        Ingredient("Ingwer", "1 Stück, daumengroß", None, state="none"),
        Ingredient("Koriander", "1/2 Bund", None, state="new"),
        _staple("Currypulver", "1 EL"),
    )),
    "Ofengemüse mit Feta": (2, "Ein Blech, wenig Abwasch.", (
        "Gemüse in Stücke schneiden, mit Öl und Rosmarin mischen, 35 Minuten bei 200 °C backen. "
        "Nach 20 Minuten den Feta dazubröseln."
    ), (
        Ingredient("Paprika", "1 Stück", "paprika", 0.35),
        Ingredient("Zucchini", "1 Stück", "zucchini", 0.5, "unsure"),
        Ingredient("Kartoffeln", "400 g", "kartoffeln", 0.2),
        Ingredient("Feta", "200 g", "feta", state="manual"),
        Ingredient("Rosmarin", "2 Zweige", None, state="new"),
        _staple("Olivenöl", "3 EL"),
    )),
    "Große Gemüse-Lasagne mit Béchamel und dreierlei Käse": (
        8, "Für Gäste oder zum Einfrieren. Braucht zwei Stunden, lohnt sich aber.", (
            "1. Gemüse würfeln und in Portionen anbraten.\n"
            "2. Mit Tomaten, Kräutern und Brühe eine halbe Stunde einkochen.\n"
            "3. Butter und Mehl anschwitzen, Milch einrühren, mit Muskat würzen.\n"
            "4. Abwechselnd mit Lasagneplatten schichten, mit Käse abschließen.\n"
            "5. 45 Minuten bei 180 °C backen und 10 Minuten ruhen lassen."
        ), (
            Ingredient("Lasagneplatten", "500 g", "lasagneplatten"),
            Ingredient("Auberginen", "2 Stück", "aubergine", 2),
            Ingredient("Zucchini", "2 Stück", "zucchini", 1, "unsure"),
            Ingredient("Paprika", "3 Stück", "paprika"),
            Ingredient("Champignons", "250 g", "champignons"),
            Ingredient("Karotten", "3 Stück", "karotten", 0.35, "unsure"),
            Ingredient("Zwiebeln", "3 Stück", "zwiebeln", 0.3),
            Ingredient("Knoblauch", "4 Zehen", "knoblauch", 0.15),
            Ingredient("Gehackte Tomaten", "2 Dosen", "tomaten-gehackt", 2),
            Ingredient("Passierte Tomaten", "500 g", "tomaten-passiert"),
            Ingredient("Butter", "60 g", "butter", 0.25),
            Ingredient("Weizenmehl", "60 g", "mehl", 0.06),
            Ingredient("Milch", "1 l", "vollmilch", state="manual"),
            Ingredient("Mozzarella", "2 Kugeln", "mozzarella", 2),
            Ingredient("Gouda, gerieben", "150 g", "gouda", 0.6),
            Ingredient("Parmesan", "80 g", "parmesan", 0.4),
            Ingredient("Basilikum", "1 Topf", None, state="new"),
            Ingredient("Getrocknete Tomaten in Öl, abgetropft", "1 kleines Glas", None, state="new"),
            _staple("Muskatnuss, frisch gerieben"), _staple("Salz und Pfeffer"),
        ),
    ),
    "Kartoffelsuppe": (4, "", "Alles würfeln, 25 Minuten in Brühe kochen, pürieren, Sahne unterrühren.", (
        Ingredient("Kartoffeln", "1 kg", "kartoffeln", 0.5),
        Ingredient("Karotten", "3 Stück", "karotten", 0.35, "unsure"),
        Ingredient("Zwiebeln", "1 Stück", "zwiebeln", 0.1),
        Ingredient("Sahne", "1 Becher", "sahne"),
        Ingredient("Gemüsebrühe", "1 l", "gemuesebruehe", 0.1),
    )),
    "Pfannkuchen": (2, "Süß oder herzhaft.", "Teig verrühren, 20 Minuten quellen lassen, dünn ausbacken.", (
        Ingredient("Eier", "3 Stück", "eier", 0.3),
        Ingredient("Milch", "375 ml", "vollmilch", 0.4),
        Ingredient("Weizenmehl", "200 g", "mehl", 0.2),
        _staple("Sonnenblumenöl"),
    )),
    "Overnight Oats mit Apfel": (1, "Am Abend vorher ansetzen.", "", (
        Ingredient("Haferflocken", "60 g", "haferflocken", 0.12),
        Ingredient("Haferdrink", "150 ml", "haferdrink", 0.15, "manual"),
        Ingredient("Äpfel", "1 Stück", "aepfel", 0.15),
        Ingredient("Chiasamen", "1 EL", None, state="new"),
    )),
    "Lachs mit Spinat und Kartoffeln": (2, "", "Kartoffeln kochen, Spinat dünsten, Lachs 6 Minuten braten.", (
        Ingredient("Lachsfilet", "2 Stück", "lachs", state="manual"),
        Ingredient("Blattspinat", "300 g", "spinat", 0.67),
        Ingredient("Kartoffeln", "500 g", "kartoffeln", 0.25),
        Ingredient("Zitronen", "1/2", "zitronen", 0.13),
    )),
}
LASAGNE = "Große Gemüse-Lasagne mit Béchamel und dreierlei Käse"


class Meal(NamedTuple):
    week: int           # 0 this week, 1 the next
    weekday: int        # 0 Monday
    slot: str
    title: str          # a dish of DISHES, or free text
    persons: tuple[str, ...] = tuple(PERSONS)
    note: str = ""
    proposed: bool = False


#: The dinners give way to the full meal on the day the demo is started, so
#: proposals and free text are at other meals.
PLAN = (
    Meal(0, 0, "frueh", "Overnight Oats mit Apfel", ("Kim",)),
    Meal(0, 0, "abend", "Kartoffelsuppe"),
    Meal(0, 1, "abend", "Rotes Linsen-Dal"),
    Meal(0, 2, "frueh", "Overnight Oats mit Apfel"),
    Meal(0, 2, "mittag", "Reste vom Vortag", ("Alex",), "steht in der blauen Dose"),
    Meal(0, 2, "abend", "Spaghetti Bolognese"),
    Meal(0, 3, "abend", "Ofengemüse mit Feta"),
    Meal(0, 4, "abend", "Lachs mit Spinat und Kartoffeln", ("Kim",)),
    Meal(0, 4, "abend", "Rotes Linsen-Dal", ("Alex",)),
    Meal(0, 5, "mittag", "Pfannkuchen", proposed=True),
    Meal(0, 5, "abend", "Kartoffelsuppe"),
    Meal(0, 6, "frueh", "Pfannkuchen"),
    Meal(0, 6, "abend", LASAGNE, note="Gäste zum Essen, eine Form einfrieren"),
    Meal(1, 0, "abend", "Rotes Linsen-Dal"),
    Meal(1, 1, "frueh", "Overnight Oats mit Apfel", ("Kim",)),
    Meal(1, 1, "abend", "Spaghetti Bolognese"),
    Meal(1, 2, "abend", "Ofengemüse mit Feta"),
    Meal(1, 3, "mittag", "Kartoffelsuppe", proposed=True),
    Meal(1, 3, "abend", "Lachs mit Spinat und Kartoffeln"),
    Meal(1, 4, "abend", "Pfannkuchen"),
    Meal(1, 5, "mittag", "Essen bei Freunden"),
    Meal(1, 5, "abend", "Kartoffelsuppe"),
    Meal(1, 6, "abend", LASAGNE),
)
#: The day the demo is started, on top of PLAN: six entries at dinner.
TODAY = (
    ("frueh", "Overnight Oats mit Apfel", ("Kim",)),
    ("mittag", "Kartoffelsuppe", ("Alex", "Kim")),
    ("abend", "Spaghetti Bolognese", ("Kim",)),
    ("abend", "Ofengemüse mit Feta", ("Alex",)),
    ("abend", LASAGNE, ("Alex", "Kim")),
    ("abend", "Kartoffelsuppe", ("Alex", "Kim")),
    ("abend", "Rotes Linsen-Dal", ("Alex",)),
    ("abend", "Pfannkuchen", ("Alex", "Kim")),
)

CAT_FOODS = (("Nassfutter", "Beutel", "[0.5, 1, 2]"), ("Trockenfutter", "g", "[20, 40]"),
             ("Leckerli", "Stück", "[1, 2, 3]"))
#: Hours ago, food, amount.
FEEDINGS = ((0.7, 0, 1), (5, 2, 2), (11.5, 0, 0.5), (12, 1, 40), (22, 0, 1), (25, 2, 3), (30, 0, 1),
            (36, 1, 20), (36.2, 0, 0.5), (46, 0, 1))


def _history(article: Article, now: datetime) -> list[dict[str, Any]]:
    """Four weeks of using up and buying again, told backwards from the present quantity."""
    chance = random.Random(article.name)
    pace = chance.uniform(20, 90)  # hours between two entries
    minimum, target = RULES.get(article.name, (0, 0))
    entries: list[dict[str, Any]] = []
    after, moment = article.quantity, now - timedelta(hours=chance.uniform(0.2, pace))

    def note(action: str, details: str, before: int | None, seconds: int = 0) -> None:
        entries.append({"barcode": _barcode(article), "name": article.name, "action": action,
                        "details": details, "quantity_before": before, "quantity_after": after,
                        "timestamp": moment + timedelta(seconds=seconds)})

    while now - moment < timedelta(days=28):
        if after >= 5:
            note("scan-in", f"qty → {after}", after - 4)
            after -= 4
        else:
            if after == minimum - 1:
                note("restock_auto", f"qty→{after}, cart delta={target - after}", None, seconds=1)
            note("scan-out", f"quantity: {after + 1} → {after}" if after else "removed last item", after + 1)
            after += 1
        moment -= timedelta(hours=pace * chance.uniform(0.4, 1.6))
    return entries


def _groomed(now: datetime) -> list[dict[str, Any]]:
    """The groomer's log, with what undo and accept need to work on the rows above."""
    jar, muesli = _article("Kichererbsen aus dem Glas"), _article(LONG_NAME)
    sorted_in = {_barcode(article): article.category for article in INVENTORY[:12]}
    rows = [
        (1, "ingredient_link", "zutat:kokosmilch", "„Kokosmilch“ → Kokosmilch (400 ml), 1 Packung",
         "Gleiches Produkt, eine Dose entspricht einer Packung.", {"key": "kokosmilch", "picnic_id": None},
         {"key": "kokosmilch", "picnic_id": "kokosmilch", "picnic_name": "Kokosmilch", "packs": {"1 Dose": 1}},
         "applied", False),
        (1, "ingredient_link", "zutat:karotten", "„Karotten“ → Karotten (1 kg), 0,25 / 0,35 Packungen",
         "Stückzahl geschätzt: Eine Karotte wiegt etwa 120 g.", {"key": "karotten", "picnic_id": None},
         {"key": "karotten", "picnic_id": "karotten", "picnic_name": "Karotten",
          "packs": {"2 Stück": 0.25, "3 Stück": 0.35}}, "applied", True),
        (1, "equivalent", f"ean:{_barcode(jar)}",
         f"„{jar.name}“ gilt als Picnic „Kichererbsen 400 g“",
         "Glas statt Dose, sonst dasselbe Produkt.", {"picnic_id": None, "had_row": True},
         {"picnic_id": "kichererbsen", "picnic_name": "Kichererbsen"}, "suggested", True),
        (1, "inventory_name", f"inventory:{_barcode(muesli)}",
         f"„{muesli.name}“ umbenennen in „Knuspermüsli Haselnuss-Apfel“", "", {"name": muesli.name},
         {"name": "Knuspermüsli Haselnuss-Apfel"}, "suggested", True),
        (31, "inventory_categories", "run:demo0001", f"{len(sorted_in)} Artikel in Kategorien einsortiert", "",
         dict.fromkeys(sorted_in, "en:plant-based-foods-and-beverages"), sorted_in, "applied", False),
        (31, "ingredient_link", "zutat:ingwer", "„Ingwer“ → Ingwerpulver (40 g), 0,25 Packungen",
         "Frischer Ingwer war nicht zu finden.", {"key": "ingwer", "picnic_id": None},
         {"key": "ingwer", "picnic_id": "ingwerpulver", "picnic_name": "Ingwerpulver", "packs": {}},
         "undone", False),
    ]
    return [
        {"created_at": now - timedelta(hours=hours, seconds=place), "kind": kind, "target": target,
         "summary": summary, "reason": reason, "before": before, "after": after, "status": status,
         "unsure": unsure, "run_id": f"demo{1 if hours > 24 else 2:04d}"}
        for place, (hours, kind, target, summary, reason, before, after, status, unsure) in enumerate(rows)
    ]


async def seed(session: AsyncSession) -> None:
    """Fill an empty database with the household above, dated around today, and commit."""
    from app.models import (
        CatFeeding,
        CatFood,
        Dish,
        DishIngredient,
        GroomLog,
        InventoryItem,
        InventoryLog,
        MealPlanEntry,
        Person,
        PicnicDeliveryImport,
        PicnicEanLink,
        PicnicProduct,
        StorageLocation,
        TrackedProduct,
    )

    today, now = local_today(), _utcnow()
    monday = today - timedelta(days=today.weekday())

    # Inventory, with every barcode's Picnic product settled: nothing to look up.
    locations = {name: StorageLocation(name=name) for name in (FRIDGE, CUPBOARD, FREEZER)}
    session.add_all(locations.values())
    eans: dict[str, str] = {}
    for place, article in enumerate(INVENTORY):
        barcode = _barcode(article)
        session.add(InventoryItem(
            barcode=barcode, name=article.name, quantity=article.quantity, category=article.category,
            storage_location=locations.get(article.location),
            image_url=f"{PICTURES}/{article.product}/small.png" if article.product else None,
            include_in_sheet=article.own, is_pinned=article.pinned,
            expiration_date=None if article.expires_in is None else today + timedelta(days=article.expires_in),
            added_date=now - timedelta(days=28 + place), groomed_at=None if article.name == UNKNOWN else now,
        ))
        if article.name != UNKNOWN:
            session.add_all(InventoryLog(**entry) for entry in _history(article, now))
        if not article.own:
            session.add(PicnicEanLink(
                ean=barcode, picnic_id=article.product, checked_at=now,
                source="equivalent" if article.equivalent else "gtin", equivalent_checked_at=now,
            ))
        if article.product and not article.equivalent:
            eans[article.product] = barcode
    session.add_all(
        PicnicProduct(picnic_id=picnic_id, ean=eans.get(picnic_id), name=product.name,
                      unit_quantity=product.unit, image_id=picnic_id, last_price_cents=product.cents)
        for picnic_id, product in PRODUCTS.items()
    )
    for name, (minimum, target) in RULES.items():
        article = _article(name)
        session.add(TrackedProduct(barcode=_barcode(article), picnic_id=article.product, name=name,
                                   min_quantity=minimum, target_quantity=target))
    session.add(PicnicDeliveryImport(delivery_id="demo-lieferung-1", item_count=5))

    # Dishes and two weeks of plan
    persons = {name: Person(name=name, preferences=text) for name, text in PERSONS.items()}
    session.add_all(persons.values())
    dishes = {
        name: Dish(name=name, servings=servings, description=description, instructions=instructions, ingredients=[
            DishIngredient(
                position=position, name=row.name, amount=row.amount, staple=row.state == "staple",
                picnic_id=row.product, picnic_name=PRODUCTS[row.product].name if row.product else None,
                packs=row.packs, link_state="none" if row.state == "staple" else row.state,
            ) for position, row in enumerate(ingredients)
        ]) for name, (servings, description, instructions, ingredients) in DISHES.items()
    }
    session.add_all(dishes.values())
    dinner = (today, "abend")
    meals = [(monday + timedelta(days=7 * meal.week + meal.weekday), meal) for meal in PLAN]
    meals = [(day, meal) for day, meal in meals if (day, meal.slot) != dinner]
    meals += [(today, Meal(0, today.weekday(), slot, title, who)) for slot, title, who in TODAY]
    taken: dict[tuple[date, str], int] = {}
    for day, meal in meals:
        position = taken[day, meal.slot] = taken.get((day, meal.slot), -1) + 1
        session.add(MealPlanEntry(
            day=day, slot=meal.slot, position=position, dish=dishes.get(meal.title), title=meal.title,
            note=meal.note, proposed=meal.proposed, groomed_at=now,
            persons=[persons[name] for name in meal.persons],
        ))

    # Cats and the groomer
    session.add_all(CatFood(name=name, unit=unit, amounts=amounts) for name, unit, amounts in CAT_FOODS)
    for hours, food, amount in FEEDINGS:
        name, unit, _ = CAT_FOODS[food]
        session.add(CatFeeding(food=name, unit=unit, amount=amount, fed_at=now - timedelta(hours=hours)))
    session.add_all(GroomLog(**row) for row in _groomed(now))
    await session.commit()


# --- Start ---


def prepare_environment(db: Path) -> None:
    """Set the app's settings to the demo's; before anything imports app.database."""
    prefixes = ("ANTHROPIC_", "OPENAI_", "PICNIC_", "ASS3_", "SCANNER_")
    for name in [name for name in os.environ if name.upper().startswith(prefixes)]:
        del os.environ[name]
    nowhere = Path(tempfile.gettempdir()) / "inventar-demo"  # nothing creates it
    os.environ.update({
        "DATABASE_URL": _database_url(db),
        "ENVIRONMENT": "demo",  # "development" prints every SQL statement
        "PICNIC_MAIL": "demo@example.invalid",
        "PICNIC_PASSWORD": "demo",
        "PICNIC_TOKEN_PATH": str(nowhere / "picnic_token.json"),
        "GROOMER_ENABLED": "false",
        "ASS3_URL": "",
        "ASS3_TOKEN": "",
        "SCANNER_TOKEN": "",
        "OPENAI_API_KEY": "",
        "ANTHROPIC_API_KEY": "",
        # Without a key the Claude SDK takes the login of `ant auth login` from here.
        "HOME": str(nowhere),
    })
    Settings.model_config["env_file"] = None
    get_settings.cache_clear()


def _database_url(db: Path) -> str:
    return f"sqlite+aiosqlite:///{db}"


def remove_old_database(db: Path) -> None:
    """Every start is a fresh one; a file that is not a demo's is never touched."""
    if db.exists() and not db.name.startswith("demo"):
        sys.exit(f"Demo nicht gestartet: {db} gibt es schon, und der Name beginnt nicht mit „demo“.")
    db.unlink(missing_ok=True)


async def _create_database() -> None:
    import app.models  # noqa: F401 - registers the tables
    from app.database import Base, async_session, engine

    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with async_session() as session:
        await seed(session)
    await engine.dispose()  # its connections belong to this event loop, not to the server's


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m dev.demo", description="Die App mit Beispieldaten, ohne Netz.")
    parser.add_argument("--port", type=int, default=8771)
    parser.add_argument("--db", type=Path, default=Path("demo.db"), help="wird bei jedem Start neu angelegt")
    args = parser.parse_args()
    db = args.db.resolve()

    prepare_environment(db)
    block_network()
    install_fakes()
    require_fakes(_database_url(db))

    import uvicorn

    from app.main import FRONTEND_DIR, app

    app.middleware("http")(local_pictures)
    config = uvicorn.Config(app, host="127.0.0.1", port=args.port, loop="asyncio", log_level="warning")
    listening = config.bind_socket()  # first: a second start must not take the first one's database
    remove_old_database(db)
    asyncio.run(_create_database())
    if not (FRONTEND_DIR / "index.html").is_file():
        print("Das Frontend ist nicht gebaut (npm run build): Es gibt nur die API.")
    print(f"Demo: http://127.0.0.1:{args.port}/ mit {db}, Ende mit Strg+C", flush=True)
    uvicorn.Server(config).run(sockets=[listening])


if __name__ == "__main__":
    main()
