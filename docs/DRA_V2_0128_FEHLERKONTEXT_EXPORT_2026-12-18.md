# DRA V2 0.1.128 DEV – Fehlerkontext in Diagnoseexport und Sammelstatus

Datum: 18.12.2026
Branch: `feature/v2-10-inventory-operation-contract` (Basis `cd9c7d5`, 0.1.127)
Umsetzung: Claude
Status: DEV-Code lokal vollständig getestet; Betreiberabnahme auf VM109 ausstehend.

## Befund

Das Selbstupdate 0.1.126 → 0.1.127 per Sammelupdate scheiterte mit `check_stage=inventory`, `error_code=source_invalid` **ohne** `error_detail`. Ursache der fehlenden Eingrenzung: Im Fehlerpfad von `BatchDeployment.prepare()` fehlte `inventory_transient_exhausted` in der Allowlist, obwohl Oberfläche und `preparation_failed()` den Code bereits kannten. Da alle anderen Inventarfehler mit Detail angezeigt worden wären, war es mit hoher Wahrscheinlichkeit eine nach drei Versuchen erschöpfte GitHub-/Netzstörung (z. B. Abfragegrenze ohne Projekt-Lesetoken).

Die beiden Export2Git-Dateien (`40a33112…`, `288f401c…`) enthielten nur die erfolgreiche schreibgeschützte Quellvorschau, keinen Hinweis auf den gescheiterten Sammellauf.

## Änderungen

- `batch_installation.py`: `inventory_transient_exhausted` wird im Sammelstatus als `error_detail` angezeigt; neues Feld `error_cause`.
- `v1_source_bridge.py`: feste Ursachenkennungen aus der zugrunde liegenden GitHub-/Netzausnahme – `github_rate_limited`, `github_forbidden`, `github_authentication`, `github_not_found`, `github_server_error`, `network_unavailable`, `unknown`. Keine Pfade, Antwortinhalte oder Zugangsdaten.
- Oberfläche: Sammelfehler zeigt zusätzlich „Ursache laut GitHub/Netz“ mit Handlungshinweis (z. B. Lese-Token hinterlegen).
- Diagnoseexport (`deployment/logs/export` und `deployment/logs/download`): neuer Block `snapshot.deployment_context` (Schema `dra-v2-deployment-context.v1`):
  - `batch`: Status, Fehlercode, Prüfschritt, Detail, Ursache, Projektkennung, Zähler (oder `null` wenn kein Sammellauf);
  - `jobs`: bis zu 8 letzte Installationsaufträge mit Typ, Projekt, Status, Phase, Fehlerfamilie, Zeitstempeln;
  - `github_read`: nur **ob** ein zentraler bzw. projektbezogener Lese-Token hinterlegt ist (boolesch, nie der Token).
  - Strikte Allowlists für jedes Feld; unbekannte Werte oder Zusatzfelder lassen den Export fehlschlagen statt Freitext zu übernehmen. Die Wiederholungswarteschlange prüft den Block beim Neuladen erneut.
  - Exportgrenze von 8 KiB auf 16 KiB angehoben.

## Tests

- Neu `tests/test_v2_export_failure_context.py` (7 Tests): Einbettung und erneute Prüfung in der Warteschlange, unveränderter Export ohne Kontext, Ablehnung von Freitext/Token-ähnlichen Werten/Pfaden/Zusatzfeldern, `batch: null`, Ursachenkennungen je GitHub-Fehlerklasse, Verwerfen unbekannter Ursachen, Allowlist im Sammelpfad.
- Lokal: **484 Python-Tests OK**, alle JS-Verhaltenstests PASS, Syntax- und Budgetprüfungen bestanden.

## Betreiberabnahme (VM109, zusammen mit 0.1.127)

1. Nach Installation zeigt ein erneut fehlschlagender Sammellauf „Weitere Eingrenzung“ und „Ursache laut GitHub/Netz“.
2. „Logs → Export“ erzeugt eine Datei mit `deployment_context`; darin `github_read.projects[].configured` passend zum hinterlegten Lese-Token, kein Token-Inhalt.
3. Mit hinterlegtem Projekt-Lesetoken läuft die Inventarprüfung des Selbstupdates durch.

Keine FINAL-Version, keine PROD-Änderung.
