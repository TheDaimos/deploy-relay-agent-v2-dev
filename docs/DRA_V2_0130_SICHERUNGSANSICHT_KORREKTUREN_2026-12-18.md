# DRA V2 0.1.130 DEV – Sicherungsansicht: Scroll-Stabilität und kompakte Retention-Übersicht

Datum: 18.12.2026
Branch: `feature/v2-10-inventory-operation-contract` (Basis `3f40ba3`, 0.1.129)
Status: DEV-Code lokal getestet; Betreiberabnahme auf VM109 ausstehend. Nur Oberfläche.

## Befund aus der Abnahme von 0.1.129

- Die Liste sprang nach jedem Häkchen und bei jeder Hintergrundaktualisierung nach oben; das Ansicht-Dropdown schloss sich während Statusabfragen. Ursache: Der Panel-Inhalt wird bei jeder Aktualisierung vollständig neu aufgebaut.
- Die Übersicht „Backup & Retention“ brauchte je Projekt viel Höhe.

## Änderungen

- Bildlaufposition von Dialog und Sicherungsliste bleibt beim Neuaufbau erhalten.
- Hintergrundaktualisierungen werden zurückgestellt, solange das Ansicht-Dropdown oder ein Retention-Feld den Fokus hat; eigene Aktionen in der Sicherungsansicht rendern sofort.
- Ungespeicherte Retention-Eingaben gehen bei Hintergrundaktualisierungen nicht mehr verloren.
- „Backup & Retention“ kompakt: Kopfzeile mit Name, Repository und Belegung; darunter in einer Zeile „Backups [n] · Speichern · Retention aktivieren · Backups anzeigen“ (30 px hohe Bedienelemente, auf schmalen Geräten umbrechend).

## Tests

- JS: Hintergrund-Render wird bei fokussiertem Dropdown zurückgestellt, eigene Aktion rendert sofort; bestehende Sicherungsansicht-Tests unverändert grün.
- Lokal: 484 Python-Tests OK, alle JS-Verhaltenstests PASS; Darstellung bei 1280 px und 390 px geprüft.

Keine FINAL-Version, keine PROD-Änderung.
