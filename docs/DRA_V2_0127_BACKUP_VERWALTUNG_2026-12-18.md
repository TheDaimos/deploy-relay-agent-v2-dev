# DRA V2 0.1.127 DEV – Sicherungsverwaltung: Übersicht, Liste, Löschen, optionales Aufräumen

Datum: 18.12.2026
Branch: `feature/v2-10-inventory-operation-contract` (Basis `bac7c58`, 0.1.126)
Umsetzung: Claude (ChatGPT diese Woche nicht verfügbar)
Status: DEV-Code lokal vollständig getestet; Betreiberabnahme auf VM109 ausstehend.

## Befund

Auf HA-DEV belegte `/config/deploy_relay_v2_dev/backups` **8,4 GB** (GewitterRadar 5,1 GB, WSP 2,8 GB, WeatherRouter 0,5 GB). Ursache: Die Retention im Dialog „Backup & Retention“ wurde nur gespeichert (`backups_deleted: 0`), die Liste „Verfügbare Backups anzeigen“ war fest deaktiviert. Die V1-Engine-Funktionen `list_project_backups()` und `prune_project_backups()` waren übernommen, aber in V2 nirgends aufgerufen. Da der Ordner in `/config` liegt, wanderte jeder Stand zusätzlich in jedes HA-Backup (DEV-Backups ~9 GB).

## Umfang 0.1.127

**Backend – neues Modul `backup_manager.py`** (nur V2-Sicherungsbereich, alle Dateioperationen im Executor):

- `project_inventory()`: gültige Sicherungen (neueste zuerst) mit Datum, Versionen, Ref/Commit, Wiederherstellbarkeit und **tatsächlicher Plattenbelegung**; zusätzlich „nicht zuordenbare Reste“ (Ordner ohne gültige `backup.json`, z. B. abgebrochene Deploys).
- `summary()`: Anzahl und Belegung je Projektordner, Gesamtbelegung, Sicherungsordner ohne Projekteintrag.
- `delete_backups()`: löscht **genau die gewählten** Sicherungen oder gar nichts.
- `rotate()`: behält die neuesten N gültigen Sicherungen über die geprüfte V1-Funktion `prune_project_backups()`; Reste werden nie automatisch gelöscht.

**WebSocket (alle `require_admin`):**

| Befehl | Zweck |
|---|---|
| `backups/summary` | Anzahl + Belegung je Projekt (nur lesend) |
| `backups/list` | Sicherungsliste eines Projektordners (nur lesend) |
| `backups/delete` | Löschen, nur mit `confirm: true`, optional `include_newest` |
| `projects/auto_prune` | Automatisches Aufräumen je Projekt ein/aus |

**Projektkatalog:** neues optionales Feld `auto_prune` (Standard **aus**); bestehende Kataloge laden unverändert.

**Automatisches Aufräumen:** nur nach **erfolgreich abgeschlossener** Installation und nur, wenn für das Projekt aktiviert. Läuft unter derselben Sperre wie das manuelle Löschen.

**Oberfläche:**

- Retention-Dialog je Projekt: Anzahl Sicherungen, belegter Speicher, Anzahl nicht zuordenbarer Reste, Häkchen „Nach erfolgreicher Installation automatisch auf diese Anzahl aufräumen“, Gesamtbelegung, Button „Belegung aktualisieren“.
- „Verfügbare Backups anzeigen“ aktiv: Liste mit Häkchen pro Sicherung, „Alle auswählen“, „Neueste Sicherung einbeziehen“, „Ausgewählte löschen (Anzahl · Größe)“ mit zweiter Bestätigung, Abschnitt „Nicht zuordenbare Reste“.
- Der bisher deaktivierte Button „Sicherungen“ im Hauptbereich öffnet direkt die Liste des gewählten Projekts.

## Sicherheitsregeln

