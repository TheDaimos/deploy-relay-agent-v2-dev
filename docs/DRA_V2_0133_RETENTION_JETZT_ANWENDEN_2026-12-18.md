# DRA V2 0.1.133 DEV – Retention jetzt anwenden („Aufräumen“)

Datum: 18.12.2026
Branch: `feature/v2-10-inventory-operation-contract` (Basis `7680937`, 0.1.132)
Status: DEV-Code lokal getestet; Betreiberabnahme auf VM109 ausstehend.

## Zweck

Die automatische Retention läuft nur nach einer erfolgreichen Installation. Zum Verproben (z. B. 40 → 25 → 10) wendet „Aufräumen“ die **gespeicherte** Retention eines Projekts sofort an – mit derselben Engine-Funktion (`prune_project_backups`), die später automatisch läuft.

## Ablauf

1. Knopf **Aufräumen** in der Projektzeile der Sicherungsansicht (neben Speichern). Ist im Feld ein ungespeicherter Wert, kommt der Hinweis „Retention erst speichern, dann aufräumen“.
2. Probelauf `backups/rotation_plan` (löscht nichts) → Rückfrage: „N vorhanden · X werden gelöscht (Volumen) · R bleiben“, plus Hinweis auf unberührte nicht zuordenbare Ordner. Knopf „Ja, X löschen · Volumen freigeben“.
3. `backups/rotate` mit `confirm` und den erwarteten IDs. HA rechnet den Plan unter der Sicherungssperre neu; weicht er ab (Bestand geändert), wird **nichts** gelöscht („Bestand hat sich geändert – Liste neu laden“). Gesperrt während einer laufenden Installation des Projekts.

## Regeln

- Gelöscht werden die ältesten gültigen Sicherungen; laufende Transaktionen werden übersprungen.
- Nicht zuordenbare Ordner (ohne Metadaten) bleiben unberührt – auch bei der automatischen Retention. Sie lassen sich nur manuell löschen.
- Retention 3–100 wie bisher. Unabhängig von „Retention aktivieren“: der Knopf wirkt nur auf Klick.

## API

- `deploy_relay_v2_dev/backups/rotation_plan` (`project_folder`, `retain`) → `remove_ids`, `remove_bytes`, `count`, `keep_count`, `orphan_count`
- `deploy_relay_v2_dev/backups/rotate` (`project_folder`, `retain`, `expected_ids`, `confirm`) → zusätzlich `removed`, `freed_bytes`
- Beide nur für Administratoren; WebSocket-Befehle insgesamt 58.

## Tests

- Python: Plan nennt die ältesten samt Volumen ohne zu löschen; bestätigter Lauf löscht genau den Plan, Reste bleiben; geänderter Bestand → Abbruch ohne Löschung; laufende Transaktion übersprungen; Grenzen 3/100; nichts zu tun.
- JS: Rückfrage mit Anzahl und Volumen; Plan allein löscht nichts; Ausführung mit `confirm` und erwarteten IDs; Abschlussmeldung.
- Im Browser bei 1280 px und 390 px geprüft.

Keine FINAL-Version, keine PROD-Änderung.
