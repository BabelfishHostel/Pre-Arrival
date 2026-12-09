#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
csv_import.py - Liest die tägliche Anreise-CSV des PMS in die Datenbank.

Erwartetes Format (Stand Beispieldatei): Semikolon, UTF-8, Kopfzeile,
Datum als 'TT.MM.JJ HH:MM'. Spalten werden über ihre Überschrift gelesen,
nicht über die Position; zusätzliche Spalten werden ignoriert.

Verhalten:
    * Dieselbe Datei (gleicher SHA-256) wird nie zweimal verarbeitet.
    * Je RegNummer genau ein Gast; erneute Importe aktualisieren ihn.
    * Zeilen ganz ohne E-Mail-Adresse (z. B. Buchung vor Ort oder am Telefon)
      werden übersprungen und nur als Hinweis gezählt, nicht als Fehler.
    * Steht in einer Zeile ein ';' im Feld Strasse (genau ein Feld zu viel, danach passt die
      Spalte Email), werden die Spalten korrigiert und die Zeile normal importiert.
    * Hat eine einzelne Zeile mehr gefüllte Felder als die Kopfzeile Spalten (meist ein
      ';' in einem Freitextfeld), gilt sie als fehlerhaft: sie wird nicht importiert (kein
      Versand), steht in fehler_details, der Rest der Datei wird importiert.
      Betrifft das mehr als die Hälfte der Zeilen (z. B. fehlt "Paylink" in der Kopfzeile),
      wird nichts importiert (ImportFehler): sonst gingen Felder wie der Paylink lautlos
      verloren und die Mail würde ohne Zahlungsbereich versendet, was sich nicht
      mehr korrigieren lässt.
    * Fehlerhafte Zeilen (ungültige E-Mail, unlesbares Datum) werden
      übersprungen und im import_log vermerkt, der Rest wird importiert.
      Ist keine einzige Zeile lesbar, wird nichts importiert und nichts
      vermerkt (ImportFehler), damit ein verändertes Format auffällt.
    * Fehlen Pflichtspalten, wird nichts importiert (ImportFehler).
    * Eine Datei nur mit Kopfzeile oder ganz ohne Inhalt gilt als Tag ohne
      Anreisen: Sie wird im import_log vermerkt, es werden 0 Gäste importiert.
    * Straße, PLZ und Stadt werden bewusst nicht gespeichert.

Aufruf:
    python csv_import.py <datenbank.sqlite> <datei.csv>
