# Recipe Assistant Add-on für Home Assistant

![Recipe Assistant](https://img.shields.io/badge/Recipe%20Assistant-v1.0-blue)

## 📌 Überblick
**Recipe Assistant** ist ein **Home Assistant Add-on**, das Vorrat, Wochenplan und Picnic-Einkauf verwaltet und einen **Assistenten mit Claude** mitbringt.  
Das Add-on enthält:
- 📝 **Kochvorschläge basierend auf deinem Inventar**
- 💬 **Assistent: Fragen zu Vorrat, Wochenplan, Picnic und Katzen, mit Vorschlägen zum Antippen**
- 🖼 **Generierung von Rezeptbildern (optional)**
- 🔗 **Direkte Integration in Home Assistant mit Webinterface**

---

## 🚀 Installation

### 1️⃣ **Home Assistant Add-on Store**
1. **Gehe zu `Einstellungen` → `Add-ons` → `Add-on Store`**
2. **Klicke auf die drei Punkte (`⋮`) oben rechts → `Repository hinzufügen`**
3. **Gib diese URL ein:**
   ```
   https://github.com/woerty/inv-addon
   ```
4. **Nach ein paar Sekunden sollte das Add-on erscheinen**
5. **Installiere und starte das Add-on**

### 2️⃣ **Sidebar aktivieren**
- **Aktiviere `Zeige in der Sidebar`**, um das Webinterface direkt zu öffnen.

---

## 🛠 Konfiguration
Dieses Add-on benötigt keine spezielle Konfiguration.  
Es läuft direkt nach der Installation.  
Falls du OpenAI nutzen möchtest, stelle sicher, dass du einen **API-Key** hast.

- **Speicherort der Datenbank:** `/data/inventory.db`
- **Port des Backends:** `5000`
- **Port des Frontends:** `8080`

Falls du Bilder generieren möchtest, kannst du diese Option im Frontend aktivieren oder deaktivieren.

- **`groomer_enabled`** (Standard: an) – schaltet die Pflege (siehe unten) ein oder aus. Ist sie
  aus, läuft im Hintergrund nichts und „Jetzt pflegen“ ist gesperrt; was sie früher getan hat,
  steht weiter auf der Seite „Pflege“ und lässt sich zurücknehmen.

---

## 🔗 Verbindung zu ass3 (optional)

Das Add-on kann seinen Vorrat mit **ass3** (persönliches Agentensystem) teilen.
Zwei Optionen schalten das ein; sind beide leer, bleibt alles wie bisher:

- **`ass3_url`** – Adresse des ass3-Servers, z. B. `https://bat.r8.wodv.de`
- **`ass3_token`** – der `INVENTORY_LINK_TOKEN` aus der `.env` von ass3

Das Add-on **ruft nur hinaus**: Es fragt ass3 per Long-Polling nach Befehlen
(`/api/inventory-link/commands`), schickt die Ergebnisse zurück und meldet
seinen Stand (Inventar mit Orten, Nachbestell-Regeln, Picnic-Korb, offene
Bestellungen und die Mahlzeiten von heute bis übermorgen). Zuhause wird kein
Port geöffnet; nichts im Add-on wartet auf Anfragen von ass3.
Zum Stand gehört auch der Verlauf der letzten 48 Stunden (Ein-/Austragen,
Änderungen, Nachbestellungen, mit Name und Menge vorher/nachher), damit ass3
z. B. gerade am Scanner Ausgetragenes noch findet.
Ebenfalls dabei sind die Katzen-Fütterungen der letzten 14 Tage, für das
Katzen-Board in ass3. Von dort lässt sich auch füttern und eine Fütterung
zurücknehmen; die Sorten mit ihren Mengen-Knöpfen gehen dafür im Stand mit.
Aus den Apps lässt sich der **Vorrat** führen: ein- und ausscannen, Sachen
ansehen, ändern, anheften und löschen, eigene Produkte anlegen, Orte und
Nachbestell-Regeln pflegen. Hat inzwischen jemand anderes dasselbe geändert,
wird nichts überschrieben, und ein wiederholter Scan bucht nicht doppelt.
Ist etwas knapp, legt das Add-on es kurz danach von selbst in den Picnic-Korb.
Auch der **Wochenplan** lässt sich aus den Apps bedienen: ansehen, Mahlzeiten
eintragen, ändern, kopieren und löschen, Vorschläge annehmen oder verwerfen und
Rezepte nachlesen. Dazu zeigen die Apps, was für den Plan noch fehlt, und legen
es auf Wunsch nach und nach in den Picnic-Korb. Der Plan selbst liegt nur im
Add-on.

Ausgeführt werden nur diese 41 Befehle:

| Befehl | Wirkung |
|---|---|
| `scan_in`, `scan_out` | Artikel 1–20× ein- oder austragen, genau wie der Scanner (inkl. Nachbestellen) |
| `item_get` | Eine Sache ansehen, mit Regel, Orten und Kategorien |
| `item_update`, `item_delete`, `item_create` | Sache ändern oder löschen, eigenes Produkt anlegen |
| `location_put`, `location_delete` | Ort anlegen, umbenennen oder löschen |
| `rule_put`, `rule_delete` | Nachbestell-Regel anlegen, ändern oder löschen |
| `cart_get` | Der Picnic-Korb, höchstens eine Minute alt |
| `cart_set` | Einen Artikel im Korb auf 0–50 Stück setzen, wenn noch so viele drin sind wie angezeigt |
| `cart_clear` | Den Korb leeren, wenn noch das drin ist, was angezeigt war |
| `cart_add` | Picnic-Artikel 1–20× in den Korb |
| `cart_remove` | Picnic-Artikel 1–20× aus dem Korb |
| `picnic_search` | Picnic-Suche, höchstens 8 Treffer |
| `slots_get`, `slot_set` | Lieferfenster ansehen, eins wählen |
| `orders_get` | Laufende Bestellungen und die letzten drei Lieferungen |
| `import_get`, `import_commit` | Eine gekommene Lieferung ansehen und einmal einbuchen; schon Gescanntes wird abgezogen |
| `groom_log_get`, `groom_log_action`, `groom_run` | Pflege-Liste ansehen, einen Eintrag übernehmen, verwerfen oder rückgängig machen, die Pflege starten |
| `cat_food_put`, `cat_food_delete` | Futtersorten der Katzen anlegen, ändern, löschen; das Fütter-Log bleibt |
| `refresh` | Stand sofort schicken, mit Korb und Bestellungen |
| `cat_feed`, `cat_unfeed` | Fütterung eintragen, zurücknehmen |
| `plan_week` | Wochenplan lesen, höchstens 14 Tage |
| `dishes_list`, `dish_get` | Gerichte auflisten, ein Rezept lesen |
| `plan_entry_add`, `plan_entry_update`, `plan_entry_copy`, `plan_entry_delete` | Mahlzeit eintragen, ändern, kopieren, löschen |
| `plan_proposals_accept`, `plan_proposals_discard` | Vorschläge annehmen, verwerfen |
| `needs_get` | Einkaufsbedarf für den Plan, höchstens 14 Tage |
| `needs_to_cart` | Bedarf im Hintergrund in den Korb legen, höchstens 40 Artikel |
| `cart_job_get` | Nachsehen, wie weit das ist |

**Bestellen (Checkout) ist absichtlich nicht möglich** – ass3 kann den Korb
füllen und ein Lieferfenster wählen, bestellt wird weiter im Add-on oder in
der Picnic-App. Bestellen und die Picnic-Anmeldung gehen nie über die
Apps. Abgelaufene,
unbekannte oder falsch aufgerufene Befehle werden abgelehnt, jeder Befehl
steht im Add-on-Log. Picnic wird dabei sparsam gefragt (Korb und
Bestellungen alle 30 min, nach einer Korbänderung und für den Bedarf);
Picnic-Befehle sind auf 40 in 10 min begrenzt, wobei jeder Artikel aus dem
Bedarf einzeln zählt.

---

## 📂 Daten & Backup

### 🔍 **Wo wird die Datenbank gespeichert?**
Deine **Rezept-Datenbank (`inventory.db`)** wird in einem **persistenten Home Assistant Verzeichnis** gespeichert:
```
/data/inventory.db
```

### 📤 **Datenbank exportieren**
Falls du deine Daten sichern möchtest:
```sh
sqlite3 /data/inventory.db -header -csv "SELECT * FROM inventory;" > /data/inventory_export.csv
```

### 📥 **Datenbank importieren**
Falls du eine Backup-Datenbank wiederherstellen möchtest:
```sh
sqlite3 /data/inventory.db < /data/backup.sql
```

---

## 🚀 Nutzung

1️⃣ **Rezeptvorschläge abrufen**
- Öffne das Add-on in Home Assistant
- Klicke auf "Rezeptvorschläge abrufen"
- Wähle ein Rezept aus der Liste

2️⃣ **Bilder für Rezepte generieren**
- Aktiviere oder deaktiviere den **"Bilder generieren"**-Schalter
- Falls aktiviert, wird ein passendes Rezeptbild erstellt

3️⃣ **Den Assistenten fragen**
- Menüpunkt „Assistent“, auf dem Handy unter „Mehr“; auf „Heute“ führt eine Zeile dorthin. Braucht den Anthropic-API-Schlüssel aus der Konfiguration, jede Antwort kostet etwas (der ungefähre Betrag steht darunter)
- Er kennt Vorrat und Verbrauch, Wochenplan und Gerichte, Nachkauf-Regeln, Katzenfutter, den Picnic-Korb und die Bestellungen: „Was kommt heute, was muss in den Kühlschrank?“, „Was müssen wir bald aufbrauchen?“, „Mach die Picnic-Bestellung fertig.“
- Von sich aus ändert er nichts. Was er vorschlägt, kommt als Karte (Warenkorb, Wochenplan, Bestand oder Nachkauf-Regel) und geschieht erst, wenn du sie antippst; „Verwerfen“ legt sie weg
- Die Karte für den Warenkorb sagt, was Picnic gerade nicht liefern kann und was schon im Korb liegt. Bestellen kann er nicht, das machst du danach selbst
- Die Antwort läuft weiter, wenn du die Seite verlässt. Gespräche bleiben gespeichert, bis du sie löschst

4️⃣ **Katzen füttern eintragen**
- Menüpunkt „Katzen“: Futtersorte und Menge antippen, fertig
- Dieselbe Eingabe gibt es am Scanner-Terminal hinter dem Pfoten-Knopf
- Sorten, Einheiten und die angebotenen Mengen stellst du unten auf der Seite ein

5️⃣ **Woche planen und dafür einkaufen**
- Menüpunkt „Wochenplan“: Gerichte aus der Liste rechts in die Woche ziehen (Frühstück, Mittag, Abend), verschieben per Ziehen, kopieren mit gedrückter Strg-Taste. Auf dem Handy lange drücken, dann ziehen
- Jeder Eintrag weiß, wer mitisst; die Personen-Chips oben zeigen die Woche einer einzelnen Person
- Bei einem Gericht bekommt jede Zutat ein Picnic-Produkt und die Packungen, die ein Gericht davon verbraucht (auch 0,5), oder gilt als Grundzutat, die nie gekauft wird
- „Einkauf“ rechnet für einen Zeitraum den Bedarf gegen Vorrat, Picnic-Korb und offene Bestellungen und legt die Auswahl in den Korb. Bestellt wird damit nichts – das passiert wie gewohnt auf der Picnic-Seite
- „Mit KI planen“: Wunsch eintippen, Claude legt Vorschläge gestrichelt in den Plan; einzeln oder gesammelt übernehmen oder verwerfen. Braucht den Anthropic-API-Schlüssel aus der Konfiguration

6️⃣ **Pflege: was die App von selbst erledigt**
- Im Hintergrund sucht die Pflege Picnic-Produkte zu neuen Zutaten, macht aus Einträgen ohne Gericht im Wochenplan Gerichte, gibt unbekannten Artikeln einen Namen, ordnet Ware aus anderen Läden einem gleichwertigen Picnic-Produkt zu („gilt als“, sie zählt dann im Einkauf und bei den Nachkauf-Regeln mit) und sortiert das Inventar in Kategorien. Dafür braucht sie den Anthropic-API-Schlüssel aus der Konfiguration; ohne ihn sucht sie nur Namen zu unbekannten Artikeln
- Menüpunkt „Pflege“: oben steht, wann zuletzt gepflegt wurde und was noch ansteht; „Jetzt pflegen“ startet sofort einen Durchgang. Darunter „Zu prüfen“: wo sie unsicher war, bestätigt „Passt“ eine Zuordnung, „Übernehmen“ wendet einen Vorschlag an und „Verwerfen“ lehnt ihn ab. Die Zahl am Menüpunkt zählt diese Punkte
- Alles, was die Pflege getan hat, lässt sich auf der Seite mit „Rückgängig“ zurücknehmen, und was du so zurückgenommen oder selbst eingestellt hast, fasst sie nicht wieder an
- Sie bestellt nie und fasst den Picnic-Korb nicht an; von Picnic benutzt sie nur die Suche
- Ein Artikel aus einem anderen Laden, der als Picnic-Produkt mit Nachkauf-Regel zählt, bleibt bei Menge 0 im Inventar stehen, statt zu verschwinden – genau wie die Picnic-Artikel selbst
- Im Gericht steht neben dem Picnic-Produkt einer Zutat „automatisch“, „bitte prüfen“ oder „wird zugeordnet“; im Einkauf markiert ein „?“ Produkte, bei deren Zuordnung die Pflege unsicher war, und „zählt mit:“ nennt die Ware aus anderen Läden im Vorrat. „Jetzt zuordnen“ startet dort gleich einen Durchgang für die Zutaten, die noch auf ein Picnic-Produkt warten, statt auf den nächsten zu warten; was offen bleibt, folgt später. Den Knopf gibt es nur, wenn die Pflege eingeschaltet und der Anthropic-API-Schlüssel eingetragen ist. Zutaten, zu denen sie nichts gefunden hat oder deren Produkt du entfernt hast, ordnest du von Hand mit „Zuordnen“ zu

---

## 🔧 Fehlerbehebung

### ❌ **Add-on erscheint nicht im Store**
Falls das Add-on nicht im Home Assistant Store auftaucht:
1. **Gehe zu `Einstellungen` → `Add-ons` → `Add-on Store`**
2. **Klicke auf "Repository hinzufügen" und gib die URL ein**
   ```
   https://github.com/woerty/inv-addon
   ```
3. **Falls das nicht hilft, starte Home Assistant neu:**
   ```sh
   ha supervisor restart
   ```

### ❌ **Kein Zugriff auf die Datenbank**
Falls die Datenbank nicht erreichbar ist:
- **Prüfe, ob die Datei existiert:**
  ```sh
  ls -l /data/inventory.db
  ```
- **Falls nicht, erstelle eine neue leere Datenbank:**
  ```sh
  sqlite3 /data/inventory.db "CREATE TABLE IF NOT EXISTS inventory (id INTEGER PRIMARY KEY, name TEXT, quantity INTEGER);"
  ```

---

## 🏆 Mitwirkende
- **[@woerty](https://github.com/woerty)** – Entwickler

Falls du Vorschläge hast oder mitarbeiten möchtest, erstelle einfach ein Issue oder einen Pull Request!

---

## 📜 Lizenz
Dieses Projekt ist unter der **MIT-Lizenz** lizenziert.

