# DRA V2: Eigenupdate als echtes Einzelupdate (Anforderung / Architektur)

Stand: 2026-12-08. Status: angefordert; noch nicht als funktionsfähig auf HA abgenommen.

## Erwartetes Bedienverhalten

- DRA V2 ist ein normal auswählbares Projekt in Deployment.
- Quellenprüfung und Vorschau für DRA V2 bleiben im **Einzelprojekt-Workflow**; keine überraschende Weiterleitung auf die Sammelupdate-Projektauswahl.
- Nutzer sieht installierte Version, neue Version, gewählten Ref, vollständigen Commit, Dateidifferenzen und installierbaren Status.
- Nach ausdrücklicher Checkbox-Freigabe reicht ein Klick auf „Geprüftes Einzelupdate installieren“; kein zusätzliches natives Browser-confirm.
- Installation läuft serverseitig weiter, auch wenn Frontend oder HA-Verbindung während Eigenupdate neu aufgebaut wird.
- Nach erfolgreicher Installation Neustartpflicht für Python-Backend, mit gesonderter Neustartfreigabe. Kein selbst ausgelöster HA-Neustart.
- Alle anderen Projekte einschließlich GewitterRadar bleiben unberührt.
- Bereits aktiver oder vorbereiteter Installationsauftrag blockiert die Duplikatannahme eindeutig, mit nachvollziehbarem Fehlerstatus.

## Recherchierter Ist-Zustand (Code)

`frontend/lab.js::_openSingleSelfUpdate(project)` führt bei Auswahl von DRA V2 `_batchRunSelected = new Set([project.repository])`, `_mainBatchMode=true`, dann `_prepareMainBatch()` aus. Die Oberfläche wechselt damit faktisch in die Sammelansicht.

`batch_installation.py::prepare` lässt 1 bis 8 Projekte zu, nutzt `prepare_frozen_v1_source()` und prüft Eigenupdateidentität, exaktes Target und `home_assistant_restart`. Die Software kann also technisch einen Ein-Projekt-Auftrag sicher über die V1-basierte Engine vorbereiten. Der Self-Update-Schutz verlangt keine Kombination mit anderen Projekten.

`source_preflight.py` mit früherem `MAX_TREE=3000` ist **nicht** das direkte Ein-Projekt-Eigenupdate-Hindernis: Batch-Prepare verwendet stattdessen `v1_source_bridge.py`. GewitterRadar muss nicht aktualisiert werden, damit DRA V2 selbst installiert werden kann.

`deploy-relay.json` für DRA V2 deklariert `max_files=51`, `max_uncompressed_bytes=3145728`. Stand 2026-12-08: unter `custom_components/deploy_relay_v2_dev/` 51 Blobs / 898321 Bytes; damit ist das Manifest-Dateilimit **exakt erreicht**. Bereits die nächste neue Integrationsdatei würde eine Selbstupdatevorbereitung wegen des engen Manifestlimits blockieren. Empfehlung: kontrollierte Reserve (z.B. 3000 Dateien und weiterhin begrenzte Bytes), ohne globale Sicherheitsgrenzen aufzuheben. Die manifestbasierte Zahl ist eine eigene Grenze unabhängig von `source_preflight.MAX_FILES`.

`frontend/lab.js::_prepareMainBatch()` zeigt beim Fehler meist nur zusammengefasste Codes; der aktuelle Export2Git-Diagnosetyp `READ_ONLY_TEST` umfasst nur Quellenprüfung und nicht die konkrete Batch-Prepare-Fehlerursache.

## Umsetzungsvorgaben

1. **Bedienoberfläche entkoppeln:** Eigenupdate als Einzelprojekt darstellen; intern darf die bestehende sichere Ein-Projekt-Batch-Engine als Transaktionsmechanismus wiederverwendet werden. Es darf keine eigenständige unsichere Self-Write-Route entstehen.
2. **Manifestreserve prüfen:** Die aktuelle Obergrenze von exakt 51 Dateien ist technisch fragil. Neue Grenzwerte müssen zu bestehenden serverseitigen Limits passen; keine pauschale Aufhebung.
3. **Fehlertransparenz:** Export2Git muss auch Batch-Prepare/Start mit `project_key`, `check_stage`, `error_code` (allowlisted), `operation_id`, Status und anonymisiertem Zeitstempel erfassen, niemals Token/Secrets.
4. **Versionsidentität:** Exakter Git-SHA/Ref und Dateidifferenz sind maßgeblich; allein identische SemVer darf keine echte Änderung als „aktuell“ vortäuschen. Eine neue DEV-Version mit passendem Manifest bleibt wünschenswert.
5. **Sicherheit:** Schutz gegen Doppelstarts, Controller-Übernahme, Prüfdigest, Einmal-Challenge, sichere V1-Backup/Recovery und Self-update-last-Verhalten beibehalten.
6. **Regression:** Einzel-DRA-V2-Auswahl → genau ein Projekt vorbereitet → Prüfdialog → Checkbox → ein Installationsauftrag. Keine anderen Projekte. Ein Fehler während Prepare liefert klaren Status + Export. Android/iPad/Desktop prüfen. HA-Echttest vor Freigabe.

## Referenzen

- `custom_components/deploy_relay_v2_dev/frontend/lab.js`: `_openSingleSelfUpdate`, `_prepareMainBatch`, `_startMainBatch`
- `custom_components/deploy_relay_v2_dev/batch_installation.py`: `prepare`, `_verify_self_update_plan`
- `custom_components/deploy_relay_v2_dev/v1_source_bridge.py`
- `deploy-relay.json`
- `docs/diagnostics/DRA_V2_GIT_TREE_LIMIT_GEWiTTERRADAR_2026-12-08.md`

**Dieser Text ist eine Anforderung und nachvollziehbare Bestandsaufnahme, nicht die Behauptung, dass das HA-Selbstupdate schon funktioniert.**