"""

import csv
import hashlib
import io
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from db import init_db, jetzt, verbinde

PFLICHTSPALTEN = ["RegNummer", "Anreise", "Abreise", "Email"]
DATUMSFORMATE = [
    "%d.%m.%y %H:%M", "%d.%m.%Y %H:%M", "%d.%m.%y %H:%M:%S", "%d.%m.%Y %H:%M:%S",
    "%d.%m.%y", "%d.%m.%Y",
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d",
]
EMAIL_MUSTER = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class ImportFehler(Exception):
    """Die Datei kann als Ganzes nicht importiert werden."""


@dataclass
class ImportErgebnis:
    """Zusammenfassung eines Importlaufs."""

    bereits_importiert: bool = False
    import_id: Optional[int] = None
    gesamt: int = 0
    neu: int = 0
    aktualisiert: int = 0
    fehler: int = 0
    fehler_details: List[str] = field(default_factory=list)
    ohne_email: int = 0                      # Zeilen ganz ohne Adresse: kein Versand, kein Fehler
    hinweise: List[str] = field(default_factory=list)


def _datum(text: str) -> Optional[str]:
    """Wandelt 'TT.MM.JJ HH:MM' (u. ä.) in ein ISO-Datum um, sonst None."""
    text = (text or "").strip()
    for fmt in DATUMSFORMATE:
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _sprache(zeile: dict) -> str:
    """Sprache aus Spalte 'Sprache' (D/E bzw. de/en), sonst Übergangsregel über die PLZ.

    Übergangsregel, bis das PMS eine Sprachspalte liefert: fünfstellige PLZ
    -> Deutsch, sonst Englisch. Die Adresse selbst wird nicht gespeichert.
    """
    roh = (zeile.get("Sprache") or "").strip().lower()
    if roh in ("d", "de"):
        return "de"
    if roh in ("e", "en"):
        return "en"
    plz = (zeile.get("Postleitzahl") or "").strip()
    return "de" if re.fullmatch(r"\d{5}", plz) else "en"


def _betrag(text: Optional[str]) -> Optional[float]:
    """'146.25' oder '146,25' -> 146.25; leer/ungültig/0 -> None."""
    t = (text or "").strip().replace(" ", "")
    if "," in t:
        t = t.replace(".", "").replace(",", ".")
    try:
        wert = float(t)
    except ValueError:
        return None
    return wert if wert > 0 else None


def _vcc(text: Optional[str]) -> int:
    """Spalte VCC (virtuelle Kreditkarte): 'yes'/'ja'/'1'/'true' -> 1, sonst (auch leer oder fehlende Spalte) 0."""
    return 1 if (text or "").strip().lower() in ("yes", "y", "ja", "j", "1", "true", "wahr") else 0


def _eingecheckt(zeile: dict) -> int:
    """Bereits eingecheckt: 1, wenn CHECKIO den Wert 1 hat (auch 'yes'/'ja'), sonst 0 (leer, 0). Fehlt die Spalte ganz: None.

    Die Spalte CHECKIN der CSV wird nicht ausgewertet (enthält 'O').
    """
    if "CHECKIO" not in zeile:
        return None     # Spalte fehlt: bisherigen Stand in der Datenbank nicht überschreiben (siehe UPSERT)
    return _vcc(zeile.get("CHECKIO"))


def _paylink(text: Optional[str]) -> Optional[str]:
    """Nur http(s)-Links werden übernommen."""
    t = (text or "").strip()
    return t if re.match(r"^https?://\S+$", t) else None


def _rate(text: Optional[str]) -> Optional[str]:
    """Normalisiert die Rate auf 'flex' (FLEX), 'nrf' (NRF = nicht erstattbar), 'fix' bzw. 'kuenstler', sonst None."""
    t = (text or "").strip().lower()
    if t.startswith("künstl") or t.startswith("kuenstl"):
        return "kuenstler"      # ASSD liefert den Wert gekürzt als "Künstle"
    if t.startswith("flex"):
        return "flex"
    if t.startswith("nrf"):
        return "nrf"
    if t.startswith("fix"):
        return "fix"
    return None


class ZeileOhneEmail(ValueError):
    """Zeile ohne jede E-Mail-Adresse: wird übersprungen, ist aber kein Datenfehler."""


def _repariere_strasse(zeile: dict, kopf: List[str]) -> bool:
    """Repariert eine Zeile, deren Feld Strasse ein ';' enthält (Spalten dahinter rutschen um eins).

    Nur bei genau einem überzähligen Feld und nur, wenn danach in der Spalte Email wirklich
    eine Adresse steht (vorher keine). Strasse und PLZ werden nicht verwendet, der Zusammenschluss
    verändert deshalb keine versandrelevanten Daten. Die Zeile wird direkt verändert.

    Returns:
        True, wenn die Zeile repariert wurde.
    """
    extra = zeile.get(None) or []
    if len(extra) != 1 or "Strasse" not in kopf or "Email" not in kopf:
        return False
    s, e = kopf.index("Strasse"), kopf.index("Email")
    if s >= e or "@" in (zeile.get("Email") or ""):
        return False
    werte = [zeile.get(k) or "" for k in kopf] + [extra[0] or ""]
    werte[s:s + 2] = [werte[s] + ";" + werte[s + 1]]
    if "@" not in werte[e]:
        return False
    for k, w in zip(kopf, werte):
        zeile[k] = w
    zeile.pop(None, None)
    return True


def _zeile_lesen(zeile: dict) -> dict:
    """Prüft und normalisiert eine CSV-Zeile.

    Raises:
        ValueError: Mit lesbarer Begründung, wenn die Zeile unbrauchbar ist.
    """
    reg = (zeile.get("RegNummer") or "").strip()
    if not reg:
        raise ValueError("RegNummer fehlt")
    # Stehen mehrere Adressen im Feld (z. B. "a@x.de, b@y.de"), gilt die erste.
    email = re.split(r"[,;\s]+", (zeile.get("Email") or "").strip().lower())[0]
    if not email:
        raise ZeileOhneEmail("keine E-Mail-Adresse, kein Versand")
    if not EMAIL_MUSTER.match(email):
        raise ValueError(f"ungültige oder fehlende E-Mail ({email or 'leer'})")
    anreise, abreise = _datum(zeile.get("Anreise")), _datum(zeile.get("Abreise"))
    if not anreise or not abreise:
        raise ValueError(
            "Anreise oder Abreise nicht lesbar "
            f"(Anreise={zeile.get('Anreise')!r}, Abreise={zeile.get('Abreise')!r})"
        )
    try:
        personen = int((zeile.get("AnzahlPersonen") or "").strip())
    except ValueError:
        personen = None
    vorname = (zeile.get("Vorname") or "").strip() or None
    stadt = (zeile.get("Stadt") or "").strip()
    if vorname and (vorname.casefold() == stadt.casefold() or any(c.isdigit() for c in vorname)):
        vorname = None  # Platzhalter statt Vorname -> Anrede-Fallback im Versand
    return {
        "reg_nummer": reg,
        "vorname": vorname,
        "nachname": (zeile.get("Nachname") or "").strip() or None,
        "email": email,
        "anreise": anreise,
        "abreise": abreise,
        "buchungsdatum": _datum(zeile.get("Buchungsdatum")),
        "anzahl_personen": personen,
        "kanal": (zeile.get("Kanal") or "").strip() or None,
        "sprache": _sprache(zeile),
        "rate": _rate(zeile.get("Rate")),
        "buchungsnummer": (zeile.get("Buchungsnummer") or "").strip() or None,
        "paylink": _paylink(zeile.get("Paylink")),
        "vorauszahlung": _betrag(zeile.get("Vorauszahlung_1")),
        "vorausdatum": _datum(zeile.get("Vorausdatum_1")),   # '0000-00-00' und leer -> None
        "schon_eingegangen": _betrag(zeile.get("Schon_eingegangen")),
        "restbetrag": _betrag(zeile.get("Restbetrag")),
        "zahlbetrag": _betrag(zeile.get("Zahlbetrag")),
        "leistungen": (zeile.get("room") or "").strip() or None,    # roh, siehe leistungen.py
        "vcc": _vcc(zeile.get("VCC")),
        "eingecheckt": _eingecheckt(zeile),
        "pfade": (zeile.get("Pfade") or "").strip() or None,     # roh, siehe leistungen.py
    }


UPSERT = """
INSERT INTO arrivals (reg_nummer, vorname, nachname, email, anreise, abreise,
                      buchungsdatum, anzahl_personen, kanal, sprache, rate, buchungsnummer,
                      paylink, vorauszahlung, vorausdatum, schon_eingegangen, restbetrag, zahlbetrag, leistungen, vcc, eingecheckt, pfade, import_id,
                      erstmals_importiert, zuletzt_gesehen)