1. Die **neueste gültige Sicherung** eines Projekts ist geschützt; nur mit ausdrücklichem Häkchen „Neueste Sicherung einbeziehen“ löschbar.
2. Während einer laufenden Installation desselben Projekts ist Löschen gesperrt; Sicherungen laufender V1-Transaktionen sind nie löschbar.
3. Unbekannte, doppelte oder unzulässige Kennungen (Pfadangaben, Sonderzeichen) lehnen die **gesamte** Anfrage ab, bevor etwas gelöscht wird.
4. Symlinks oder aus `/config` herausführende Pfade im Sicherungsbereich werden abgewiesen (Pfadauflösung über die geprüften V1-Helfer).
5. Löschen braucht Admin-Rechte und eine eigene Bestätigung; parallele Lösch-/Aufräumvorgänge sind über `backup_lock` ausgeschlossen.
6. V1-Sicherungen und V1-Datenordner werden nicht angefasst.

## Tests

- Neu `tests/test_v2_backup_management.py` (14 Tests): Inventar mit Größen und Resten, nicht zugeordnete Ordner, Löschen/Freigabe, Schutz der neuesten Sicherung (inkl. Alles-oder-nichts), Ablehnung unzulässiger Kennungen und Projektordner, laufende Transaktion, Löschen von Resten, Symlink-Abwehr, Rotation inkl. Schutz der Reste und laufender Transaktionen, `auto_prune`-Katalogfeld inkl. Altbestand, WebSocket- und Hook-Verträge.
- Neu in `tests/test_v2_countdown.js`: Verhaltenstest des Dialogs (Statistik, Liste, Auswahl, Schutz der neuesten Sicherung, zweistufige Bestätigung, Löschmeldung).
- Lokal: **477 Python-Tests OK**, alle JS-Verhaltenstests PASS, `compileall` und `node --check` ohne Fehler, Prüfungen aus `v2-version-parity.yml` und `v2-source-budget.yml` bestanden.

**Mitkorrigierte, bereits auf `bac7c58` veraltete Prüfungen** (nicht durch 0.1.127 verursacht):

- `test_v2_source_preflight.py` enthielt literale `\n` in Zeile 247 (SyntaxError, Modul wurde nicht geladen).
- `test_v2_dev_lab_isolation.py` erwartete `max_files: 51`, obwohl `bac7c58` bewusst 3000 reserviert.
- `v2-source-budget.yml` prüfte noch `MAX_FILES = 1000` / `MAX_TREE = 3000`; Code nutzt 3000 / 10000.
- Zählerprüfungen der WebSocket-Befehle von 52 auf 56 angepasst.

## Gebündelte Betreiberabnahme (VM109)

1. DRA-V2-Selbstupdate auf 0.1.127; Oberfläche und HA-Laufzeit zeigen 0.1.127.
2. „Backup & Retention“: Anzahl und Belegung je Projekt plausibel (GR ≈ 5,1 GB, WSP ≈ 2,8 GB, WR ≈ 0,5 GB); alle Häkchen „automatisch aufräumen“ stehen auf aus.
3. GewitterRadar-Liste öffnen: Einträge mit Datum/Versionen, neueste als „Neueste“ markiert und nicht anwählbar.
4. Einige alte Sicherungen auswählen → Löschen → Bestätigung → Meldung mit freigegebener Größe; Liste und Übersicht aktualisiert.
5. „Alle auswählen“ prüft alle außer der neuesten; mit „Neueste Sicherung einbeziehen“ ist auch sie wählbar.
6. Optional: automatisches Aufräumen für das Test-Repo einschalten, Retention 3, zwei Test-Deploys → es bleiben 3 Sicherungen.

Erwartung bei Fehlern: Meldung im Dialog, keine Teil-Löschung. Nicht getestete Realfälle gelten nicht als bestanden.

## Offen / Vorschlag

- Ablage der DRA-Sicherungen außerhalb von `/config`, damit sie nicht in HA-Backups landen (eigene Entscheidung nötig).
- Wiederherstellen direkt aus der Liste (`restore_project_backup()` der V1-Engine ist vorhanden, in V2 noch nicht angebunden).

Keine FINAL-Version, keine PROD-Änderung.
