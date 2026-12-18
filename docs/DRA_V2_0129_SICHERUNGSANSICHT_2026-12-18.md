# DRA V2 0.1.129 DEV – Sicherungsansicht: Gesamtansicht, Projektansicht, Retention je Zeile

Datum: 18.12.2026
Branch: `feature/v2-10-inventory-operation-contract` (Basis `e5795cd`, 0.1.128)
Umsetzung: Claude, nach vom Betreiber freigegebenem Entwurf (Design-Canvas „DRA V2 Sicherungsansicht – Entwurf“)
Status: DEV-Code lokal getestet; Betreiberabnahme auf VM109 ausstehend. Nur Oberfläche, kein Backend-Wechsel.

## Umfang

- **Ansicht-Dropdown** oben in der Sicherungsansicht: „Gesamtansicht – alle Projekte“ oder ein einzelnes Projekt (inkl. Sicherungsordnern ohne Projekteintrag).
- **Gesamtansicht als Baum**: je Projekt eine Kopfzeile mit Auswahlhäkchen, Aufklapp-Pfeil, Name, Belegung · Anzahl (· Reste) und **Retention-Feld mit Speichern**. Alle Projekte starten **eingeklappt**; die Sicherungsliste eines Projekts wird erst beim Aufklappen gelesen.
- **Projektansicht**: Retention-Feld oberhalb der Liste, darunter die Sicherungen.
- **Sicherungszeile** (beide Ansichten): Häkchen · Datum, Uhrzeit · Größe · „Neueste“ in der ersten Zeile; darunter Zweig · Commit (10 Zeichen) · Kennung. Versionen vorher → nachher als Tooltip.
- **Mehrfachauswahl projektübergreifend**: „Alle auswählen“ (lädt nicht aufgeklappte Projekte nach), Projekt-Häkchen, „Neueste einbeziehen“, „Ausgewählte löschen (Anzahl · Größe)“ mit Bestätigung. Löschen erfolgt je Projekt mit eigenem, bestätigtem Backend-Aufruf; Fehler eines Projekts werden einzeln gemeldet.
- **Einstieg**: Button „Sicherungen“ im Hauptbereich öffnet bei Sammelupdate die Gesamtansicht, bei gewähltem Projekt dessen Ansicht. Im Dialog „Backup & Retention“ neuer Button „Alle Sicherungen anzeigen“; Rückweg „Aufbewahrung & Einstellungen“.
- Responsiv: auf schmalen Geräten brechen Kopfzeile, Retention-Feld und Kennungen um; kein horizontales Scrollen.

Unverändert: Schutzregeln (neueste geschützt, laufende Installation sperrt Löschen, alles-oder-nichts je Projekt), automatisches Aufräumen nur per Projekt-Häkchen.

## Tests

- `tests/test_v2_countdown.js`: Gesamtansicht eingeklappt ohne Listenabruf, Aufklappen lädt genau ein Projekt, Zeilenformat, Retention-Feld, „Alle auswählen“ über eingeklappte Projekte mit Schutz der neuesten, zweistufiges Löschen mit einem Aufruf je Projekt, Wechsel per Dropdown, „Neueste einbeziehen“.
- Lokal: 484 Python-Tests OK, alle JS-Verhaltenstests PASS; Darstellung bei 1280 px und 390 px im Browser geprüft.

## Betreiberabnahme (VM109, gebündelt mit 0.1.127/0.1.128)

1. Sammelupdate gewählt → „Sicherungen“ öffnet die Gesamtansicht, alle Projekte eingeklappt, Summen plausibel.
2. GewitterRadar aufklappen, Retention ändern und speichern; Wert erscheint auch unter „Aufbewahrung & Einstellungen“.
3. Projektübergreifend auswählen und löschen; Belegung sinkt.
4. Auf Android/iPad: Zeilen brechen sauber um.

Keine FINAL-Version, keine PROD-Änderung.
