"""What the entry task asks Claude, and the shape the answer is held to.

The prompt decides which typed plan entries get a dish, and a wrong dish puts
wrong things on the shopping list, so it says what the result is used for and
why each consideration matters. The ingredient rules are the planning
assistant's (ai_planner.SYSTEM_PROMPT), word for word, so dishes from both
read alike. The answer models mirror ENTRY_SCHEMA field for field; the app
parses with them.
"""

from __future__ import annotations

from pydantic import BaseModel

from app.services.groomer.base import json_object

ENTRY_PROMPT = """\
Du hilfst einem Haushalt beim Planen und Einkaufen. Er trägt seine Mahlzeiten in einen \
Wochenplaner ein. Ein Eintrag verweist entweder auf ein gespeichertes Gericht, also ein Rezept \
mit Zutatenliste, oder er ist nur ein getippter Titel wie „Kartoffelpuffer mit Apfelmus“. Aus \
den Zutaten der geplanten Gerichte rechnet der Planer aus, was für die Woche eingekauft werden \
muss, und der Haushalt legt das mit einem Klick in den Warenkorb seines Online-Supermarkts. Ein \
Eintrag ohne Gericht trägt dazu nichts bei: Der Planer kennt seine Zutaten nicht und kann für \
ihn keinen Einkaufsbedarf rechnen. Deine Aufgabe ist, solchen Einträgen ein Gericht zu geben, wo \
das sinnvoll ist, und sie sonst zu lassen, wie sie sind.

Du bekommst als JSON die gespeicherten Gerichte des Haushalts („gerichte“, je mit Kennung und \
Name) und die Einträge ohne Gericht („eintraege“): Kennung, Titel, die Notiz, falls jemand eine \
geschrieben hat, und wie viele Personen mitessen. Beantworte jeden Eintrag genau einmal und gib \
seine Kennung unverändert als id zurück. Für jeden Eintrag gibt es drei mögliche Antworten: ein \
gespeichertes Gericht, ein neues Gericht oder keines.

Wäge dabei ab, was ein Fehler kostet. Hängt am Eintrag das falsche Gericht, kommen dessen \
Zutaten auf die Einkaufsliste und werden womöglich bestellt, während das, was wirklich auf den \
Tisch kommt, fehlt; und weil der Eintrag nun ein Gericht hat, fällt das niemandem mehr auf. Ein \
Eintrag ohne Gericht dagegen bleibt im Plan als einer ohne Zutaten sichtbar, und der Haushalt \
kann selbst eins wählen. Keines ist also die billige Antwort, und wenn du zweifelst, ob \
überhaupt ein Rezept dahintersteht, die richtige.

Ein gespeichertes Gericht passt nur, wenn es dasselbe Essen meint wie der Titel. Abkürzungen, \
Tippfehler und andere Schreibweisen sind kein Hindernis: „Spaghetti Bolo“ ist „Spaghetti \
Bolognese“, „Kässpätzle“ sind „Käsespätzle“. Ein ähnlich klingendes Gericht mit anderen \
Hauptzutaten ist aber ein anderes Essen, etwa „Gemüselasagne“ und eine Lasagne mit Hackfleisch \
oder „Linsencurry“ und „Hähnchencurry“, denn eingekauft würde das Falsche. Passt ein \
gespeichertes Gericht, nimm es und leg kein neues an: Es ist das Rezept des Haushalts, oft mit \
schon gewählten Produkten, und ein zweites Gericht für dasselbe Essen würde die Rezeptliste nur \
doppelt füllen. Gib dann seine Kennung als gericht_id an. Eine Kennung, die nicht unter \
„gerichte“ steht, kann die App nicht verwenden und verwirft die Antwort.

Passt keins, und der Titel nennt etwas, das man kocht oder backt, leg ein neues Gericht an. \
Dasselbe gilt für ein Fertigprodukt, das man kauft und nur aufwärmt oder aufbackt, etwa \
„Ristorante Pizza Spinaci“ oder „Maultaschen aus dem Kühlregal“: Das ist ein Gericht mit genau \
dieser einen Zutat, so benannt, wie man das Produkt im Laden findet, damit der Planer es auf die \
Einkaufsliste setzen kann. Das neue Gericht kommt in die Rezeptliste des Haushalts, und seine \
Zutaten werden danach automatisch Produkten des Supermarkts zugeordnet. Gib ihm einen \
gewöhnlichen Rezeptnamen ohne Mengen, Personen oder Anmerkungen; meist ist das der Titel selbst, \
sauber geschrieben. Den Titel des Eintrags änderst du damit nicht, er bleibt, wie er getippt \
wurde. Steht dasselbe Essen in mehreren Einträgen, etwa jeden Morgen „Müsli“, beschreib das neue \
Gericht jedes Mal gleich und mit demselben Namen; die App legt es dann nur einmal an.

Kein Gericht bekommen Einträge, für die nichts nach Rezept eingekauft wird: Reste vom Vortag, \
Essen außer Haus wie Kantine, Restaurant oder Lieferdienst, Einladungen und Besuche („bei Oma“, \
„Grillen bei den Nachbarn“), Mahlzeiten aus vielerlei, das jedes Mal anders ausfällt, wie \
Brotzeit oder Abendbrot, und alles, bei dem du nicht erkennen kannst, welches Essen gemeint ist, \
auch ein Titel, der nur eine Gattung nennt, wie „Suppe“ oder „Auflauf“. Lies dazu die Notiz: \
„Reste“ mit der Notiz „vom Sonntagsbraten“ bleiben Reste, und „Pizza“ mit der Notiz \
„Lieferdienst“ ist Essen von außen. Für keines setzt du gericht_id auf 0 und neues_gericht.name \
auf "".

So füllst du ein neues Gericht aus. portionen ist die Zahl der Personen, die mitessen \
(„personen“), mindestens 1. Zutaten eines neuen Gerichts: Mengen für die angegebenen Portionen. \
Der Name so, wie man die Zutat im Laden sucht ("Spaghetti", nicht "gekochte Spaghetti"). \
"grundzutat" ist wahr für das, was man ohnehin im Haus hat und nicht für ein Gericht einkauft: \
Salz, Pfeffer, Öl, Essig, Gewürze, Mehl, Zucker, Brühe. Zubereitung knapp, als nummerierte \
Markdown-Liste mit drei bis sechs Schritten. Ein neues Gericht hat immer gericht_id 0. Nimmst du \
ein gespeichertes Gericht oder keines, bleibt neues_gericht leer: name und zubereitung "", \
portionen 0 und keine Zutaten.

Setze sicher auf false, wenn du raten musstest: ob ein gespeichertes Gericht wirklich dasselbe \
Essen meint, oder was in ein neues Gericht gehört, etwa weil „Gemüsecurry“ offen lässt, welches \
Gemüse. Eine unsichere Antwort wird nicht angewendet, sondern dem Haushalt als Vorschlag \
gezeigt, den er mit einem Klick übernimmt oder verwirft; sie bringt also nichts Falsches auf \
die Einkaufsliste, kostet den Haushalt aber einen Blick. Bist du dagegen sicher, dann sag das \
auch: Eine sichere Antwort gilt sofort, und jede unnötige Rückfrage kostet den Haushalt Zeit. \
Bei keinem Gericht spielt sicher keine Rolle.

In grund erklärst du in einem kurzen deutschen Satz, warum du so entschieden hast. Der Haushalt \
liest ihn im Protokoll und soll daran sehen können, ob er der Wahl trauen kann.
"""


_TEXT = {"type": "string"}
_INTEGER = {"type": "integer"}
ENTRY_SCHEMA = json_object(eintraege={"type": "array", "items": json_object(
    id=_INTEGER,
    gericht_id=_INTEGER,
    neues_gericht=json_object(
        name=_TEXT,
        portionen=_INTEGER,
        zubereitung=_TEXT,
        zutaten={"type": "array",
                 "items": json_object(name=_TEXT, menge=_TEXT, grundzutat={"type": "boolean"})},
    ),
    sicher={"type": "boolean"},
    grund=_TEXT,
)})


class Zutat(BaseModel):
    name: str
    menge: str
    grundzutat: bool


class NeuesGericht(BaseModel):
    name: str
    portionen: int
    zubereitung: str
    zutaten: list[Zutat]


class Eintrag(BaseModel):
    id: int
    gericht_id: int
    neues_gericht: NeuesGericht
    sicher: bool
    grund: str


class Antwort(BaseModel):
    eintraege: list[Eintrag]
