# DRA V2 0.1.131 DEV – Bereichsauswahl per Pfeil und Löschen in Paketen

Datum: 18.12.2026
Branch: `feature/v2-10-inventory-operation-contract` (Basis `dd92dfa`, 0.1.130)
Status: DEV-Code lokal getestet; Betreiberabnahme auf VM109 ausstehend. Nur Oberfläche.

## Änderungen

- **Pfeil ↓ neben jedem Auswahlhäkchen**: markiert diese Sicherung und alle älteren darunter im selben Projekt (Liste neueste zuerst; Reste ohne Metadaten stehen am Ende und zählen mit). Sind ab dieser Zeile bereits alle markiert, hebt ein erneuter Klick die Markierung ab hier abwärts auf. Darüberliegende Markierungen bleiben unberührt. Der Pfeil ist blau, wenn ab dieser Zeile alles markiert ist. Die neueste Sicherung bleibt ohne „Neueste einbeziehen“ geschützt. Funktioniert per Touch (kein Umschalt-Klick nötig).
- **Löschen in Paketen**: Eine Auswahl wird je Projekt in Pakete zu höchstens 100 Sicherungen zerlegt und nacheinander mit je eigener Bestätigung an HA gesendet; Fortschritt „Paket x von n · y von z gelöscht“. Jedes Paket ist auf HA alles-oder-nichts; schlägt ein Paket fehl, stoppt der Lauf und meldet, was gelöscht ist und was ausgewählt bleibt. Das Backend-Limit (200 je Anfrage) bleibt unverändert als Schutz.

## Tests

- JS: Pfeil bei Zeile 10 von 250 markiert 240; erneuter Klick auf eine vollständig markierte Teilliste hebt sie auf; neueste bleibt geschützt; 249 Sicherungen werden als 100/100/49 gelöscht.
- Im Browser geprüft: Klick auf den Pfeil schaltet nicht zusätzlich das Häkchen derselben Zeile, Bildlaufposition bleibt erhalten; Darstellung bei 1280 px und 390 px.
- Lokal: 484 Python-Tests OK, alle JS-Verhaltenstests PASS.

Keine FINAL-Version, keine PROD-Änderung.
