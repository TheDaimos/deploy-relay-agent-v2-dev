# DRA V2 – Git-Tree-Limit blockiert GewitterRadar-Einzelvorschau

Stand: 2026-12-08. Diagnose und Grenzwerterhöhung im DEV-Quellcode dokumentiert; CI- und HA-Echttest bleiben gesondert abzunehmen.

## Symptom

DRA V2 0.1.126 DEV zeigt bei der GewitterRadar-Einzelvorschau:
- „Quellprüfung konnte nicht abgeschlossen werden · Auftrag“
- „Quellstand noch nicht geprüft“
- Deployment bleibt bei Schritt 1/4.

Betroffene GitHub-Quelle: `TheDaimos/gewitterradar`, Branch
`feature/v4.14-monitored-areas`, Commit
`27b3996779dc0411fae33da84da39763f3d5a6b3` (V4.14.46).

## Nachvollzogene Ursache

`custom_components/deploy_relay_v2_dev/source_preflight.py` setzt:
- `MAX_TREE = 3000`
- `MAX_FILES = 1000`
- `MAX_BYTES = 150 * 1024 * 1024` (150 MiB).

`inspect_tree()` lehnt `len(entries) > MAX_TREE` **vor** der
Filterung auf manifestverwaltete Installationsquellen ab.

Der GitHub-Tree dieses Commits (Tree-SHA
`c2538f8f175de74a93cdd28d0dce6793f13edd24`) enthält
**3.006 Einträge**, `truncated: false`, also sechs mehr als zulässig.
Dies erklärt den Abbruch im Codepfad. Ein HA-Diagnoseprotokoll mit
exaktem Fehlercode liegt noch nicht vor.

GitHub API:
`GET /repos/TheDaimos/gewitterradar/git/trees/c2538f8f175de74a93cdd28d0dce6793f13edd24?recursive=1`

Die vollständige Tree-Auswertung:
- Repository: 3.006 Einträge, 2.834 Dateien (Blobs)
- Manifestverwalteter Integrationspfad `custom_components/gewitterradar/`:
  **336 Einträge, davon 309 Dateien und 27 Unterverzeichnisse**
- Zu installierende Dateigröße: **67.222.936 Bytes = ca. 64,11 MiB**
- Gesamte Blob-Größe des Repository-Trees: ca. 481,11 MiB;
  **dies ist keine Installationsgröße**.

`deploy-relay.json` des Commits enthält nur eine Gruppe:
`source: custom_components/gewitterradar` →
`target: custom_components/gewitterradar` (`replace_directory`).
Andere Repositorybereiche (artwork, docs, dashboard, tests usw.) werden
nicht installiert.

Die zuvor von 32 auf 150 MiB angehobene DRA-V2-Quellgrößengrenze
ist weiterhin vorhanden; sie ist **nicht** das 3.000-Einträge-Limit.

## Entscheidung und Umsetzung im DEV-Zweig

Im DEV-Code umgesetzt: **10.000 vollständige Git-Tree-Einträge**
und **3.000 installierbare Dateien** (Commits `cc1d493`, `b4a0663`).
Eine gesonderte **500-MiB-Repository-Verarbeitungsgrenze** bleibt ein Architekturvorschlag,
getrennt vom eigentlichen Installationsbudget. 500 MiB sollen
**nicht** stillschweigend 500 MiB Installationsberechtigung bedeuten.
Für den Installationsumfang gelten weiterhin manifestgesteuerte und
serverseitige Schutzlimits (nun max. 3.000 Dateien,
150 MiB und ein gegebenenfalls engeres Manifestlimit).

Gesamten Tree auf `truncated: false` und Ressourcenbudget prüfen,
aber die Installationsdatei- und Byte-Limits nur auf manifestverwaltete
Quellgruppen anwenden. Symlink/Submodule, Pfad-Traversal, geschützte
Ziele, SHA-Pinning, Freigabe und V1-Sicherung/Rollback unverändert absichern.
Im UI konkrete Fehlerstufe und Zahlen anzeigen statt nur „Auftrag“.

## Regression und Abnahme

1. Genau dieser GewitterRadar-Commit mit 3.006 Tree-Einträgen, aber
   309 Installationsdateien muss bei ansonsten gültiger Quelle die
   Einzelvorschau bestehen.
2. >10.000 Tree-Einträge bzw. `truncated: true` kontrolliert ablehnen.
3. >3.000 **Installationsdateien** oder Überschreitung der erlaubten
   **Installationsbytes** kontrolliert ablehnen.
4. Nicht verwaltete Dateien dürfen Installationslimits nicht verbrauchen;
   Repository-Prüfbudget bleibt separat durchgesetzt.
5. Unsichere Pfade, Symlinks, Submodule und Zielüberschneidungen ablehnen.
6. Git-Ref und vollständigen Commit absichern; Einzel-/Sammelvorschau
   auf Konsistenz prüfen.
7. UI liefert verständlichen Fehlercode mit Ist-/Soll-Grenze.
8. HA-DEV-Echttest Desktop, Android, iPad vor Freigabe.

Suchbegriffe: **GewitterRadar**, **Git Tree Size**, **MAX_TREE**,
**3006 vs 3000**, **tree_budget_exceeded**, **source_preflight**,
**500 MiB**, **10000**, **DRA V2 0.1.126**, **Einzelupdate**.

Dieses Dokument hält Diagnose, Codeänderung und noch ausstehende Abnahme fest. Die reinen Grenzwertänderungen sind kein Nachweis einer erfolgreichen HA-Installation.
