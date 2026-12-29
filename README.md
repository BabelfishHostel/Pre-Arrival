# Pre-Arrival

Verschickt automatisch Informationsmails an Gäste, die in den nächsten Tagen im Hostel anreisen.

## Ablauf

1. Das PMS (ASSD) schickt täglich per Cronjob eine CSV mit den Anreisen in 3 Tagen an ein Postfach.
2. Der **Ingest-Job** (`src/run_ingest.py`) holt die Mail ab und liest die CSV in die SQLite-Datenbank.
3. Der **Versand-Job** (`src/run_send.py`) verschickt die Mails an fällige Gäste und protokolliert sie in `mail_log`.
4. Der **Tagesjob** (`src/run_daily.py`) führt beides nacheinander aus und ist für den Cronjob gedacht.
5. Der **Kurzmail-Job** (`src/run_kurzmail.py`) informiert Gäste, die am Anreisetag buchen, über die Mittagsschließung (siehe unten).

## Ordnerstruktur

    src/      alle Programme (.py) und src/templates/ (PreArrival_DE.html, PreArrival_EN.html)
    tests/    Tests
    conf/     .env (echte Konfiguration, nicht im Git) und .env.example (Vorlage)
    data/     Datenbank, Downloads, Vorschau, Lock-File (Inhalt nicht im Git)
    docs/     Dokumentation

Relative Pfade in der `.env` (z. B. `DB_PATH=data/pre_arrival.sqlite`) gelten ab der Projektwurzel, also dem Ordner über `src/`. Es ist unabhängig davon, aus welchem Ordner ein Skript gestartet wird.

## Dateien in src/

| Datei | Zweck |
|---|---|
| `db.py` | Schema (`import_log`, `arrivals`, `mail_log`, `kurzmail_log`), Verbindung, Löschfrist |
| `buchungsmail.py` | liest Buchungsbenachrichtigungen (OTA und Website) |
| `run_kurzmail.py` | Kurzmail-Job: Postfächer lesen, prüfen, senden |
| `csv_import.py` | CSV-Import, auch per Kommandozeile nutzbar |
| `imap_anhang_abruf.py` | IMAP-Abruf des Anhangs |
| `run_ingest.py` | Ingest-Job: Postfach abrufen, importieren, aufräumen |
| `run_daily.py` | Tagesjob für den Cronjob: Ingest, dann Vorschau oder Versand, mit Lock und Healthcheck |
| `run_send.py` | Versand-Job (Trockenlauf, Testversand, live) |
| `render.py` | Vorlage füllen: Blöcke, Anrede, Datums-/Betragsformate |
| `rezeption.py` | Winterregel der Rezeption (Weiche PAUSE / DURCHGEHEND), gilt für Pre-Arrival-Mail und Kurzmail |
| `events.py` | Veranstaltungen aus dem Google Sheet, mit Fallback |
| `graph_mail.py` | Versand über Microsoft Graph `sendMail` (HTML + Text) |
| `db_status.py`, `imap_diagnose.py` | Diagnose (Datenbankstand ohne Personendaten, Postfach-Prüfung) |

`requirements.txt` (Abhängigkeit `msal` für OAuth2) liegt in der Projektwurzel.

## Einrichtung

Python 3.9 oder neuer. Für das klassische IMAP-Login reicht die Standardbibliothek. Für Microsoft 365 (OAuth2) zusätzlich `pip install -r requirements.txt`.

    cp conf/.env.example conf/.env      # ausfüllen
    python src/run_ingest.py

Der Ingest-Job holt alle ungelesenen CSV-Mails ab, importiert sie, verschiebt sie nach "Verarbeitet", löscht die heruntergeladene CSV und entfernt Gäste nach Ablauf der Aufbewahrungsfrist. Bei einem Fehler endet er mit Exit-Code 1 und lässt die Mail ungelesen. Das gilt auch, wenn eine Zeile mehr gefüllte Felder hat als die Kopfzeile Spalten (z. B. fehlt `Paylink` in der Kopfzeile). Zeilen ganz ohne E-Mail-Adresse werden übersprungen und als Hinweis im Log gezählt. Eine CSV nur mit Kopfzeile gilt als Tag ohne Anreisen.

Einen einzelnen Import ohne Postfach testen:

    python src/csv_import.py data/pre_arrival.sqlite beispiel.csv

