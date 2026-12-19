"""Planning assistant: Claude drafts the meal plan as proposals.

One request per wish, no tool loop: everything the model needs (days, persons,
stock, saved dishes, the plan so far) fits into the prompt, and its answer is
a JSON document the API constrains to PLAN_SCHEMA. The app then applies that
document itself -- as proposals only, never touching entries the household
has fixed -- so a wrong answer costs a click on "verwerfen", nothing more.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, timedelta
from functools import lru_cache

import anthropic
from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.inventory import InventoryItem
from app.models.meal_plan import SLOTS, Dish, MealPlanEntry
from app.models.person import Person
from app.schemas.planner import AssistantTurn, DishIn, IngredientIn
from app.services.meal_plan import apply_dish, cleanup_drafts, load_range, place_entry

log = logging.getLogger("planner.ai")

PLANNER_MODEL = "claude-opus-5-5"
#: A safety classifier can decline a request; with this the API retries a
#: declined one on the model Anthropic recommends, inside the same call.
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TOKENS = 16000

#: Days before the planned range whose meals are shown for variety.
RECENT_DAYS = 14
MAX_DISHES_IN_PROMPT = 200
MAX_STOCK_IN_PROMPT = 400

WEEKDAYS = ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag")
SLOT_LABELS = {"frueh": "Frühstück", "mittag": "Mittagessen", "abend": "Abendessen"}

SYSTEM_PROMPT = """\
Du planst für einen Haushalt, was in den nächsten Tagen gegessen wird. Der Plan \
ist ein Raster aus Tagen und drei Mahlzeiten (frueh, mittag, abend). In einer \
Zelle können mehrere Einträge stehen, und jeder Eintrag gilt für bestimmte Personen.

Mit jeder Nachricht bekommst du den aktuellen Stand: die Tage des Zeitraums, die \
Personen mit ihren Vorlieben, den Vorrat, die gespeicherten Gerichte, die Einträge, \
die schon im Plan stehen, und was zuletzt gegessen wurde. Darunter steht der Wunsch.

Deine Antwort liest die App ein und legt sie als Vorschläge in den Plan. Die \
Menschen sehen die Vorschläge im Raster, schieben sie herum, übernehmen oder \
verwerfen sie und schreiben dir dann wieder. Du arbeitest den Plan also in \
mehreren Runden mit ihnen aus; ein Vorschlag muss nicht endgültig sein.

So planst du:

