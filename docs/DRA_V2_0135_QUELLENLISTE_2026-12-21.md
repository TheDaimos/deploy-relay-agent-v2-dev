# DRA V2 0.1.135 – Lesbare Quellenliste (2026-12-21)
Autor: Christian Köhler · Umsetzung: Claude · Arbeitszweig `claude/dra-recommended-source` (Basis `feature/v2-10-inventory-operation-contract`, 0.1.134)

**Anlass:** Christian konnte in der Auswahl „Git-Zweig oder Tag“ den richtigen Eintrag nicht erkennen (viele Arbeitszweige, alte Tags, keine Markierung).

**Änderung (nur Darstellung, keine Logik):**
- Die Empfehlung aus `deploy-relay-channel.json` steht als erste Gruppe „Empfohlen (Projektvorgabe)“ mit ★.
- Übrige Einträge gruppiert: „Weitere Zweige (Entwicklung)“ und „Tags“.
- Quellauflösung, Commit-Bindung, Vorschau und Installation unverändert (Regel 5).

**Tests:** `tests/test_v2_source_choices.py` (+1), Versionsmarker 0.1.134 → 0.1.135 in Code und Tests; `test_v2_countdown.js` grün.
**Offen (nicht umgesetzt):** Versionsnummer je Eintrag (erfordert Lesen des Manifests pro Ref – Netzlast, eigener Schritt).
**Rückfall:** 0.1.134 auf `feature/v2-10-inventory-operation-contract`.

## Nachtrag 2026-12-24 – Installationsvorbereitung (Schritt 2/4)
Autor: Christian Köhler · Umsetzung: Claude · Freigabe Christian 24.12. („8 Dateien gleichzeitig“)

**Befund:** WSP 3.8.59 (384 verwaltete Dateien) ließ sich nicht vorbereiten: „Vorbereitung fehlgeschlagen“, danach erneut Schritt 1 → 2/4. Die Vorschau prüft nur den Git-Baum (≈ 3 s), die Vorbereitung lädt dagegen jede Datei des festen Commits, hasht und prüft sie – bisher strikt nacheinander. Bei ≈ 0,3 s je Datei überschreitet das die feste Grenze von 120 s. Grund wurde weder angezeigt noch protokolliert.

**Änderungen (Version bleibt 0.1.135, gebündelt mit der Quellenliste):**
- Neues V2-Modul `parallel_source_inventory.py`: identisches Ergebnis wie die V1-Engine, aber bis zu **8 Dateien gleichzeitig**. Größen- und Dateilimits werden vor dem ersten Download reserviert, jede Datei wird weiterhin vollständig gelesen, gehasht und gegen die angekündigte Größe geprüft. Die übernommene V1-Engine bleibt **unverändert** (Byte-Gleichheitsprüfung grün).
- `deployment/prepare`: Zeitlimit **600 s** statt 120 s; eigener Fehlercode `preparation_timeout`.
- Feste, redigierte Gründe statt Sammelmeldung (z. B. „Zeitlimit überschritten“, „Unvollständiger früherer Installationsvorgang – Prüfung nötig“, „GitHub antwortet beim Laden der Dateien nicht zuverlässig“); zusätzlich als Warnung im HA-Protokoll (ohne Pfade, Tokens oder Inhalte).
- Oberfläche zeigt den Grund: „Vorbereitung fehlgeschlagen: <Grund>. Keine Dateien wurden geändert.“ und kündigt „bis zu 10 min“ an.
- Test `tests/test_v2_parallel_source_inventory.py`: gleiches Ergebnis wie V1-Engine, höchstens 8 gleichzeitige Downloads, Limits vor Download, Abbruch aller Downloads bei Lesefehler.

**Offen:** reale Abnahme auf VM109 (WSP 3.8.59 vorbereiten); Fix „Ladeanzeige hängt nach Verbindungsabbruch“ weiterhin geplant (siehe Planungsdokument 2026-12-21).
