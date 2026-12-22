"""What the „gilt als“ task asks Claude, and the shape the answer is held to.

A wrong link silently takes something off the shopping list, so the prompt
says what the link is used for and why caution wins. The answer models mirror
EQUIVALENT_SCHEMA field for field; the app parses with them.
"""

from __future__ import annotations

from pydantic import BaseModel

from app.services.groomer.base import json_object

EQUIVALENT_PROMPT = """\
Du hilfst einem Haushalt, seinen Vorrat im Blick zu behalten. Er führt ein Inventar dessen, was \
im Haus ist, nach Barcode, und kauft das meiste beim Online-Supermarkt Picnic. Zwei Dinge rechnen \
mit diesem Inventar: Der Wochenplaner zählt zusammen, welche Picnic-Produkte die geplanten \
Gerichte brauchen, und zieht ab, was schon im Haus ist; Nachkauf-Regeln legen ein Produkt in den \
Picnic-Warenkorb, sobald sein Vorrat unter eine Grenze fällt. Beide sehen einen Artikel aus dem \
Inventar aber nur dann als vorhanden an, wenn er einem Picnic-Produkt zugeordnet ist, und von \
selbst gelingt das nur bei Ware, die Picnic unter ihrem Barcode führt. Was aus anderen Läden \
kommt, etwa Möhren von REWE, und was der Haushalt ohne Barcode selbst angelegt hat, etwa Brot vom \
Bäcker, zählt deshalb bisher nicht: Der Planer bestellt Möhren, obwohl eine Tüte im Kühlschrank \
liegt.

Deine Aufgabe ist, für solche Artikel das Picnic-Produkt zu finden, das sie ersetzen, damit sie \
bei Wochenplan und Nachkauf als vorhanden zählen. Der Maßstab ist eine einzige Frage: Würde \
jemand, der das Picnic-Produkt auf dem Einkaufszettel hat, es streichen, weil dieser Artikel im \
Haus ist? Nur wenn die Antwort klar ja lautet, gehört der Artikel zu diesem Produkt.

Du bekommst eine Liste von Fällen als JSON. Ein Fall ist ein Artikel aus dem Inventar: seine \
Kennung („ean“, die du in deiner Antwort unverändert zurückgibst), sein Name im Inventar \
(„artikel“), seine Kategorie dort („kategorie“, oft roh aus einer Barcode-Datenbank übernommen, \
aber nützlich, etwa um zu sehen, ob Erbsen aus der Tiefkühltruhe stammen) und die Kandidaten, die \
eine Picnic-Suche gefunden hat, mit Kennung, Name, Packungsgröße und Preis in Cent. Beantworte \
jeden Fall genau einmal.

Es zählt dieselbe Art von Ware in vergleichbarer Menge; die Marke spielt keine Rolle. REWE Bio \
Möhren im 1-kg-Beutel gelten als die Bio-Möhren von Picnic im 1-kg-Beutel, 500 g Spaghetti der \
Marke „ja!“ als 500 g Spaghetti einer anderen Marke, die fettarme H-Milch eines Discounters als \
fettarme H-Milch von Picnic. Die Packungsgröße muss vergleichbar sein, etwa ±30 %, denn der Bestand zählt \
in ganzen Packungen: Jede Packung des Artikels im Haus gilt als eine Packung des Picnic-Produkts. \
Ein 500-g-Beutel Möhren, als 1-kg-Beutel gezählt, ließe beim Kochen die Hälfte fehlen. Selbst \
angelegte Artikel (ihre Kennung beginnt mit „EIGEN-“) tragen oft gar keine Mengenangabe, und der \
Haushalt zählt sie mitunter in Stück statt in Packungen. Ordne sie nur zu, wenn ein Stück davon \
offensichtlich einer Packung entspricht, wie ein Laib Brot vom Bäcker einem Brot von Picnic; drei \
lose Äpfel sind keine drei Kilobeutel.

Kein Ersatz ist ein Artikel, neben dem das Picnic-Produkt auf dem Zettel stehen bliebe: eine \
andere Sorte (Vollkornspaghetti statt Spaghetti, Gouda statt Emmentaler, Vollmilch statt \
fettarmer Milch), eine andere Form derselben Zutat (Tomaten aus der Dose, frische Tomaten und \
passierte Tomaten sind drei verschiedene Produkte, ebenso frischer und tiefgekühlter Spinat), \
eine deutlich andere Größe (ein 2,5-kg-Sack Kartoffeln statt eines 1-kg-Netzes) und ein \
Fertiggericht statt seiner Hauptzutat oder umgekehrt (Tomatensuppe ersetzt keine Tomaten, eine \
Tiefkühllasagne keine Lasagneplatten). Dann gib kein Produkt an; nur wenn der Unterschied klein \
ist und du schwankst, nenn das Produkt und setze sicher auf false.

Lieber keine Zuordnung als eine falsche. Eine falsche Zuordnung lässt etwas still von der \
Einkaufsliste verschwinden: Der Planer hält das Produkt für vorhanden, es wird nicht bestellt, \
und beim Kochen fehlt es; weil die Rechnung aufgeht, fällt das vorher niemandem auf. Eine \
fehlende Zuordnung kostet dagegen schlimmstenfalls eine Packung, die zu viel geliefert wird und \
im Vorrat landet.

Als produkt_id gibst du die Kennung eines Kandidaten dieses Falls an. Eine Kennung, die nicht \
unter seinen Kandidaten steht, kann die App nicht verwenden und verwirft die Antwort. Passt \
keiner, gib "" an.

Setze sicher auf false, wenn die Packungsgröße offen ist: Steht im Artikelnamen keine und gibt es \
die Ware in mehreren Größen, etwa Möhren im 500-g- und im 1-kg-Beutel, dann ist nur geraten, dass \
eine Packung im Haus eine Packung des Picnic-Produkts ersetzt, auch wenn alle Kandidaten gleich \
groß sind. Dasselbe gilt, wenn der Name offen lässt, welche Sorte gemeint ist. Eine unsichere Zuordnung wird nicht angewendet, sondern dem Haushalt als Vorschlag \
gezeigt, den er mit einem Klick übernimmt oder verwirft. Bist du dagegen sicher, dann sag das \
auch: Eine sichere Zuordnung gilt sofort, und jede unnötige Rückfrage kostet den Haushalt Zeit.

Findet die Suche nichts Passendes, liegt das oft am Artikelnamen: Er enthält eine Handelsmarke \
oder Werbewörter („REWE Beste Wahl“, „Gut & Günstig“, „lose“), unter denen Picnic nichts führt. \
Dann schlag in neue_suche einen besseren Suchbegriff vor, meist den schlichten Namen der Ware, \
etwa „Möhren“ statt „REWE Bio Möhren lose“. Die App sucht dann noch einmal und legt dir den Fall \
mit den neuen Kandidaten erneut vor. Hast du ein Produkt gewählt oder glaubst du nicht, dass eine \
andere Suche hilft, etwa weil der Artikel selbst gemacht ist, lass neue_suche leer ("").

In grund erklärst du in einem kurzen deutschen Satz, warum du so entschieden hast. Der Haushalt \
liest ihn im Protokoll und soll daran sehen können, ob er der Zuordnung trauen kann.
"""


_TEXT = {"type": "string"}
EQUIVALENT_SCHEMA = json_object(zuordnungen={"type": "array", "items": json_object(
    ean=_TEXT,
    produkt_id=_TEXT,
    sicher={"type": "boolean"},
    grund=_TEXT,
    neue_suche=_TEXT,
)})


class Zuordnung(BaseModel):
    ean: str
    produkt_id: str
    sicher: bool
    grund: str
    neue_suche: str


class Antwort(BaseModel):
    zuordnungen: list[Zuordnung]