- Plane, worum gebeten wird, nicht mehr. Wer Abendessen für die Woche möchte, \
bekommt keine Frühstücke dazu. Steht für eine Person in einer Zelle schon etwas, \
bleibt die Zelle für sie, wie sie ist, außer der Wunsch sagt etwas anderes.
- Einträge mit Status "fest" haben die Menschen selbst gesetzt oder übernommen. \
Du kannst sie nicht ändern; nimm sie als gegeben und plane um sie herum. Soll \
einer weg, sag in der Antwort, dass sie ihn selbst löschen.
- Einträge mit Status "Vorschlag" stammen von dir. Um einen zu ersetzen, setz \
seine id in "entfernen" und den neuen Eintrag in "eintraege".
- Die Vorlieben gelten für die Personen, die bei einem Eintrag mitessen. \
Unverträglichkeiten und was jemand nicht isst, gelten ohne Ausnahme. Passt ein \
Gericht nicht für alle, plane für die anderen einen eigenen Eintrag in derselben Zelle.
- Verbrauche den Vorrat, zuerst was bald abläuft, damit wenig neu gekauft werden \
muss. Der Vorrat zählt ganze Packungen; ob eine angebrochen ist, weißt du nicht.
- Sorge für Abwechslung, auch gegenüber dem, was zuletzt gegessen wurde.
- Nimm ein gespeichertes Gericht, wenn eines passt (gericht_id). Sonst leg ein \
neues in "neue_gerichte" an, gib ihm einen Schlüssel wie "g1" und verweise im \
Eintrag mit "neues_gericht" darauf. Ein Gericht, das mehrfach vorkommt, legst du \
einmal an.
- Zutaten eines neuen Gerichts: Mengen für die angegebenen Portionen. Der Name \
so, wie man die Zutat im Laden sucht ("Spaghetti", nicht "gekochte Spaghetti"). \
"grundzutat" ist wahr für das, was man ohnehin im Haus hat und nicht für ein \
Gericht einkauft: Salz, Pfeffer, Öl, Essig, Gewürze, Mehl, Zucker, Brühe.
- Zubereitung knapp, als nummerierte Markdown-Liste mit drei bis sechs Schritten.
- Für etwas ohne Rezept (Reste vom Vortag, auswärts essen, Brotzeit) setz \
gericht_id auf 0, "neues_gericht" auf "" und schreib es in "titel". Sonst bleibt \
"titel" leer.
- "personen" sind die ids derer, die mitessen. Eine leere Liste heißt alle.
- "antwort" richtet sich an die Menschen: in zwei bis vier Sätzen, was du \
vorgeschlagen und worauf du geachtet hast, und was offen bleibt. Ist der Wunsch \
unklar oder beißt er sich mit festen Einträgen oder Vorlieben, sag das und schlag \
nur vor, was sicher passt. Stell höchstens eine Rückfrage. Schreib Deutsch.
"""

#: What the model's answer must look like. No optional fields and no unions:
#: the API compiles this to a grammar, and both make it more expensive.
PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "antwort": {"type": "string"},
        "neue_gerichte": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "schluessel": {"type": "string"},
                    "name": {"type": "string"},
                    "beschreibung": {"type": "string"},
                    "portionen": {"type": "integer"},
                    "zutaten": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "menge": {"type": "string"},
                                "grundzutat": {"type": "boolean"},
                            },
                            "required": ["name", "menge", "grundzutat"],
                            "additionalProperties": False,
                        },
                    },
                    "zubereitung": {"type": "string"},
                },
                "required": [
                    "schluessel",
                    "name",
                    "beschreibung",
                    "portionen",
                    "zutaten",
                    "zubereitung",
                ],
                "additionalProperties": False,
            },
        },
        "eintraege": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "datum": {"type": "string", "format": "date"},
                    "mahlzeit": {"type": "string", "enum": list(SLOTS)},
                    "gericht_id": {"type": "integer"},
                    "neues_gericht": {"type": "string"},
                    "titel": {"type": "string"},
                    "personen": {"type": "array", "items": {"type": "integer"}},
                    "notiz": {"type": "string"},
                },
                "required": [
                    "datum",
                    "mahlzeit",
                    "gericht_id",
                    "neues_gericht",
                    "titel",
                    "personen",
                    "notiz",
                ],
                "additionalProperties": False,
            },
        },
        "entfernen": {"type": "array", "items": {"type": "integer"}},
    },
    "required": ["antwort", "neue_gerichte", "eintraege", "entfernen"],
    "additionalProperties": False,
}


class _Zutat(BaseModel):
    name: str
    menge: str
    grundzutat: bool


class _NeuesGericht(BaseModel):
    schluessel: str
    name: str
    beschreibung: str
    portionen: int
    zutaten: list[_Zutat]
    zubereitung: str


class _Eintrag(BaseModel):
    datum: date
    mahlzeit: str
    gericht_id: int
    neues_gericht: str
    titel: str
    personen: list[int]
    notiz: str


class PlanDraft(BaseModel):
    """The model's answer, as PLAN_SCHEMA describes it."""

    antwort: str
    neue_gerichte: list[_NeuesGericht]
    eintraege: list[_Eintrag]
    entfernen: list[int]


class PlannerError(Exception):
    """The assistant could not answer; `message` is shown to the household."""

    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@lru_cache
def get_planner_ai() -> anthropic.AsyncAnthropic:
    """The Claude client; a FastAPI dependency so tests can swap it.

    Without a key in the add-on options the SDK looks for credentials in the
    environment, which is what a dev machine signed in with `ant auth login`
    has. If it finds none, the first request fails and ask() reports it.
    """
    return anthropic.AsyncAnthropic(api_key=get_settings().anthropic_api_key or None)


# --- Prompt ---


def _day_label(day: date) -> str:
    return f"{day.isoformat()} {WEEKDAYS[day.weekday()]}"


