# DRA V2 0.1.136 – Multicore-Paket für die Installationsvorbereitung (2026-12-24)
Autor: Christian Köhler · Umsetzung: Claude · Freigabe Christian 24.12. („Ja gerne, kannst du noch mehr optimieren?“, „multicore … mit in die Exports“)

Baut auf 0.1.135 auf (Quellenliste, 8 parallele GitHub-Lesevorgänge, Zeitlimit 600 s, sichtbarer Fehlergrund).

## 1. Arbeitsbudget wirkt (Einstellungen → Betrieb)
| Modus | GitHub-Lesevorgänge gleichzeitig | Prozesse für unabhängige Gruppen | `worker_budget_enforced` |
|---|---|---|---|
| `sequential` (Standard) | 8 (wie 0.1.135) | bis 4 (wie bisher) | `false` |
| `controlled` | 2 × eingestellte Prozesse, 8–16 | eingestellte Prozesse, höchstens 4 und höchstens verfügbare Kerne | `true` |

Die Prozessgrenze 4 der parallelen Vorschau bleibt (bestehender Test). Projekte mit nur einer Gruppe (WSP, WeatherRouter) nutzen für den lokalen Vergleich weiter den V1-Weg; der dauert dort unter 1 s. Die Zeit steckt im Laden von GitHub – dort setzt 0.1.135/0.1.136 an.

## 2. Geprüfter Blob-Cache (nur Arbeitsspeicher, bis HA-Neustart)
Eine Datei wird nur dann nicht erneut geladen, wenn GitHub sie im exakten Commit mit **derselben Git-Blob-ID und Größe** listet **und** diese Blob-ID zuvor durch Herunterladen und Nachrechnen von Gits eigener Blob-Prüfsumme bewiesen wurde. Gespeichert werden nur Blob-ID → SHA-256 und die von V1 extrahierten Versionsmarker, keine Dateiinhalte. Ergebnis identisch zu einem kalten Lauf (Test). Wirkung: Nach einer Vorbereitung lädt die nächste Version nur noch geänderte Dateien (WSP 3.8.55 → 3.8.59: 27 statt 384).

## 3. Messwerte im Diagnoseexport (`deployment_context`)
- `resources`: Modus, eingestellte Prozesse, verfügbare Kerne, tatsächlich genutzte Lesevorgänge/Prozesse, `worker_budget_enforced`.
- `preparations` (letzte 8 Vorbereitungen): Projekt, Ergebnis (`success|failed|timeout`), fester Grundcode, Zeitpunkt, Gesamtdauer, Dauer GitHub-Inventur und lokaler Vergleich, Dateien, davon geladen / aus Cache, genutzte Lesevorgänge/Prozesse, Kerne.
- Strikt allowlisted (nur Zahlen und feste Codes, keine Pfade, Tokens, Inhalte); unbekannte Felder oder Codes lassen den Export scheitern statt Rohdaten durchzulassen. Zusätzlich je Vorbereitung eine INFO-Zeile im HA-Protokoll.

## 4. Unverändert
Übernommene V1-Engine byte-gleich; nur ein laufender Lesejob gleichzeitig; keine Schreibfreigabe-Änderung.

## Tests
`tests/test_v2_multicore_preparation_0136.py` (Arbeitsbudget je Modus, Cache lädt nur geänderte Blobs, unbewiesene Blob-ID wird nie gecacht, Export-Allowlist), `tests/test_v2_parallel_source_inventory.py`. Gesamt 502 Tests grün. Bestehende Tests unverändert.

## Offen
Reale Abnahme VM109; „Ladeanzeige hängt nach Verbindungsabbruch“ (Plan 2026-12-21).