Als Cronjob auf dem NAS (ASSD schickt die CSV um 06:00 Uhr), stündlich von 06:15 bis 11:15, damit eine verspätete Mail noch am selben Tag verarbeitet wird:

    15 6-11 * * * cd /pfad/zu/Pre-Arrival && python3 src/run_daily.py >> data/daily.log 2>&1

`run_daily.py` startet erst den Ingest, dann je nach `SEND_MODUS` entweder die Vorschau (Standard, es wird nichts gesendet; HTML-Dateien landen in `VORSCHAU_DIR` und werden nach `VORSCHAU_TAGE` Tagen gelöscht) oder den echten Versand (`live`). Beide sind idempotent, ein Lock-File verhindert parallele Läufe. Mit `HEALTHCHECK_URL` in der `.env` wird nach jedem erfolgreichen Lauf mit Import von heute ein Ping gesendet; bleibt er aus, schlägt Healthchecks.io Alarm.

## Versand

    python src/run_send.py --vorschau data/vorschau # Trockenlauf: HTML-Vorschauen, nichts wird gesendet
    python src/run_send.py --test-an ich@example.de # alle fälligen Mails an eine Testadresse, kein Protokoll
    python src/run_send.py --live                   # echter Versand, Protokoll in mail_log

Fällig sind Anreisen von heute bis heute + `SEND_TAGE_VORHER`, und nur für Gäste, die im letzten CSV-Import stehen (wer dort fehlt, wurde storniert oder verschoben und bekommt keine Mail). Ist der letzte Import älter als `MAX_IMPORT_ALTER_TAGE` (Standard 0 = nur von heute), sendet `--live` nichts und endet mit Fehler. Pro Gast wird die Mail nur einmal gesendet (`mail_log`). Fehler werden bis zu 3-mal wiederholt; ein beim Senden abgebrochener Eintrag wird nie automatisch wiederholt (kein Doppelversand). Der Zahlungsbereich erscheint, wenn die CSV einen `Paylink` enthält; ohne Paylink erscheint er nur bei komplett bezahlten Buchungen („Deine Buchung ist bereits komplett bezahlt.“, ohne Button). Der Nichtanreise-Satz unterscheidet Direktbuchung (Kanal `EGB`/leer) und OTA-Buchung (alle anderen Kanäle: Stornierung über die Plattform). Der Einleitungssatz: `Schon_eingegangen` > 0 → Rest, sonst `Vorausdatum_1` gesetzt oder Kanal `EGB` mit Rate `FLEX` → Anzahlung, sonst Gesamtzahlung. Aus der CSV-Spalte `room` entsteht im Kasten „Deine Buchung“ eine Tabelle mit Leistungen (Zimmer, Frühstück, Rabatt, Portal-Abzug) und Gesamtbetrag; ist die Spalte leer oder unlesbar, entfällt sie (`src/leistungen.py`). Der Frist-Satz zur kostenfreien Stornierung (letzter kostenfreier Tag = Anreise − `STORNO_TAGE` − 1, Standard also 3 Tage vor Anreise) richtet sich nach dem Versandtag. Sprache kommt aus der Spalte `Sprache` (D/E), nur ohne Spalte gilt die PLZ-Regel. Die Buchungsnummer kommt aus der Spalte `Buchungsnummer`.

## Kurzmail am Anreisetag

Wer nach dem CSV-Export für denselben Tag bucht, steht in keiner CSV. Der Job liest die Buchungsbenachrichtigungen von heute und schickt eine zweisprachige Kurzmail (Vorlage `src/templates/Kurzmail.html`): Rezeption heute 14–18 Uhr geschlossen, Check-in 18–22 Uhr.

Er läuft nur November bis März, Sonntag bis Donnerstag, 8 bis 18 Uhr (das Skript prüft das selbst):

    */15 8-17 * 1-3,11,12 0-4 cd /pfad/zu/Pre-Arrival && python3 src/run_kurzmail.py >> data/kurzmail.log 2>&1

Befehle:

    python3 src/run_kurzmail.py --pruefe-zugriff          # Postfächer und Ordner testen
    python3 src/run_kurzmail.py --muster ich@example.de   # Mustermail ohne Buchung
    python3 src/run_kurzmail.py --immer                   # Vorschau auch außerhalb des Zeitfensters
    python3 src/run_kurzmail.py --test-an ich@example.de  # heute fällige Mails an Testadresse