VALUES (:reg_nummer, :vorname, :nachname, :email, :anreise, :abreise,
        :buchungsdatum, :anzahl_personen, :kanal, :sprache, :rate, :buchungsnummer,
        :paylink, :vorauszahlung, :vorausdatum, :schon_eingegangen, :restbetrag, :zahlbetrag, :leistungen, :vcc, :eingecheckt, :pfade,
        :import_id, :jetzt, :jetzt)
ON CONFLICT(reg_nummer) DO UPDATE SET
    vorname = excluded.vorname,           nachname = excluded.nachname,
    email = excluded.email,               anreise = excluded.anreise,
    abreise = excluded.abreise,           buchungsdatum = excluded.buchungsdatum,
    anzahl_personen = excluded.anzahl_personen, kanal = excluded.kanal,
    sprache = excluded.sprache,           rate = excluded.rate,
    buchungsnummer = excluded.buchungsnummer, paylink = excluded.paylink,
    vorauszahlung = excluded.vorauszahlung, vorausdatum = excluded.vorausdatum,
    schon_eingegangen = excluded.schon_eingegangen, restbetrag = excluded.restbetrag,
    zahlbetrag = excluded.zahlbetrag,     leistungen = excluded.leistungen, vcc = excluded.vcc,
    eingecheckt = COALESCE(excluded.eingecheckt, arrivals.eingecheckt), pfade = excluded.pfade,
    import_id = excluded.import_id,       zuletzt_gesehen = excluded.zuletzt_gesehen
