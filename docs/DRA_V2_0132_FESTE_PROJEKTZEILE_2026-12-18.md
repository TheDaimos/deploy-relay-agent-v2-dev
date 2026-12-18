# DRA V2 0.1.132 DEV – Feste Projektzeile in der Sicherungsliste

Datum: 18.12.2026
Branch: `feature/v2-10-inventory-operation-contract` (Basis `8cca317`, 0.1.131)
Status: DEV-Code lokal getestet; Betreiberabnahme auf VM109 ausstehend. Nur Oberfläche (CSS).

## Änderung

- Die Projektzeile (Häkchen, Name, Größe · Anzahl, Retention, Speichern) bleibt beim Scrollen durch die Sicherungen eines aufgeklappten Projekts oben in der Liste stehen. Erreicht man das nächste Projekt, schiebt dessen Zeile die vorherige hinaus. Gilt in der Gesamtansicht und in der Einzelansicht eines Projekts.
- Die feste Zeile hat einen deckenden Hintergrund und einen leichten Schatten, damit darunter laufende Zeilen nicht durchscheinen.

## Tests

- Im Browser geprüft (1280 px und 390 px): nach Scrollen um 900 px steht die Zeile „Gewitterradar“ bündig am oberen Listenrand.
- Lokal: alle Python-Tests OK, alle JS-Verhaltenstests PASS.

Keine FINAL-Version, keine PROD-Änderung.