**Postfächer** (nur lesend): `info@` Posteingang (Website-Buchungen), `booking@` Posteingang (OTA) und der Monatsordner `<Jahr>/<MM>_<Monat>`, in den die Mails verschoben werden. Gibt es den Monatsordner auch in `info@`, wird er mitgelesen. Die Lese-App (`AZURE_*`) braucht Zugriff auf beide Postfächer:

    Add-MailboxPermission -Identity "booking@babelfish-hostel.de" -User <ObjectId des Service Principals> -AccessRights FullAccess

**Gesendet wird nur, wenn:** Benachrichtigung von heute (ab `KURZMAIL_AB_UHRZEIT`, Standard 05:00), Echtheitsprüfung bestanden (OTA: SPF, DKIM, DMARC; Website: DMARC), Anreise heute, heutige CSV importiert, Gast steht nicht darin (Adresse bzw. Buchungsnummer), nicht storniert, nicht auf der Ausnahmeliste, noch keine Kurzmail. Eine Änderung auf Anreise heute zählt wie eine Neubuchung. Nicht auswertbare Benachrichtigungen lösen im Live-Modus einmalig eine Warn-Mail an `SEND_ABSENDER` aus.

**Grenzen:** Wer schon eingecheckt hat, kann die Mail trotzdem bekommen. Stornos von Website-Buchungen werden nicht erkannt (kein Beispiel). Buchungen vor 8 Uhr (stehen meist schon in der CSV) und nach 17:45 Uhr, freitags, samstags und April bis Oktober bekommen keine Kurzmail.

**Betriebsart:** `KURZMAIL_MODUS=vorschau` (Standard) oder `live`, unabhängig von `SEND_MODUS`. Protokoll in `kurzmail_log` (Schema v9), Löschfrist wie bei den übrigen Gästedaten. `SEND_KOPIE_AN` gilt auch hier.

## Check-in-Tabelle der Pre-Arrival-Mail (Weiche)

Die Mail zeigt nur den Anreisetag des Gasts: links die Ankunftszeit, rechts was dann geht. Zwei Blöcke in der Vorlage, genau einer bleibt stehen (Regel in `src/rezeption.py`, maßgeblich ist der **Anreisetag**, nicht der Versandtag):

| Zustand | Wann | Block |
|---|---|---|
| PAUSE | Anreisetag 1. November bis 31. März **und** Sonntag bis Donnerstag (Rezeption 14–18 Uhr geschlossen) | `checkin_pause` |
| DURCHGEHEND | sonst (Sommer jeden Tag, Winter Freitag/Samstag): Rezeption 8–22 Uhr | `checkin_durchgehend` |

* Platzhalter `{{anreise_lang}}`: Wochentag und Datum ohne Jahr ("Mittwoch, 30. Dezember" / "Wednesday, 30 December").
* Bei mehreren Pfaden einer Buchung gilt die erste Anreise.
* Fehlt das Anreisedatum, bricht `render_html` mit `ValueError` ab: die Mail geht nicht raus (keine Rückfall-Tabelle, der CSV-Import lässt solche Zeilen ohne Datum ohnehin nicht zu).
* Die Kurzmail nutzt dieselbe Regel (`MONATE_IM_FENSTER`, `TAGE_IM_FENSTER` stammen aus `rezeption.py`). Ändern sich die Zeiten, nur dort ändern und die Texte der Vorlagen anpassen.
* Der Zahlungshinweis zum Self-Check-in steht nur in der Variante `zahlung_gesamt`.
* Test: `test_checkin_weiche` in `tests/test_send.py`.

## Tests

    python tests/test_send.py
    python tests/test_csv_import.py beispiel.csv
    python tests/test_run_ingest.py
    python tests/test_kurzmail.py

## Betrieb auf dem NAS

Der Code wird auf dem Laptop entwickelt und zu GitHub gepusht. Das NAS holt ihn per `git pull`.
Die SQLite-Datei liegt auf dem NAS und darf nur von Prozessen genutzt werden, die auf dem NAS selbst laufen, nicht über eine Netzfreigabe von mehreren Rechnern.

## Datenschutz

Im Repository liegen weder Datenbanken noch CSV-Dateien noch Zugangsdaten. Gästedaten werden nach 30 Tagen nach Abreise gelöscht (`loesche_alte_gaeste()` in `db.py`).
