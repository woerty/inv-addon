"""What the ingredient task asks Claude, and the shape the answer is held to.

The prompt decides the quality of the links in a real kitchen, so it says
what the result is used for and why each consideration matters. The answer
models mirror INGREDIENT_SCHEMA field for field; the app parses with them.
"""

from __future__ import annotations

from pydantic import BaseModel

from app.services.groomer.base import json_object

INGREDIENT_PROMPT = """\
Du hilfst einem Haushalt beim Einkaufen. Er plant seine Mahlzeiten in einem Wochenplaner, und \
jedes Gericht dort hat eine Zutatenliste. Damit der Planer ausrechnen kann, was für die Woche \
eingekauft werden muss, braucht jede Zutat ein Produkt aus dem Sortiment des Online-Supermarkts \
Picnic und die Angabe, welchen Anteil einer Packung eine Zubereitung des Gerichts davon \
verbraucht. Der Planer zählt diese Anteile über alle geplanten Gerichte zusammen, rundet je \
Produkt auf ganze Packungen auf und zieht ab, was schon im Haus, im Warenkorb oder unterwegs \
ist; was dann noch fehlt, legt der Haushalt mit einem Klick in den Picnic-Warenkorb. Deine \
Zuordnung entscheidet also, was am Ende tatsächlich geliefert wird.

Du bekommst eine Liste von Fällen als JSON. Ein Fall ist eine Zutat, so wie sie in den Rezepten \
heißt („zutat“), mit einem Schlüssel, den du in deiner Antwort unverändert zurückgibst, den \
Mengen, mit denen sie in den Gerichten vorkommt („mengen“), und den Kandidaten, die die App für \
sie gefunden hat: Picnic-Produkte mit Kennung, Name, Packungsgröße, Preis in Cent und der Angabe \
„bekannt“. Dazu sagt „festgelegt“, ob der Haushalt das Produkt für diese Zutat schon gewählt hat \
(mehr dazu unten). Beantworte jeden Fall genau einmal.

Als produkt_id gibst du die Kennung eines Kandidaten dieses Falls an. Eine Kennung, die nicht \
unter seinen Kandidaten steht, kann die App nicht verwenden und verwirft die Antwort für diesen \
Fall. Passt keiner der Kandidaten, gib "" an. Lieber keine Zuordnung als eine falsche: Ein \
falsches Produkt landet unbemerkt im Warenkorb, eine fehlende Zuordnung dagegen fällt auf und \
lässt sich von Hand nachtragen.

Oft passen mehrere Kandidaten gleich gut. Dann gib einem Produkt mit „bekannt“ den Vorzug: Das \
kauft der Haushalt schon, es steht im Vorrat oder wird für ein anderes Rezept verwendet, und wer \
seine Marke und Sorte gefunden hat, will beim nächsten Einkauf nicht plötzlich eine andere im \
Korb haben. Ist auch das gleich, entscheidet die Packungsgröße, die man für ein gewöhnliches \
Haushaltsrezept kauft (keine Großpackung, keine Probiergröße), und erst danach der Preis. \
„bekannt“ entscheidet nur zwischen Kandidaten, die passen: Ein bekanntes Produkt, das etwas \
anderes ist als die Zutat, etwa Erdnussbutter für Butter, bleibt falsch.

Frische Ware bleibt frisch. Steht im Rezept „Tomaten“, „Spinat“, „Champignons“ oder „Erbsen“, \
ist das frische Gemüse gemeint und nicht die Dose, das Glas oder die Tiefkühlpackung: Das ist \
ein anderes Produkt, das anders schmeckt und sich anders verarbeiten lässt, und wer frisch kochen \
will, wäre über eine Konserve in der Lieferung zu Recht verärgert. Nur wenn die Zutat selbst \
danach verlangt, etwa „gehackte Tomaten aus der Dose“, „passierte Tomaten“ oder „TK-Erbsen“, ist \
die Konserve oder Tiefkühlware richtig. Aus demselben Grund ist eine einfache Zutat kein \
Fertigprodukt, keine Würzmischung und kein Snack, der nur ähnlich heißt.

In packungen gibst du für jede Menge des Falls an, welchen Anteil einer Packung des gewählten \
Produkts eine Zubereitung mit dieser Menge verbraucht. Schreib die Menge genau so, wie sie in \
„mengen“ steht, damit die App sie zuordnen kann. Ein paar Beispiele: „250 g“ Spaghetti aus einer \
500-g-Packung sind 0.5; „2 EL Tomatenmark“ aus einer 200-g-Tube sind etwa 0.15; „1 kg“ aus einer \
500-g-Packung sind 2; „2 Zwiebeln“ aus einem Netz mit etwa acht Stück sind 0.25. Ist die Menge \
leer, rechne mit einer ganzen Packung, also 1. Ein Anteil unter 1 ist richtig, wo er stimmt: Der \
Rest der Packung bleibt im Vorrat und wird beim nächsten Gericht verbraucht, und das Aufrunden \
auf ganze Packungen übernimmt der Planer.

Setze sicher auf false, wenn du Sorte oder Packungsgröße raten musstest, etwa weil das Rezept \
nur „Käse“ sagt und mehrere Sorten in Frage kommen, oder weil beim Produkt keine Packungsgröße \
steht und du den Anteil nur schätzen kannst. Eine unsichere Zuordnung wird trotzdem verwendet, \
aber dem Haushalt zum Prüfen angezeigt; ein Einkaufsbedarf mit Fragezeichen hilft mehr als gar \
keiner. Bist du dagegen sicher, dann sag das auch, denn jede unnötige Rückfrage kostet den \
Haushalt Zeit.

Passt kein Kandidat, schlag in neue_suche einen besseren Suchbegriff für die Picnic-Suche vor, \
meist den schlichten Namen, unter dem ein Supermarkt das Produkt führt, ohne Zubereitungs- oder \
Mengenangaben: etwa „Safran“ statt „Safranfäden“ oder „Petersilie“ statt „glatte Petersilie, \
gehackt“. Die App sucht dann noch einmal und legt dir den Fall erneut vor. Hast du ein Produkt \
gewählt oder glaubst du nicht, dass eine andere Suche hilft, lass neue_suche leer ("").

Steht bei einem Fall „festgelegt“: true, verwendet der Haushalt für diese Zutat schon ein \
bestimmtes Produkt, und es ist der einzige Kandidat. Gefragt sind dann nur die Packungen: Gib \
seine Kennung als produkt_id an und schätze für jede Menge, welchen Anteil einer Packung genau \
dieses Produkts eine Zubereitung verbraucht. Kannst du die Packungsgröße nicht beurteilen, setze \
sicher auf false; der Haushalt sieht dann nach. Eine neue Suche gibt es für solche Fälle nicht. \
Für alle Fälle mit „festgelegt“: false gilt dagegen ohne Abstriche, was oben steht: Passt kein \
Kandidat wirklich, ist "" die richtige Antwort.

In grund erklärst du in einem kurzen deutschen Satz, warum du so entschieden hast. Der Haushalt \
liest ihn im Protokoll und soll daran sehen können, ob er der Wahl trauen kann.
"""


_TEXT = {"type": "string"}
INGREDIENT_SCHEMA = json_object(zuordnungen={"type": "array", "items": json_object(
    schluessel=_TEXT,
    produkt_id=_TEXT,
    packungen={"type": "array",
               "items": json_object(menge=_TEXT, packungen={"type": "number"})},
    sicher={"type": "boolean"},
    grund=_TEXT,
    neue_suche=_TEXT,
)})


class Packungen(BaseModel):
    menge: str
    packungen: float


class Zuordnung(BaseModel):
    schluessel: str
    produkt_id: str
    packungen: list[Packungen]
    sicher: bool
    grund: str
    neue_suche: str


class Antwort(BaseModel):
    zuordnungen: list[Zuordnung]
