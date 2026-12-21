# Planung: Vorschau hängt in laufender Sitzung (Schritt 2/4) – 2026-12-21
Autor: Christian Köhler · Analyse: Claude · Status: geplant, nicht umgesetzt (nächster DRA-Schritt)

## Befund (Christian, Companion App, DRA 0.1.134)
- „Vorschau berechnen“ (2/4) muss oft 3–5× geklickt werden; Ladeanzeige ≥ 2 min; Installationsfreigabe (3/4) erscheint nicht.
- Export während der Ladeanzeige (Project-Log-And-Export, ID 681ccfaac6eddc492f38554fe5ddc020, 00:34:40Z): `jobs: []`, letzter Quelllauf 00:23:56Z (Erfolg, 4,5 s). ⇒ Klick kam nie als neuer Serverlauf an bzw. wurde still abgewiesen.
- App geschlossen + neu geöffnet ⇒ „Sitzung übernehmen“ ⇒ Schritt 3/4 sofort verfügbar. ⇒ Serverzustand korrekt, laufende Sitzung erhält Status/Bedienrecht nicht.
- Hinweis: `installation_enabled: false` im Quell-Diagnoseexport ist eine feste Konstante (source_diagnostics.py), keine Sperre.

## Vermutete Ursache
Companion-App im Hintergrund ⇒ WebSocket-Abriss/Neuverbindung ⇒ Panel verliert Bedienrecht (Controller) bzw. Status-Polling/Abo; Serverablehnung (`controller_required`) wird nicht sichtbar, Ladeanzeige läuft weiter.

## Umsetzung (klein, Regel 8: UI besitzt keine kritischen Abläufe)
1. `visibilitychange`/`connection-status` (HA `hass.connection` „ready“): Serverstand neu laden, offene Vorschau-/Installationsaufträge wiederfinden, Sitzung übernehmen anbieten.
2. Jede Ablehnung (`controller_required`, `not_permitted`, `confirmation_failed`) beendet die Ladeanzeige und zeigt Grund + Knopf „Sitzung übernehmen“.
3. Watchdog: kein Serverfortschritt nach 15 s ⇒ Status aktiv abfragen; fertiger Lauf wird übernommen statt neu gestartet; sonst Hinweis mit Stufe.
4. Diagnose: Zeitstempel Klick → Annahme → Fertig im Export (redigiert).
5. Tests: Abriss während Vorschau, Ablehnung ohne Bedienrecht, fertiger Lauf nach Neuverbindung (Node-Panel-Tests wie test_v2_countdown.js).