"""


def importiere_csv(conn: sqlite3.Connection, pfad: Path) -> ImportErgebnis:
    """Importiert eine CSV-Datei in einer einzigen Transaktion.

    Args:
        conn: Verbindung zu einer initialisierten Datenbank.
        pfad: Pfad der CSV-Datei.

    Returns:
        ImportErgebnis; bei bereits verarbeiteter Datei mit
        `bereits_importiert=True` und ohne Änderung an der Datenbank.

    Raises:
        ImportFehler: Datei nicht lesbar/dekodierbar oder Pflichtspalten fehlen.
    """
    rohdaten = Path(pfad).read_bytes()
    pruefsumme = hashlib.sha256(rohdaten).hexdigest()

    # Altlast aus früheren Versionen: Eine Datei, bei der keine einzige Zeile
    # lesbar war, darf nicht als "bereits importiert" gelten, sonst gingen die
    # Gäste verloren. Solche Einträge werden verworfen und die Datei neu gelesen.
    with conn:
        conn.execute(
            "DELETE FROM import_log WHERE sha256 = ? AND zeilen_gesamt > 0"
            " AND zeilen_fehler = zeilen_gesamt",
            (pruefsumme,),
        )

    vorhanden = conn.execute(
        "SELECT id FROM import_log WHERE sha256 = ?", (pruefsumme,)
    ).fetchone()
    if vorhanden:
        letzte = conn.execute("SELECT MAX(id) FROM import_log").fetchone()[0]
        if vorhanden["id"] == letzte:
            # Gleiche Datei nochmals (z. B. unveränderte Anreiseliste): Zeitstempel auffrischen, damit die
            # Aktualitätsprüfung im Versand sie als heutigen Stand erkennt.
            with conn:
                conn.execute("UPDATE import_log SET importiert_am = ? WHERE id = ?", (jetzt(), vorhanden["id"]))
            return ImportErgebnis(bereits_importiert=True, import_id=vorhanden["id"])
        # Gleiche Datei wie ein älterer Import, dazwischen kam aber ein anderer Stand: neu einlesen,
        # damit sie wieder der letzte Import ist. Der alte Eintrag bleibt (Verweise), nur die Prüfsumme wird frei.
        with conn:
            conn.execute("UPDATE import_log SET sha256 = sha256 || '#ersetzt' || id WHERE id = ?", (vorhanden["id"],))

    try:
        text = rohdaten.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ImportFehler(f"Datei ist nicht UTF-8-kodiert: {exc}") from exc

    leser = csv.DictReader(io.StringIO(text), delimiter=";")
    kopf = [(s or "").strip() for s in (leser.fieldnames or [])]
    leser.fieldnames = kopf
    fehlend = [s for s in PFLICHTSPALTEN if s not in kopf]
    if fehlend and text.strip():  # völlig leere Datei = Tag ohne Anreisen
        raise ImportFehler(f"Pflichtspalten fehlen: {', '.join(fehlend)}")

    ergebnis = ImportErgebnis()
    if text.strip() and "CHECKIO" not in kopf:
        ergebnis.hinweise.append(
            "Spalte CHECKIO fehlt in der CSV: bereits eingecheckte Gäste werden nicht erkannt "
            "(bisher gespeicherter Stand bleibt unverändert)."
        )
    zeitpunkt = jetzt()
    with conn:
        cur = conn.execute(
            "INSERT INTO import_log (dateiname, sha256, importiert_am) VALUES (?, ?, ?)",
            (Path(pfad).name, pruefsumme, zeitpunkt),
        )
        ergebnis.import_id = cur.lastrowid

        zu_lang, erste_zu_lang = 0, None
        for zeile in leser:
            if not any((wert or "").strip() for wert in zeile.values()):
                continue  # Leerzeile, z. B. am Dateiende
            ergebnis.gesamt += 1
            if _repariere_strasse(zeile, kopf):
                ergebnis.hinweise.append(
                    f"Zeile {leser.line_num}: Semikolon im Feld Strasse, Spalten wurden korrigiert."
                )
            zuviel = [w for w in (zeile.get(None) or []) if (w or "").strip()]
            if zuviel:
                # Meist ein ';' in einem Freitextfeld: die Spalten dieser Zeile sind verschoben und
                # nicht verlässlich, die Zeile wird deshalb nicht importiert (kein Versand). Ob die
                # ganze Datei betroffen ist (Kopfzeile ohne Spalte), wird nach der Schleife geprüft.
                zu_lang += 1
                if erste_zu_lang is None:
                    erste_zu_lang = (leser.line_num, len(zuviel))
                ergebnis.fehler += 1
                ergebnis.fehler_details.append(
                    f"Zeile {leser.line_num}: {len(zuviel)} gefüllte(s) Feld(er) mehr als die Kopfzeile "
                    f"Spalten hat ({len(kopf)}); Zeile nicht importiert (Semikolon in einem Textfeld?)."
                )
                continue
            try:
                daten = _zeile_lesen(zeile)
            except ZeileOhneEmail as exc:
                ergebnis.ohne_email += 1
                ergebnis.hinweise.append(f"Zeile {leser.line_num}: {exc}")
                continue
            except ValueError as exc:
                ergebnis.fehler += 1
                ergebnis.fehler_details.append(f"Zeile {leser.line_num}: {exc}")
                continue

            existiert = conn.execute(
                "SELECT 1 FROM arrivals WHERE reg_nummer = ?", (daten["reg_nummer"],)
            ).fetchone()
            conn.execute(UPSERT, {**daten, "import_id": ergebnis.import_id, "jetzt": zeitpunkt})
            if existiert:
                ergebnis.aktualisiert += 1
            else:
                ergebnis.neu += 1

        if zu_lang * 2 > ergebnis.gesamt:
            # Mehr als die Hälfte der Zeilen zu lang: strukturelles Problem (z. B. fehlt "Paylink"
            # in der Kopfzeile), sonst gingen Felder lautlos verloren. Rollback, nichts importiert.
            nr, anzahl = erste_zu_lang
            raise ImportFehler(
                f"Zeile {nr}: {anzahl} gefüllte(s) Feld(er) mehr als die Kopfzeile "
                f"Spalten hat ({len(kopf)}); {zu_lang} von {ergebnis.gesamt} Zeilen betroffen. "
                "Fehlt eine Spalte in der Kopfzeile (z. B. Paylink)? Es wurde nichts importiert."
            )

        if ergebnis.gesamt and ergebnis.fehler and ergebnis.fehler + ergebnis.ohne_email == ergebnis.gesamt:
            # Kein einziger Gast lesbar: vermutlich ein verändertes Dateiformat.
            # Exception => Rollback, die Datei wird nicht als importiert vermerkt.
            beispiele = "; ".join(ergebnis.fehler_details[:3])
            raise ImportFehler(f"Alle {ergebnis.gesamt} Zeilen fehlerhaft, z. B. {beispiele}")

        conn.execute(
            "UPDATE import_log SET zeilen_gesamt=?, zeilen_neu=?, zeilen_aktualisiert=?,"
            " zeilen_fehler=?, fehler_details=? WHERE id=?",
            (ergebnis.gesamt, ergebnis.neu, ergebnis.aktualisiert, ergebnis.fehler,
             "\n".join(ergebnis.fehler_details) or None, ergebnis.import_id),
        )
    return ergebnis


def main(argv: List[str]) -> int:
    """Kommandozeile: legt die DB bei Bedarf an und importiert die CSV."""
    if len(argv) != 3:
        print("Aufruf: python csv_import.py <datenbank.sqlite> <datei.csv>")
        return 2
    conn = verbinde(Path(argv[1]))
    try:
        init_db(conn)
        erg = importiere_csv(conn, Path(argv[2]))
    except ImportFehler as exc:
        print(f"Import abgebrochen: {exc}")
        return 1
    finally:
        conn.close()
    if erg.bereits_importiert:
        print("Datei wurde schon importiert - nichts zu tun.")
    else:
        print(f"{erg.gesamt} Zeilen: {erg.neu} neu, {erg.aktualisiert} aktualisiert, {erg.fehler} Fehler, "
              f"{erg.ohne_email} ohne E-Mail")
        for meldung in erg.fehler_details:
            print("  -", meldung)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
