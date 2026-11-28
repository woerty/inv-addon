# Scanner-Client

Läuft auf dem Barcode-Terminal (`scanner.local`, Raspberry Pi 3A+, 2,8" DPI-Panel).

    scanner.py            Einstiegspunkt, vom systemd-Dienst gestartet
    scannerlib/           die Logik
    scanner.conf          Konfiguration (Gerätepfade, Kalibrierung, Startmodus)
    tests/                unittest, läuft auf dem Gerät

Aufspielen:

    scp -r scannerlib scanner.py scanner.conf dstn@scanner.local:~/
    ssh dstn@scanner.local 'sudo systemctl restart scanner'

Tests:

    ssh dstn@scanner.local 'cd ~ && python3 -m unittest discover tests -v'

Lokal lassen sich die Tests ohne Gerät nur mit einer evdev-Attrappe und dem
passenden Schriftpfad starten; maßgeblich bleibt der Lauf auf dem Gerät.

## Füttern

Die Pfote in der Kopfleiste öffnet den Fütter-Bildschirm: oben die letzte
Fütterung und die Summen von heute, darunter die Futtersorte (die erste ist
vorgewählt), unten die Mengen dieser Sorte. Der Tipp auf eine Menge trägt
ein; danach steht 15 Sekunden lang eine Karte mit „Rückgängig“. Sorten,
Einheiten und Mengen werden in der Weboberfläche unter „Katzen“ gepflegt.
Zwischen den Katzen und zwischen Personen wird bewusst nicht unterschieden.
