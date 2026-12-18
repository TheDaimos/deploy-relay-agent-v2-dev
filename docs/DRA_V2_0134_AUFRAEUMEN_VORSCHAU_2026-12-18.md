# DRA V2 0.1.134 DEV – Vorschau beim Aufräumen

Datum: 18.12.2026
Branch: `feature/v2-10-inventory-operation-contract` (Basis `3f2dce6`, 0.1.133)
Status: DEV-Code lokal getestet; Betreiberabnahme auf VM109 ausstehend. Nur Oberfläche.

## Änderungen

- Während die Rückfrage „Retention X jetzt anwenden?“ offen ist, sind genau die Sicherungen des Probelaufs in der Liste markiert: roter Hintergrund mit rotem linkem Rand, Datum durchgestrichen, Kennzeichen „wird gelöscht“.
- Die Rückfrage nennt die Grenze: „Gelöscht wird bis einschließlich <Datum, Uhrzeit> (rot markiert)“ – das Datum der jüngsten Sicherung, die gelöscht würde.
- Das Projekt klappt dafür automatisch auf; die Liste springt so, dass die letzte verbleibende Sicherung direkt über der ersten markierten steht.
- Abbrechen, Ausführen oder das Öffnen der Lösch-Rückfrage hebt die Markierung auf. Die Markierung ist reine Anzeige; gelöscht wird weiterhin nur der vom Backend berechnete Plan.

## Tests

- JS: 3 von 6 Zeilen markiert, Grenze 17.11.2026 genannt, Abbrechen entfernt die Markierung.
- Im Browser bei 1280 px und 390 px geprüft.
- Lokal: alle Python-Tests OK, alle JS-Verhaltenstests PASS.

Keine FINAL-Version, keine PROD-Änderung.