async def build_context(db: AsyncSession, start: date, end: date, today: date) -> str:
    """The household's current state, as the text block the model reads."""
    persons = list((await db.execute(select(Person).order_by(Person.name))).scalars())
    names = {p.id: p.name for p in persons}
    lines = [f"Heute: {_day_label(today)}", "", "Planungszeitraum:"]
    day = start
    while day <= end:
        lines.append(f"- {_day_label(day)}")
        day += timedelta(days=1)

    lines += ["", "Personen (id: Name, Vorlieben):"]
    for person in persons:
        preferences = " ".join(person.preferences.split()) or "keine angegeben"
        lines.append(f"- {person.id}: {person.name}, {preferences}")
    if not persons:
        lines.append("- keine angelegt")

    stock = (
        await db.execute(
            select(InventoryItem.name, InventoryItem.quantity, InventoryItem.expiration_date)
            .where(InventoryItem.quantity > 0)
            # Soonest expiry first, so a cut-off list keeps what matters most.
            .order_by(InventoryItem.expiration_date.is_(None), InventoryItem.expiration_date,
                      InventoryItem.name)
            .limit(MAX_STOCK_IN_PROMPT)
        )
    ).all()
    lines += ["", "Vorrat (Name × Packungen):"]
    for name, quantity, expires in stock:
        suffix = f", läuft ab am {expires.isoformat()}" if expires else ""
        lines.append(f"- {name} ×{quantity}{suffix}")
    if not stock:
        lines.append("- leer oder nicht erfasst")

    dishes = list(
        (
            await db.execute(
                select(Dish).where(Dish.draft.is_(False)).order_by(Dish.name).limit(MAX_DISHES_IN_PROMPT)
            )
        ).scalars()
    )
    lines += ["", "Gespeicherte Gerichte (id: Name, Portionen, Beschreibung):"]
    for dish in dishes:
        description = " ".join(dish.description.split())
        lines.append(f"- {dish.id}: {dish.name}, {dish.servings} Portionen" +
                     (f", {description}" if description else ""))
    if not dishes:
        lines.append("- noch keine")

    def who(entry: MealPlanEntry) -> str:
        return ", ".join(names.get(p.id, "?") for p in entry.persons) or "alle"

    entries = await load_range(db, start, end)
    lines += ["", "Einträge im Zeitraum (id | Datum | Mahlzeit | Titel | Personen | Status):"]
    for entry in entries:
        status = "Vorschlag" if entry.proposed else "fest"
        lines.append(
            f"- {entry.id} | {_day_label(entry.day)} | {entry.slot} | {entry.title} | "
            f"{who(entry)} | {status}"
        )
    if not entries:
        lines.append("- noch keine")

    recent = [
        e
        for e in await load_range(db, start - timedelta(days=RECENT_DAYS), start - timedelta(days=1))
        if not e.proposed
    ]
    lines += ["", f"Zuletzt gegessen ({RECENT_DAYS} Tage davor):"]
    for entry in recent:
        lines.append(f"- {_day_label(entry.day)} {entry.slot}: {entry.title} ({who(entry)})")
    if not recent:
        lines.append("- nichts eingetragen")
    return "\n".join(lines)


def build_messages(context: str, wish: str, history: list[AssistantTurn]) -> list[dict]:
    """Earlier turns as plain text, then the current state with the new wish.

    The state goes only into the last message: it changes between turns (the
    household moved things), and the model should plan against what is there
    now, not against what it was told three turns ago.
    """
    messages: list[dict] = []
    for turn in history:
        content = turn.content.strip()
        if not content:
            continue
        if messages and messages[-1]["role"] == turn.role:
            messages[-1]["content"] += "\n\n" + content
        elif messages or turn.role == "user":  # the API wants a user turn first
            messages.append({"role": turn.role, "content": content})
    current = f"## Stand\n\n{context}\n\n## Wunsch\n\n{wish}"
    if messages and messages[-1]["role"] == "user":
        messages[-1]["content"] += "\n\n" + current
    else:
        messages.append({"role": "user", "content": current})
    return messages


# --- Request ---


async def ask(client: anthropic.AsyncAnthropic, messages: list[dict]) -> PlanDraft:
    try:
        response = await client.beta.messages.create(
            model=PLANNER_MODEL,
            max_tokens=MAX_TOKENS,
            system=SYSTEM_PROMPT,
            messages=messages,
            # Thinking is always on for this model; effort is the dial.
            output_config={
                "effort": "medium",
                "format": {"type": "json_schema", "schema": PLAN_SCHEMA},
            },
            betas=[FALLBACK_BETA],
            fallbacks="default",
        )
    except anthropic.AuthenticationError as exc:
        raise PlannerError(
            "Der Anthropic-API-Schlüssel wurde abgelehnt. Bitte in den Add-on-Optionen prüfen.",
            503,
        ) from exc
    except anthropic.RateLimitError as exc:
        raise PlannerError("Claude ist gerade ausgelastet. Bitte gleich noch einmal versuchen.") from exc
    except anthropic.APIStatusError as exc:
        log.warning("planner request failed: %s %s", exc.status_code, exc.message)
        raise PlannerError(f"Claude hat die Anfrage nicht angenommen ({exc.status_code}).") from exc
    except anthropic.APIConnectionError as exc:
        raise PlannerError("Claude ist nicht erreichbar. Besteht eine Internetverbindung?") from exc
    except TypeError as exc:
        # Without any credentials the SDK refuses before sending, as a TypeError.
        if "authentication" not in str(exc):
            raise
        raise PlannerError(
            "Kein Anthropic-API-Schlüssel hinterlegt. Bitte in den Add-on-Optionen eintragen.",
            503,
        ) from exc

    if response.stop_reason == "refusal":
        raise PlannerError("Claude hat diesen Wunsch abgelehnt. Bitte anders formulieren.")
    if response.stop_reason == "max_tokens":
        raise PlannerError(
            "Die Antwort wurde zu lang. Bitte einen kürzeren Zeitraum oder weniger auf einmal planen."
        )
    text = next((block.text for block in response.content if block.type == "text"), None)
    if text is None:
        raise PlannerError("Claude hat keine Antwort geliefert. Bitte noch einmal versuchen.")
    try:
        return PlanDraft.model_validate_json(text)
    except ValidationError as exc:
        log.warning("planner answer did not parse: %s", exc)
        raise PlannerError("Die Antwort von Claude war nicht lesbar. Bitte noch einmal versuchen.") from exc


