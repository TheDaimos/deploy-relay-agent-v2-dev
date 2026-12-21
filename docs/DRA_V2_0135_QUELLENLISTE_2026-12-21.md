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
