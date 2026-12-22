"""The assistant's tools as Claude sees them, and the one way they are run.

Reading tools answer from the household's data and from Picnic. The propose_*
tools only put a card into the conversation: a person's tap carries it out.
There is no other kind.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace

from pydantic import BaseModel, ValidationError

from app.services.assistant import args, household, picnic_reads, proposals, query
from app.services.assistant.context import ToolContext, ToolError, storable
from app.services.assistant.limits import (
    HISTORY_FETCH_PER_TURN,
    MAX_CART_LINES,
    MAX_ENTRY_NOTE,
    MAX_ENTRY_TITLE,
    MAX_LINE_COUNT,
    MAX_NEEDS_DAYS,
    MAX_PLAN_ENTRIES,
    MAX_REASON,
    MAX_SEARCHES_PER_TURN,
    MAX_SELECTS_PER_TURN,
    MAX_STOCK_CHANGES,
    MAX_STOCK_QUANTITY,
    MIN_ESTIMATE_DAYS,
    PLAN_DAYS_AHEAD,
    SQL_MAX_CHARS,
    SQL_MAX_ROWS,
)

logger = logging.getLogger("assistant.tools")

#: What Claude reads when a tool broke down; what happened is in the log.
BROKEN = ("Das Werkzeug ist gerade gescheitert. Versuch es nicht noch einmal, "
          "sondern antworte ohne diese Angaben und sag, was fehlt.")
#: How much of an input nobody can use Claude gets to see again.
_MAX_ECHO = 500


@dataclass(frozen=True)
class Tool:
    name: str
    #: For Claude, in German.
    description: str
    args: type[BaseModel]
    handler: Callable[[ToolContext, BaseModel], Awaitable[dict]]
    #: For the page: „hat nachgesehen: Warenkorb“.
    label: str


_ONLY_A_CARD = ("Legt nur eine Karte an, geändert ist danach nichts: erst wenn jemand sie antippt, "
                "wird sie ausgeführt. ")

_LAST_SEEN = ("price_cents und available sind von dem Mal, als das Produkt zuletzt bei Picnic zu sehen war, "
              "nicht live: available=false heißt, dass es zuletzt nicht lieferbar war, null: unbekannt. ")

TOOLS: tuple[Tool, ...] = (
    Tool(
        "describe_schema",
        "Was in den Sichten der Datenbank steht: je Sicht Zeilenzahl, erster und letzter Wert der "
        "Datumsspalten und die häufigsten Werte (höchstens 20) von Spalten wie category, location oder "
        "action. Vor run_select nützlich, wenn du nicht weißt, wie ein Wert geschrieben wird. Höchstens "
        "6 Sichten je Aufruf, ohne Angabe alle. Die Spalten selbst stehen schon in deiner Anleitung.",
        args.DescribeSchemaArgs, household.describe_schema, "Überblick der Datenbank",
    ),
    Tool(
        "get_cart",
        "Der Picnic-Warenkorb von jetzt: Produkte mit picnic_id, Name, Packungsgröße, Menge und Preis, "
        "die Summe und das gewählte Lieferfenster. available=false heißt: gerade nicht lieferbar; das "
        "zählt in der Summe nicht mit.",
        args.NoArgs, picnic_reads.get_cart, "Warenkorb",
    ),
    Tool(
        "get_cat_food",
        "Was die Katzen fressen und wie lange es reicht. per_day (Mittel je Tag) und today stehen in "
        "unit, zum Beispiel Beutel; quantity im Bestand zählt Packungen, und unit_quantity (zum Beispiel "
        "„12 x 85 g“) sagt, was in einer steckt. " + _LAST_SEEN + "Welche Artikel und Bestellzeilen zu einer Sorte gehören, "
        "ist nach Kategorie und Namen geraten (auch Streu kann dabei sein): prüfe es und nenne das "
        "Ergebnis eine Schätzung.",
        args.CatFoodArgs, household.get_cat_food, "Katzenfutter",
    ),
    Tool(
        "get_consumption",
        "Was der Haushalt in den letzten days Tagen verbraucht und gekauft hat, die Produkte mit der "
        "meisten Bewegung zuerst, alles in Packungen: consumed = herausgenommen, bought = eingeräumt, "
        "purchase_dates = die letzten 8 Käufe, dazu Bestand, Lagerort, picnic_id und Nachkauf-Regel. "
        + _LAST_SEEN +
        f"days_left_estimate rechnet mit dem Mittel und ist null, wenn der Verbrauch fehlt oder weniger "
        f"als {MIN_ESTIMATE_DAYS} Tage zu sehen sind. product sucht nach dem Namen; nur dann stehen auch "
        "Produkte ohne Bewegung dabei.",
        args.ConsumptionArgs, household.get_consumption, "Verbrauch",
    ),
    Tool(
        "get_delivery_history",
        "Die letzten abgeschlossenen Picnic-Lieferungen mit Datum, Summe und Zeilen (Stückpreis), aus dem "
        f"Archiv; was dort fehlt, wird bei Picnic geholt, höchstens {HISTORY_FETCH_PER_TURN} Lieferungen "
        "je Antwort. note sagt, was fehlt. Für offene und heutige Bestellungen nimm get_orders.",
        args.HistoryArgs, picnic_reads.get_delivery_history, "frühere Lieferungen",
    ),
    Tool(
        "get_household",
        "Die Personen mit ihren Vorlieben und Unverträglichkeiten, die Lagerorte, die Katzenfutter-Sorten, "
        "ob Picnic eingerichtet ist, und der heutige Tag. Das Ergebnis steht schon am Anfang des Gesprächs; "
        "ruf es nur neu ab, wenn sich etwas geändert haben kann.",
        args.NoArgs, household.get_household, "Haushalt",
    ),
    Tool(
        "get_needs",
        f"Was der Wochenplan von start bis end (höchstens {MAX_NEEDS_DAYS} Tage) an Einkauf braucht, "
        "verrechnet mit Bestand, Korb und offenen Bestellungen. packs = Packungen, die die Gerichte "
        "brauchen (auch Bruchteile), missing = ganze Packungen, die noch zu kaufen sind. null bei in_cart "
        "oder incoming heißt unbekannt, nicht 0. Der Preis ist der zuletzt gesehene. unsure=true: Ob das "
        "Produkt zur Zutat passt, ist nicht sicher. unlinked sind Zutaten ohne Picnic-Produkt, "
        "entries_without_dish Einträge ohne Gericht: Was die brauchen, weiß niemand. Vergangene Tage "
        "zählen nicht mit; range sagt, was gerechnet wurde. Unbestätigte Vorschläge des Planers zählen "
        "nur mit include_proposed=true.",
        args.NeedsArgs, household.get_needs, "Bedarf des Wochenplans",
    ),
    Tool(
        "get_orders",
        "Die offenen Picnic-Bestellungen und die Lieferungen von heute: Zeitfenster, Summe und Zeilen. "
        "place ist der Lagerort, an dem der Haushalt das Produkt aufbewahrt; null heißt, dass es noch nie "
        "im Bestand war: dann ordne es nach der Produktart ein und kennzeichne das als geschätzt.",
        args.NoArgs, picnic_reads.get_orders, "Bestellungen",
    ),
    Tool(
        "propose_cart",
        "Schlägt Produkte für den Picnic-Warenkorb vor. " + _ONLY_A_CARD +
        "Das Tippen füllt nur den Korb; die Bestellung schickt ein Mensch in der Picnic-App ab. picnic_id "
        "muss aus einem Ergebnis dieses Gesprächs oder aus der Datenbank stammen; Name und Preis kommen "
        "von dort. count ist, was dazukommen soll, zusätzlich zu dem, was schon im Korb liegt "
        f"(1 bis {MAX_LINE_COUNT}). reason sagt in wenigen Worten, warum (höchstens {MAX_REASON} Zeichen). "
        f"Höchstens {MAX_CART_LINES} Zeilen. Leg eine Karte mit allem an: Eine neue ersetzt die noch "
        "wartende. rejected nennt Zeilen, die nicht auf die Karte kamen; line_count ist die Zahl der Zeilen "
        "auf der Karte, total_cents ihre Summe nach den zuletzt gesehenen Preisen (also ungefähr; was keinen "
        "Preis hat, zählt nicht mit), unavailable nennt die, die zuletzt nicht lieferbar waren (auch das nicht "
        "live).",
        args.ProposeCartArgs, proposals.propose_cart, "Vorschlag für den Warenkorb",
    ),
    Tool(
        "propose_plan_entries",
        "Schlägt einzelne Einträge für den Wochenplan vor. " + _ONLY_A_CARD +
        f"day liegt zwischen heute und in {PLAN_DAYS_AHEAD} Tagen. Mit dish_id wird ein gespeichertes "
        "Gericht eingetragen (v_dishes.id), sonst nur der Titel. person_ids: weglassen heißt, alle essen "
        "mit; [] heißt, niemand; sonst die ids aus get_household. servings weglassen = eine Portion je "
        f"Person. title höchstens {MAX_ENTRY_TITLE}, note höchstens {MAX_ENTRY_NOTE} Zeichen, höchstens "
        f"{MAX_PLAN_ENTRIES} Einträge. Eine neue Karte ersetzt eine wartende für dieselbe Mahlzeit. Für "
        "ganze Wochen verweise auf den Planer der Seite Wochenplan.",
        args.ProposePlanArgs, proposals.propose_plan_entries, "Vorschlag für den Wochenplan",
    ),
    Tool(
        "propose_restock_rule",
        "Schlägt eine Nachkauf-Regel vor oder andere Mengen für die, die es schon gibt: Fällt der Bestand "
        "unter min_quantity, füllt das Add-on den Picnic-Korb auf target_quantity auf. " + _ONLY_A_CARD +
        f"barcode (aus v_inventory) oder picnic_id, eines genügt; 0 ≤ min_quantity ≤ target_quantity ≤ "
        f"{MAX_STOCK_QUANTITY}, das Ziel mindestens 1. Leite die Mengen aus get_consumption ab und sag "
        "das in reason.",
        args.ProposeRuleArgs, proposals.propose_restock_rule, "Vorschlag für eine Nachkauf-Regel",
    ),
    Tool(
        "propose_stock_change",
        "Schlägt vor, den Bestand von Artikeln zu berichtigen, zum Beispiel wenn jemand sagt, dass etwas "
        "leer ist. " + _ONLY_A_CARD +
        f"new_quantity ist der neue Bestand in Packungen (0 bis {MAX_STOCK_QUANTITY}), nicht der "
        "Unterschied; barcode kommt aus v_inventory. Weniger zählt als Verbrauch und kann eine "
        f"Nachkauf-Regel auslösen, das steht dann auf der Karte. Höchstens {MAX_STOCK_CHANGES} Artikel.",
        args.ProposeStockArgs, proposals.propose_stock_change, "Vorschlag für den Bestand",
    ),
    Tool(
        "run_select",
        "Liest mit SQL aus den Sichten v_* (PostgreSQL), wenn kein anderes Werkzeug die Frage beantwortet. "
        "Genau eine Anweisung, SELECT oder WITH; keine Kommentare, kein $, kein Backslash, und keine Spalten "
        f"oder Aliasse, die for, set, into oder do heißen. Höchstens {SQL_MAX_ROWS} Zeilen und {SQL_MAX_CHARS} "
        "Zeichen kommen zurück; truncated=true heißt, dass etwas fehlt: dann eingrenzen oder "
        "zusammenfassen. Namen suchst du am besten mit ILIKE '%…%'. purpose sagt in drei bis sechs Worten, "
        f"was du nachsiehst; die Seite zeigt es an. Höchstens {MAX_SELECTS_PER_TURN} Abfragen je Antwort.",
        args.SelectArgs, query.run_select_tool, "Datenbank",
    ),
    Tool(
        "search_picnic",
        "Sucht im Angebot von Picnic: picnic_id, Name, Packungsgröße, Preis; available=false heißt nicht "
        f"lieferbar. Höchstens {MAX_SEARCHES_PER_TURN} Suchen je Antwort, darum nur für Dinge, deren "
        "picnic_id du nicht schon aus dem Bestand, dem Verbrauch oder dem Bedarf hast, für den Ersatz von "
        "etwas, das nicht lieferbar ist, und wenn propose_cart es verlangt; nie zweimal dasselbe Wort. "
        "Kurze Suchwörter („Hafermilch“) finden mehr als lange.",
        args.SearchArgs, picnic_reads.search_picnic, "Picnic-Suche",
    ),
)


def _tool(name: str) -> Tool | None:
    return next((tool for tool in TOOLS if tool.name == name), None)


def label_of(name: str) -> str:
    """What the page calls the tool; an unknown one by its name."""
    tool = _tool(name)
    return tool.label if tool else name


def tool_definitions() -> list[dict]:
    """The `tools` of a request, always the same and in the same order: they open the cached prefix."""
    return [
        {
            "name": tool.name,
            "description": tool.description,
            "input_schema": tool.args.model_json_schema(),
            "eager_input_streaming": True,
        }
        for tool in sorted(TOOLS, key=lambda tool: tool.name)
    ]


@dataclass
class ToolOutcome:
    """What goes back to Claude: compact JSON, or a German sentence about what went wrong."""

    content: str
    is_error: bool


def as_result(found: dict) -> str:
    """What a tool found, as Claude gets to read it."""
    return storable(json.dumps(found, ensure_ascii=False, separators=(",", ":")))


async def run_tool(ctx: ToolContext, name: str, tool_use_id: str, raw_input: object) -> ToolOutcome:
    """Run one tool. Whatever goes wrong becomes an error result; only a cancelled
    answer gets through. After an error `ctx.db` is rolled back, so the next tool can use it."""
    tool = _tool(name)
    if tool is None:
        return ToolOutcome(storable(f"Das Werkzeug „{name[:80]}“ gibt es nicht."), True)
    try:
        checked = tool.args.model_validate(raw_input)
    except ValidationError as exc:
        return ToolOutcome(_invalid(raw_input, exc), True)
    try:
        found = await tool.handler(replace(ctx, tool_use_id=tool_use_id), checked)
        return ToolOutcome(as_result(found), False)
    except ToolError as exc:
        problem = str(exc)
    except Exception:
        logger.exception("tool %s failed", name)
        problem = BROKEN
    try:
        await ctx.db.rollback()
    except Exception:  # then the next tool says what is wrong
        logger.exception("rolling back after %s failed", name)
    return ToolOutcome(storable(problem), True)


def _invalid(raw_input: object, exc: ValidationError) -> str:
    """With eager_input_streaming nobody but us checks an input, and one that was cut
    off looks like one with fields missing. The JSON at the end is the form the API's
    documentation gives such an answer."""
    problems = "; ".join(
        f"{'.'.join(map(str, error['loc'])) or 'Eingabe'}: {error['msg']}"
        for error in exc.errors(include_url=False)[:5]
    )
    given = json.dumps(raw_input, ensure_ascii=False, default=str)[:_MAX_ECHO]
    received = json.dumps({"INVALID_JSON": given}, ensure_ascii=False)
    return storable(f"INVALID_JSON: Die Eingabe passt nicht zum Schema ({problems}). {received}")
