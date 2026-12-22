"""The v_* views: the only part of the database the assistant's SQL tool may read.

Each view picks the columns that help answer household questions and leaves
out the rest (chat history, the assistant's own conversations, Alembic's
bookkeeping). The SQL runs unchanged on SQLite (tests, development) and
Postgres. Times are passed through as stored, never converted: the column
name (…_utc, …_local) or the description says the zone.

The views are created with the tables: importing this module registers them
on Base.metadata (after create_all, before drop_all). Migration 016 holds a
frozen copy of the same SQL for the production database.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import DDL, event

from app.database import Base


@dataclass(frozen=True)
class View:
    name: str
    sql: str
    #: German, for the system prompt: what a row is, every column, zones, joins.
    doc: str
    #: Columns whose distinct values describe_schema shows (categories, actions, …).
    enum_columns: tuple[str, ...] = ()
    #: Columns whose earliest and latest value describe_schema shows.
    date_columns: tuple[str, ...] = ()


VIEWS: tuple[View, ...] = (
    View(
        "v_inventory",
        """
        SELECT i.barcode, i.name, i.quantity, i.category, s.name AS location,
               i.expiration_date, i.added_date AS added_at, i.updated_date AS updated_at,
               i.is_pinned AS pinned
        FROM inventory i
        LEFT JOIN storage_locations s ON s.id = i.storage_location_id
        """,
        "Der Bestand, eine Zeile je Artikel. barcode (EAN oder eigener Code, eindeutig), "
        "name, quantity (Anzahl Packungen; mit 0 bleiben nur Artikel mit Nachkauf-Regel oder "
        "eigenem Code stehen, andere verschwinden), category, location (Lagerort, leer = ohne Ort), "
        "expiration_date (im Haushalt immer leer: es werden keine Ablaufdaten geführt), "
        "added_at (angelegt, Ortszeit), updated_at (zuletzt geändert, Ortszeit), "
        "pinned (auf der Übersicht angeheftet).",
        enum_columns=("category", "location"),
        date_columns=("added_at", "updated_at"),
    ),
    View(
        "v_inventory_log",
        """
        SELECT id, barcode, action, name, quantity_before, quantity_after, details,
               "timestamp" AS logged_at_local
        FROM inventory_log
        """,
        "Protokoll jeder Bestandsänderung. id, barcode (wie v_inventory.barcode; der Artikel "
        "kann inzwischen fehlen), action (z. B. scan-in und add = gekauft/eingeräumt, "
        "scan-out und remove = verbraucht, update = Menge oder Name geändert, delete = die "
        "letzte Packung herausgenommen oder den Artikel gelöscht, "
        "restock_auto = Nachkauf in den Picnic-Korb gelegt), name, quantity_before, "
        "quantity_after (Packungen vorher/nachher, bei alten Einträgen leer), details "
        "(Freitext), logged_at_local (Ortszeit).",
        enum_columns=("action",),
        date_columns=("logged_at_local",),
    ),
    View(
        "v_storage_locations",
        "SELECT id, name FROM storage_locations",
        "Die Lagerorte. id, name (so steht er in v_inventory.location).",
        enum_columns=("name",),
    ),
    View(
        "v_persons",
        "SELECT id, name, preferences FROM persons",
        "Die Personen des Haushalts. id, name, preferences (Vorlieben und Unverträglichkeiten, "
        "Freitext).",
    ),
    View(
        "v_picnic_products",
        """
        SELECT picnic_id, ean, name, unit_quantity, last_price_cents, last_seen
        FROM picnic_products
        """,
        "Picnic-Produkte, die die App schon gesehen hat (Zwischenspeicher, nicht der ganze "
        "Katalog). picnic_id, ean (eine der EANs, oft leer; nennt v_product_links für einen "
        "Barcode ein anderes Produkt, gilt das), name, unit_quantity (Packungsgröße als "
        "Text, z. B. „1 l“), last_price_cents (zuletzt gesehener Preis in Cent; 99999 = "
        "nicht lieferbar), last_seen (zuletzt gesehen, ungefähre Zeit).",
        date_columns=("last_seen",),
    ),
    View(
        "v_product_links",
        "SELECT ean, picnic_id, source FROM picnic_ean_links",
        "Welches Picnic-Produkt zu einem gescannten Barcode gehört: v_inventory.barcode = "
        "ean, picnic_id wie v_picnic_products.picnic_id (leer = Picnic kennt die EAN nicht). "
        "source: gtin (von Picnic), paired (von einem Menschen zugeordnet) oder equivalent "
        "(vom Pfleger als gleichwertig gewählt).",
        enum_columns=("source",),
    ),
    View(
        "v_restock_rules",
        """
        SELECT barcode, picnic_id, name, min_quantity, target_quantity, updated_at
        FROM tracked_products
        """,
        "Nachkauf-Regeln: fällt der Bestand eines Artikels unter min_quantity, füllt die App "
        "den Picnic-Korb bis target_quantity auf. barcode (wie v_inventory.barcode), "
        "picnic_id, name, min_quantity, target_quantity (Packungen), updated_at (Ortszeit).",
        date_columns=("updated_at",),
    ),
    View(
        "v_deliveries",
        """
        SELECT d.delivery_id, d.status, d.delivered_at AS delivered_at_utc,
               d.total_price_cents,
               (SELECT COUNT(*) FROM picnic_delivery_lines l
                WHERE l.delivery_id = d.delivery_id) AS line_count,
               EXISTS (SELECT 1 FROM picnic_delivery_imports m
                       WHERE m.delivery_id = d.delivery_id) AS imported
        FROM picnic_deliveries d
        """,
        "Archiv abgeschlossener Picnic-Lieferungen, nicht vollständig: get_delivery_history "
        "holt ältere nach. delivery_id, status, delivered_at_utc (Ankunft der Lieferung, UTC), "
        "total_price_cents (Summe in Cent), line_count (Zahl der Zeilen in v_delivery_lines), "
        "imported (in den Bestand übernommen).",
        enum_columns=("status",),
        date_columns=("delivered_at_utc",),
    ),
    View(
        "v_delivery_lines",
        """
        SELECT delivery_id, position, picnic_id, name, unit_quantity, quantity, price_cents,
               line_total_cents
        FROM picnic_delivery_lines
        """,
        "Die Produkte einer archivierten Lieferung (delivery_id wie v_deliveries.delivery_id). "
        "position (Reihenfolge), picnic_id, name, unit_quantity (Packungsgröße), quantity "
        "(Packungen), price_cents (regulärer Stückpreis in Cent), line_total_cents (Zeilensumme in "
        "Cent, Rabatt abgezogen).",
    ),
    View(
        "v_cat_foods",
        "SELECT id, name, unit, amounts FROM cat_foods",
        "Katzenfutter-Sorten. id, name, unit (Einheit der Menge, z. B. Beutel), amounts "
        "(JSON-Liste der Mengen, die als Knöpfe angeboten werden).",
    ),
    View(
        "v_cat_feedings",
        "SELECT id, food, amount, unit, fed_at AS fed_at_utc FROM cat_feedings",
        "Jede Fütterung der Katzen. id, food (Name der Sorte, wie v_cat_foods.name), amount, "
        "unit, fed_at_utc (UTC).",
        enum_columns=("food", "unit"),
        date_columns=("fed_at_utc",),
    ),
    View(
        "v_dishes",
        "SELECT id, name, description, instructions, servings, draft FROM dishes",
        "Gespeicherte Gerichte. id, name, description, instructions (Zubereitung), servings "
        "(Portionen eines Durchgangs; Zutatenmengen gelten dafür), draft (Entwurf des "
        "Planers, noch nicht angenommen).",
    ),
    View(
        "v_dish_ingredients",
        """
        SELECT dish_id, position, name, amount, staple, picnic_id, picnic_name, packs,
               link_state
        FROM dish_ingredients
        """,
        "Zutaten der Gerichte (dish_id wie v_dishes.id). position (Reihenfolge), name, "
        "amount (Menge für die Küche, Freitext), staple (Vorrat wie Salz oder Öl, nie auf der "
        "Einkaufsliste), picnic_id, picnic_name (verknüpftes Picnic-Produkt), packs (Packungen "
        "je Durchgang), link_state (new = noch offen, auto = vom Pfleger, unsure = Pfleger "
        "unsicher, manual = von Hand, none = kein Produkt gewünscht).",
        enum_columns=("link_state",),
    ),
    View(
        "v_meal_plan",
        """
        SELECT id, day, slot, position, dish_id, title, note, servings, proposed
        FROM meal_plan_entries
        """,
        "Der Wochenplan, ein Eintrag je Gericht und Mahlzeit. id, day (Datum), slot (frueh, "
        "mittag oder abend), position (Reihenfolge in der Mahlzeit), dish_id (wie v_dishes.id, "
        "leer bei Resten oder Auswärtsessen), title, note, servings (Portionen, leer = eine je "
        "Person), proposed (Vorschlag des Planers, noch nicht angenommen).",
        enum_columns=("slot",),
        date_columns=("day",),
    ),
    View(
        "v_meal_plan_persons",
        "SELECT entry_id, person_id FROM meal_plan_entry_persons",
        "Wer bei einem Eintrag des Wochenplans mitisst: entry_id (wie v_meal_plan.id), "
        "person_id (wie v_persons.id).",
    ),
    View(
        "v_groom_log",
        """
        SELECT id, created_at, kind, target, summary, reason, status, unsure
        FROM groom_log
        """,
        "Was der Pfleger (räumt die Daten im Hintergrund auf) geändert oder vorgeschlagen hat. "
        "id, created_at (UTC), kind (Art der Aufgabe), target (was geändert wurde, z. B. "
        "ean:<barcode>), summary (ein Satz), reason (Begründung), status (applied, suggested, "
        "undone oder dismissed), unsure (der Pfleger war sich nicht sicher).",
        enum_columns=("kind", "status"),
        date_columns=("created_at",),
    ),
)

ALLOWED_VIEWS: frozenset[str] = frozenset(view.name for view in VIEWS)

_HEADER = """\
Sichten der Haushaltsdatenbank (PostgreSQL) für run_select — nur diese, keine Tabellen.
Zeiten sind nicht umgerechnet: …_utc ist UTC, …_local Ortszeit (Europe/Berlin); bei anderen
Zeitspalten steht die Zone dabei. Wahrheitswerte sind true/false. Mengen von Artikeln und
Produkten zählen Packungen, Preise sind Cent."""


def schema_text() -> str:
    """The views in German, for the system prompt (the same text every time)."""
    return "\n\n".join([_HEADER, *(f"{view.name}: {view.doc}" for view in VIEWS)])


for _view in VIEWS:
    event.listen(Base.metadata, "after_create", DDL(f"DROP VIEW IF EXISTS {_view.name}"))
    event.listen(Base.metadata, "after_create", DDL(f"CREATE VIEW {_view.name} AS {_view.sql}"))
    event.listen(Base.metadata, "before_drop", DDL(f"DROP VIEW IF EXISTS {_view.name}"))
