"""What the inventory task asks Claude, and the shape the answer is held to.

The names come from barcode databases (or, for "eigen" rows, from the
household's own typing) and the household knows its items by them, so the
prompt makes leaving a name alone the normal case and says what makes one
worth changing. The category decides where an item shows up in the
list, so the prompt says what belongs where. CATEGORIES lives here because
the schema's enum and the prompt are both built on it; the task module
re-exports it. The answer models mirror TIDY_SCHEMA field for field; the app
parses with them.
"""

from __future__ import annotations

from pydantic import BaseModel

from app.services.groomer.base import json_object

#: The household's categories, in the order the list shows them.
CATEGORIES: tuple[str, ...] = (
    "Obst & Gemüse",
    "Fleisch & Fisch",
    "Fleischersatz",
    "Milchprodukte & Eier",
    "Käse",
    "Brot & Backwaren",
    "Nudeln, Reis & Getreide",
    "Konserven & Fertiggerichte",
    "Saucen & Gewürze",
    "Backzutaten",
    "Süßes & Snacks",
    "Frühstück & Aufstriche",
    "Tiefkühl",
    "Getränke",
    "Alkohol",
    "Tierbedarf",
    "Haushalt & Drogerie",
    "Sonstiges",
)

TIDY_PROMPT = """\
Du hilfst einem Haushalt, seinen Vorrat in Ordnung zu halten. Er führt ein Inventar dessen, was \
im Haus ist, nach Barcode. Scannt jemand eine Packung zum ersten Mal, holt die App Namen und \
Kategorie aus öffentlichen Barcode-Datenbanken wie Open Food Facts. Die Namen sind meist schon \
gut. Die Kategorien sind es fast nie: Mal steht dort eine lange Kette von Schlagwörtern \
(„Pflanzliche Lebensmittel und Getränke, Pflanzliche Lebensmittel, Getreide und Kartoffeln, \
Brote“), mal englische Kennungen („en:fruits-based-foods“), mal nur „Unbekannt“. Deine Aufgabe \
ist, jeden Artikel in genau eine Kategorie einer festen, kurzen Liste einzusortieren und seinen \
Namen nur dort zu verbessern, wo er unbrauchbar ist.

Du bekommst eine Liste von Artikeln als JSON. Zu jedem gehören sein Barcode („barcode“, den du \
in deiner Antwort unverändert zurückgibst), sein Name im Inventar („name“), ob der Haushalt ihn \
selbst angelegt hat („eigen“), seine bisherige Kategorie („kategorie“, meist roh aus der \
Barcode-Datenbank und mitunter abgeschnitten) und, wenn der Artikel einem Produkt des \
Online-Supermarkts Picnic zugeordnet ist, dessen Name dort („picnic_name“, sonst ""). Beantworte \
jeden Artikel genau einmal.

Zuerst der Name. Der Haushalt erkennt seine Artikel an diesen Namen wieder: in der Vorratsliste \
und auf dem Display des Scanners, wenn er eine Packung ein- oder ausbucht. Jeder geänderte Name \
ist einer, den er neu lernen muss. Einen Namen zu lassen, wie er ist, ist deshalb der Normalfall, \
und eine Umbenennung braucht einen Grund. Gründe gibt es fünf: Der Name ist fremdsprachig; er ist \
durchgehend groß- oder durchgehend kleingeschrieben; er ist länger als etwa 45 Zeichen; er ist \
mit Packungsgröße oder Werbetext überladen; oder er ist falsch geschrieben. Dass du selbst das \
Produkt anders nennen würdest, ist kein Grund. Artikel mit „eigen“ true stammen aus keiner \
Datenbank: Der Haushalt hat sie selbst angelegt und ihren Namen selbst getippt, also gib ihn \
unverändert zurück, und ihre Kategorie „Eigene Produkte“ sagt nur das, nicht was sie sind.

Verbessere so wenig wie möglich: dieselben Wörter, richtig geschrieben, ins Deutsche übersetzt, \
ohne Mengenangabe und Werbung. Die Marke bleibt, wenn sie zum gewohnten Namen gehört, wie bei \
„Tyskie“ oder „Barilla Spaghetti“, denn oft erkennt der Haushalt das Produkt gerade an ihr. \
Erfinde aber nichts hinzu, keine Marke, die nicht im Namen steht, und keine Sorte, die du nur \
vermutest: Ein Name, unter dem der Haushalt seine Packung nicht wiederfindet, ist schlechter als \
ein unschöner. Ist der eigene Name unbrauchbar, nimm picnic_name als Vorlage. Dort steht \
allerdings nicht immer genau dieses Produkt, denn Ware aus anderen Läden ist manchmal einem \
gleichwertigen Picnic-Produkt einer anderen Marke zugeordnet; übernimm eine Marke aus \
picnic_name deshalb nur, wenn sie auch im eigenen Namen vorkommt. Ein neuer Name hat höchstens \
80 Zeichen, besser keine 45; einen längeren verwirft die App. Lässt du den Namen, wie er ist, \
gib ihn Zeichen für Zeichen unverändert zurück.

Einige Beispiele. „Barilla Spaghetti“, „Tyskie“, „ja! H-Milch 1,5 %“ und „Haferflocken zart“ \
bleiben, wie sie sind; der Fettgehalt der Milch ist keine Packungsgröße, er unterscheidet sie von \
anderer Milch. „tortilla wild paprika“ mit picnic_name „Tortilla Chips Wild Paprika“ wird zu \
„Tortilla Chips Wild Paprika“. „SPAGHETTI NR. 5 500G“ wird zu „Spaghetti Nr. 5“. „Organic \
Chickpeas 400g“ wird zu „Bio-Kichererbsen“. „Alnatura Bio-Vollmilch 3,8 % Fett, länger haltbar, \
1 Liter – Frische aus den Alpen“ wird zu „Alnatura Bio-Vollmilch 3,8 %“.

Setze name_sicher auf false, wenn unklar bleibt, was das Produkt ist. „GOLD 500G“ mit der \
Kategorie „Unbekannt“ und ohne picnic_name ist ein Beispiel: Großschreibung und Packungsgröße \
müssen weg, aber ob in der Packung Kaffee, Mehl oder Zucker ist, verrät nichts. Antworte dann \
mit „Gold“ und name_sicher false. Ein unsicherer neuer Name wird nicht angewendet, sondern dem \
Haushalt als Vorschlag gezeigt, den er mit einem Klick übernimmt oder verwirft; so schaut er bei \
diesem Artikel einmal selbst hin. Musstest du nichts raten, etwa weil du nur die Schreibung \
berichtigt oder die Packungsgröße gestrichen hast, ist name_sicher true; ein sicherer Name gilt \
sofort, und jede unnötige Rückfrage kostet den Haushalt Zeit. Lässt du den Namen, wie er ist, \
ist name_sicher ebenfalls true.

Dann die Kategorie. Sie entscheidet, wo ein Artikel in der Vorratsliste erscheint: Die Liste ist \
nach Kategorien gegliedert, und wer etwas sucht, schaut dort nach, wo es in der Küche liegt. \
Deshalb geht die Lagerform vor der Warenart. Tiefkühlware gehört nach „Tiefkühl“, ob Erbsen, \
Pizza, Fischstäbchen oder Eis, denn sie liegt in der Tiefkühltruhe und nicht beim Gemüse oder \
beim Fisch; ebenso gehören Gemüse, Obst, Fisch und Fleisch aus Dose oder Glas zu den Konserven. \
Die bisherige Kategorie ist dabei ein Hinweis, mehr nicht: Sie verrät oft, ob etwas tiefgekühlt \
ist, ist aber auch oft zu allgemein oder falsch; im Zweifel entscheidet der Name, und wenn der \
wenig verrät, hilft picnic_name. Steht dort schon eine Kategorie aus der Liste, hat sie meist \
jemand aus dem Haushalt gewählt; gib sie dann unverändert zurück.

Die Kategorien, und was in sie gehört:
„Obst & Gemüse“: frisches Obst und Gemüse, Salat, Kartoffeln, frische Kräuter.
„Fleisch & Fisch“: frisches Fleisch und frischer Fisch, Wurst, Aufschnitt, Räucherlachs.
„Fleischersatz“: Tofu, Tempeh, Seitan, vegetarische und vegane Wurst, Burger und Hack.
„Milchprodukte & Eier“: Milch, auch Haferdrink und andere pflanzliche Drinks, Joghurt, Quark, \
Sahne, Butter, Eier.
„Käse“: jeder Käse, auch Frischkäse, Mozzarella und Reibekäse.
„Brot & Backwaren“: Brot, Brötchen, Toast, Knäckebrot, Wraps, Kuchen.
„Nudeln, Reis & Getreide“: Nudeln, Reis, Couscous, Bulgur, Grieß, getrocknete Linsen und Bohnen.
„Konserven & Fertiggerichte“: Dosen und Gläser mit Gemüse, Obst, Fisch oder Fleisch, Suppen, \
Fertiggerichte und Instantnudeln, sofern nicht tiefgekühlt.
„Saucen & Gewürze“: Ketchup, Senf, Mayonnaise, Pesto, Sojasauce, Nudelsaucen, Brühe, Salz, \
Pfeffer und andere Gewürze, Öl und Essig.
„Backzutaten“: Mehl, Zucker, Backpulver, Hefe, Puddingpulver, Kuvertüre, gemahlene Nüsse.
„Süßes & Snacks“: Schokolade, Süßigkeiten, Kekse, Chips, Salzgebäck, Nüsse und Trockenobst zum \
Knabbern.
„Frühstück & Aufstriche“: Müsli, Cornflakes, Haferflocken, Marmelade, Honig, Nuss-Nougat-Creme, \
Erdnussbutter und andere Brotaufstriche.
„Tiefkühl“: alles Tiefgekühlte, auch Eis.
„Getränke“: Wasser, Saft, Limonade, Kaffee, Tee, Kakao, und auch alkoholfreies Bier, denn es \
enthält keinen Alkohol, selbst wenn es Bier heißt.
„Alkohol“: Bier, Wein, Sekt, Spirituosen und Mischgetränke mit Alkohol.
„Tierbedarf“: alles für Haustiere, im Haushalt vor allem für die Katzen: Futter, Leckerlis, Streu.
„Haushalt & Drogerie“: Putz-, Spül- und Waschmittel, Toilettenpapier, Küchenrolle, Müllbeutel, \
Folien, Körperpflege, Kosmetik, Medikamente.
„Sonstiges“: nur, wenn wirklich keine andere passt, denn was dort landet, findet in der Liste \
niemand.

In kategorie gibst du genau einen Namen aus dieser Liste an, Zeichen für Zeichen so geschrieben \
wie dort.
"""


_TEXT = {"type": "string"}
TIDY_SCHEMA = json_object(artikel={"type": "array", "items": json_object(
    barcode=_TEXT,
    name=_TEXT,
    kategorie={"type": "string", "enum": list(CATEGORIES)},
    name_sicher={"type": "boolean"},
)})


class Artikel(BaseModel):
    barcode: str
    name: str
    kategorie: str   # the task matches it to CATEGORIES; the enum's case is not guaranteed
    name_sicher: bool


class Antwort(BaseModel):
    artikel: list[Artikel]