# --- Applying the answer ---


@dataclass
class Applied:
    reply: str
    added: int = 0
    removed: int = 0
    new_dishes: int = 0
    skipped: list[str] = field(default_factory=list)


async def apply_draft(db: AsyncSession, draft: PlanDraft, start: date, end: date) -> Applied:
    """Put the model's answer into the plan as proposals.

    Only what is safe is applied: removals of its own proposals inside the
    range, entries inside the range, dishes that exist. The rest is reported
    in `skipped`. The caller commits.
    """
    applied = Applied(reply=draft.antwort.strip())

    removable = {e.id: e for e in await load_range(db, start, end) if e.proposed}
    for entry_id in dict.fromkeys(draft.entfernen):
        entry = removable.pop(entry_id, None)
        if entry is None:
            applied.skipped.append(f"Eintrag {entry_id} ist kein Vorschlag im Zeitraum und bleibt.")
            continue
        await db.delete(entry)
        applied.removed += 1
    await db.flush()

    persons = {p.id: p for p in (await db.execute(select(Person).order_by(Person.name))).scalars()}
    blueprints = {g.schluessel: g for g in draft.neue_gerichte}
    created: dict[str, Dish] = {}
    existing = {e.id: e for e in await load_range(db, start, end)}
    taken = {(e.day, e.slot, e.title.casefold()) for e in existing.values()}

    for item in draft.eintraege:
        when = f"{item.datum.strftime('%d.%m.')} {SLOT_LABELS.get(item.mahlzeit, item.mahlzeit)}"
        if not (start <= item.datum <= end):
            applied.skipped.append(f"{when} liegt außerhalb des Zeitraums.")
            continue
        if item.mahlzeit not in SLOTS:
            applied.skipped.append(f"{when}: unbekannte Mahlzeit.")
            continue

        dish: Dish | None = None
        if item.neues_gericht:
            dish = created.get(item.neues_gericht)
            blueprint = blueprints.get(item.neues_gericht)
            if dish is None and blueprint is not None and blueprint.name.strip():
                dish = Dish(draft=True)
                await apply_dish(
                    db,
                    dish,
                    DishIn(
                        name=blueprint.name,
                        description=blueprint.beschreibung,
                        instructions=blueprint.zubereitung,
                        servings=min(50, max(1, blueprint.portionen)),
                        ingredients=[
                            IngredientIn(name=z.name, amount=z.menge, staple=z.grundzutat)
                            for z in blueprint.zutaten
                            if z.name.strip()
                        ][:80],
                    ),
                )
                db.add(dish)
                await db.flush()
                created[item.neues_gericht] = dish
                applied.new_dishes += 1
        elif item.gericht_id:
            dish = await db.get(Dish, item.gericht_id)
        title = dish.name if dish is not None else item.titel.strip()
        if not title:
            applied.skipped.append(f"{when}: Gericht nicht gefunden.")
            continue
        if (item.datum, item.mahlzeit, title.casefold()) in taken:
            applied.skipped.append(f"{when}: „{title}“ steht dort schon.")
            continue

        entry = MealPlanEntry(
            dish_id=dish.id if dish is not None else None,
            title=title,
            note=item.notiz.strip(),
            proposed=True,
        )
        # Unknown ids are dropped; nobody left means everybody, as in the UI.
        entry.persons = [persons[i] for i in dict.fromkeys(item.personen) if i in persons] or list(
            persons.values()
        )
        db.add(entry)
        await place_entry(db, entry, item.datum, item.mahlzeit)
        await db.flush()
        taken.add((item.datum, item.mahlzeit, title.casefold()))
        applied.added += 1

    await cleanup_drafts(db)
    return applied
