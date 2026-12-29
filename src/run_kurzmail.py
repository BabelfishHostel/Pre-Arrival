#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
run_kurzmail.py - Kurzmail für Gäste, die am Anreisetag buchen, während die Rezeption mittags geschlossen ist.

Zeitfenster: November bis März, Sonntag bis Donnerstag, 08:00 bis 18:00 Uhr. Außerhalb tut das Skript nichts.
Cronjob:  */15 8-17 * 1-3,11,12 0-4  cd <Projekt> && python3 src/run_kurzmail.py >> data/kurzmail.log 2>&1

Gelesen werden die Benachrichtigungsmails von heute (NUR LESEND, nichts wird verschoben oder markiert):
    info@     Posteingang (und Monatsordner, falls vorhanden)
    booking@  Posteingang und der Monatsordner des laufenden Monats (z. B. 2026/12_Dezember)

Betriebsart (KURZMAIL_MODUS in der .env, unabhängig von SEND_MODUS):
    vorschau  (Standard) nichts senden, HTML-Dateien in KURZMAIL_VORSCHAU_DIR ablegen
    live      echter Versand, Protokoll in der Tabelle kurzmail_log

Aufruf:
    python run_kurzmail.py                      Betriebsart aus der .env
    python run_kurzmail.py --pruefe-zugriff     Postfächer und Ordner testen (liest keine Inhalte aus)
    python run_kurzmail.py --immer              Zeitfenster ignorieren (nur Vorschau/Test, nie live)
    python run_kurzmail.py --test-an a@b.de     fällige Mails an diese Testadresse (kein Protokoll)
    python run_kurzmail.py --muster a@b.de      Mustermail ohne Buchung an diese Adresse (liest kein Postfach)

Exit-Code: 0 ok, 1 Fehler, 2 Konfiguration, 3 anderer Lauf aktiv.
"""

import argparse
import email
import imaplib
import logging
import os
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from email import policy
from pathlib import Path
from typing import Callable, List, Optional

from buchungsmail import (DIREKT_ABSENDER, OTA_ABSENDER, Buchung, ParseFehler, lese_buchung, mail_datum,
                          quelle_von)
from db import init_db, jetzt, letzter_import, verbinde
from graph_mail import VersandFehler, baue_mime, hole_graph_token, sende_mime
from imap_anhang_abruf import ImapKonfig, quote_ordner
from imap_anhang_abruf import verbinde as imap_verbinde
from render import VORLAGEN_DIR, anrede, html_zu_text
from run_daily import _lock_holen, loesche_alte_vorschauen
from run_ingest import STANDARD_ENV, _anmeldung, lade_env, pfad_aus_env
from rezeption import PAUSE_WOCHENTAGE, WINTER_MONATE
from run_send import AUSNAHMEN_STANDARD, VORLAGE, graph_zugang, ist_ausgenommen, lade_ausnahmen

log = logging.getLogger("run_kurzmail")

BETREFF = ("Deine Anreise heute: Rezeption von 14 bis 18 Uhr geschlossen / "
           "Arriving today: reception closed 2–6 pm")
MONATE_IM_FENSTER = WINTER_MONATE           # Regel steht in rezeption.py (gilt auch für die Pre-Arrival-Mail)
TAGE_IM_FENSTER = PAUSE_WOCHENTAGE          # date.weekday(): So, Mo, Di, Mi, Do
FENSTER_VON, FENSTER_BIS = time(8, 0), time(18, 0)
MAX_VERSUCHE = 3
IMAP_MONAT = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


@dataclass
class Konfig:
    absender: str = "info@babelfish-hostel.de"
    postfach_ota: str = "booking@babelfish-hostel.de"
    postfach_direkt: str = "info@babelfish-hostel.de"
    ab_uhrzeit: time = time(5, 0)     # ältere Mails von heute stehen schon in der CSV
    ausnahmen: frozenset = frozenset()
    kopie_an: str = ""
    vorschau_dir: Optional[Path] = None


@dataclass
class Ergebnis:
    gesendet: int = 0
    vorschau: int = 0
    uebersprungen: int = 0
    warnungen: int = 0
    fehler: int = 0
    details: List[str] = field(default_factory=list)


def im_zeitfenster(zeitpunkt: datetime) -> bool:
    return (zeitpunkt.month in MONATE_IM_FENSTER and zeitpunkt.weekday() in TAGE_IM_FENSTER
            and FENSTER_VON <= zeitpunkt.time() < FENSTER_BIS)


def render_kurzmail(vorname: Optional[str]) -> dict:
    h = (VORLAGEN_DIR / "Kurzmail.html").read_text(encoding="utf-8")
    h = h.replace("{{anrede_de}}", anrede(vorname, "de")).replace("{{anrede_en}}", anrede(vorname, "en"))
    if "{{" in h:
        raise ValueError("Nicht ersetzte Platzhalter in Kurzmail.html")
    return {"betreff": BETREFF, "html": h, "text": html_zu_text(h)}


# ---------------------------------------------------------------- Postfach (nur lesend)

def monatsordner(ordnerliste, heute: date) -> List[str]:
    """Rohe IMAP-Namen der Monatsordner, z. B. '2026/12_Dezember' (auch unterhalb eines anderen Ordners).

    Erkannt wird an Jahr und Monatsnummer; Umlaute (03_März) bleiben in der Kodierung des Servers.
    """
    muster = re.compile(rf"(?:^|[/.]){heute.year}[/.]{heute.month:02d}_[^/.]*$")
    namen = []
    for zeile in ordnerliste or []:
        if not isinstance(zeile, bytes):
            continue
        t = re.match(r'\((?P<flags>[^)]*)\)\s+(?:"[^"]*"|NIL)\s+(?P<name>.+)$', zeile.decode("ascii", "replace"))
        if not t or "\\noselect" in t["flags"].lower():
            continue
        name = t["name"].strip()
        if name.startswith('"') and name.endswith('"'):
            name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        if muster.search(name):
            namen.append(name)
    return namen


def _suche(imap, kriterium: str) -> list:
    status, daten = imap.search(None, kriterium)
    if status != "OK":
        raise imaplib.IMAP4.error(f"Suche fehlgeschlagen: {status}")
    return daten[0].split() if daten and daten[0] else []


def lese_postfach(imap, heute: date) -> tuple:
    """(Mails als Bytes, durchsuchte Ordner) aus Posteingang und Monatsordner, ohne etwas zu verändern."""
    status, liste = imap.list()
    if status != "OK":
        raise imaplib.IMAP4.error("Ordnerliste nicht lesbar")
    ordner = ["INBOX"] + monatsordner(liste, heute)
    seit = heute - timedelta(days=1)       # Puffer für Zeitzonen; gefiltert wird später am Date-Header
    seit_imap = f"{seit.day:02d}-{IMAP_MONAT[seit.month - 1]}-{seit.year}"
    kriterien = (f'(SINCE {seit_imap} FROM "{OTA_ABSENDER}")',
                 f'(SINCE {seit_imap} FROM "{DIREKT_ABSENDER}" SUBJECT "Online-B")')
    mails = []
    for name in ordner:
        status, _ = imap.select(quote_ordner(name), readonly=True)
        if status != "OK":
            raise imaplib.IMAP4.error(f"Ordner nicht lesbar: {name}")
        for kriterium in kriterien:
            for nr in _suche(imap, kriterium):
                status, daten = imap.fetch(nr, "(BODY.PEEK[])")
                if status != "OK" or not daten or daten[0] is None:
                    raise imaplib.IMAP4.error("Mail nicht lesbar")
                mails.append(daten[0][1])
    return mails, ordner


def _oeffne(postfach: str, passwort, token_provider):
    konfig = ImapKonfig(server=os.environ["IMAP_SERVER"], user=postfach, absender_filter="",
                        betreff_filter="", zielordner=Path("."), port=int(os.environ.get("IMAP_PORT", "993")))
    return imap_verbinde(konfig, token_provider, passwort)


def hole_mails(k: Konfig, heute: date, oeffne: Callable[[str], object]) -> tuple:
    """Liest beide Postfächer. Gibt (Mails, Fehlertexte) zurück; ein ausgefallenes Postfach blockiert das andere nicht."""
    mails, fehler = [], []
    for postfach in dict.fromkeys((k.postfach_direkt, k.postfach_ota)):
        try:
            imap = oeffne(postfach)
            try:
                gefunden, ordner = lese_postfach(imap, heute)
            finally:
                imap.logout()
        except (imaplib.IMAP4.error, OSError, RuntimeError, ValueError) as exc:
            fehler.append(f"Postfach {postfach} nicht lesbar: {exc}")
            continue
        if postfach == k.postfach_ota and len(ordner) == 1:
            log.warning("%s: kein Monatsordner für %d/%02d gefunden, nur der Posteingang wird durchsucht",
                        postfach, heute.year, heute.month)
        mails += gefunden
    return mails, fehler


# ---------------------------------------------------------------- Entscheidung und Versand

def steht_in_csv(conn: sqlite3.Connection, b: Buchung, import_id: int) -> bool:
    """Gast steht in der heutigen CSV (bekommt also die normale Pre-Arrival-Mail) oder hat sie für heute schon."""
    nummer = b.ref if b.quelle == "direkt" else None
    z = conn.execute(
        """SELECT 1 FROM arrivals a LEFT JOIN mail_log m ON m.arrival_id = a.id AND m.vorlage = ?
           WHERE a.anreise = ? AND (lower(a.email) = ? OR a.buchungsnummer = ?)
             AND (a.import_id = ? OR m.status = 'gesendet') LIMIT 1""",
        (VORLAGE, b.anreise.isoformat(), b.email, nummer, import_id)).fetchone()
    return z is not None


def _eintrag(conn, quelle: str, ref: str):
    return conn.execute("SELECT status, versuche FROM kurzmail_log WHERE quelle=? AND ref=?",
                        (quelle, ref)).fetchone()


def _planen(conn, quelle: str, ref: str, adresse: str, anreise: date) -> None:
    """Legt den Eintrag an und zählt den Versuch VOR dem Senden (Absturz bleibt erkennbar)."""
    with conn:
        conn.execute("INSERT OR IGNORE INTO kurzmail_log (quelle, ref, email, anreise, erstellt_am) "
                     "VALUES (?, ?, ?, ?, ?)", (quelle, ref, adresse, anreise.isoformat(), jetzt()))
        conn.execute("UPDATE kurzmail_log SET status='geplant', versuche = versuche + 1 WHERE quelle=? AND ref=?",
                     (quelle, ref))


def _setzen(conn, quelle: str, ref: str, status: str, message_id: str = None, fehler: str = None) -> None:
    with conn:
        conn.execute("UPDATE kurzmail_log SET status=?, message_id=?, fehler=?, "
                     "gesendet_am=CASE WHEN ?='gesendet' THEN ? ELSE gesendet_am END WHERE quelle=? AND ref=?",
                     (status, message_id, fehler, status, jetzt(), quelle, ref))


def _offen(eintrag) -> bool:
    """Darf (erneut) gesendet werden? 'geplant' nach einem Versuch ist unklar und wird nicht wiederholt."""
    return eintrag is None or (eintrag["status"] == "fehler" and eintrag["versuche"] < MAX_VERSUCHE)


def _warnen(conn, k: Konfig, erg: Ergebnis, msg, grund: str, heute: date, modus: str,
            sender, test_an: Optional[str]) -> None:
    """Warnung ans Hostel, einmal je Benachrichtigung. Enthält Betreff und Grund, keine Gästeadresse."""
    betreff = " ".join(str(msg["Subject"] or "").split())
    ref = str(msg["Message-ID"] or betreff)[:200]
    log.warning("Benachrichtigung nicht ausgewertet (%s): %s", grund, betreff)
    erg.details.append(f"{betreff}: {grund}")
    if modus == "live" and not _offen(_eintrag(conn, "warnung", ref)):
        return
    erg.warnungen += 1
    if modus == "vorschau":
        return
    ergebnis_zeile = ""
    if grund.startswith("Echtheitsprüfung"):
        # Prüfergebnis des eigenen Servers (Servernamen, SPF/DKIM/DMARC; keine Gästedaten)
        kopf = msg.get_all("Authentication-Results") or []
        ergebnis_zeile = ("Authentication-Results: "
                          + (" ".join(str(kopf[0]).split())[:600] if kopf else "(fehlt)") + "\n\n")
    text = ("Eine Buchungsbenachrichtigung konnte nicht ausgewertet werden, es ging KEINE Kurzmail an den Gast.\n\n"
            f"Betreff: {betreff}\nGrund: {grund}\n\n{ergebnis_zeile}"
            "Bitte prüfen, ob der Gast heute anreist, und ihn gegebenenfalls selbst informieren "
            "(Rezeption von 14 bis 18 Uhr geschlossen).")
    wmsg = baue_mime(k.absender, test_an if modus == "test" else k.absender,
                     f"{'[TEST] ' if modus == 'test' else ''}Kurzmail: Benachrichtigung nicht ausgewertet",
                     "<p>" + text.replace("&", "&amp;").replace("<", "&lt;").replace("\n", "<br>") + "</p>", text)
    if modus == "live":
        _planen(conn, "warnung", ref, "", heute)
    try:
        mid = sender(wmsg)
    except VersandFehler as exc:
        erg.fehler += 1
        log.error("Warn-Mail fehlgeschlagen: %s", exc)
        if modus == "live":
            _setzen(conn, "warnung", ref, "fehler", fehler=str(exc)[:500])
        return
    if modus == "live":
        _setzen(conn, "warnung", ref, "gesendet", message_id=mid)


def verarbeite(conn: sqlite3.Connection, k: Konfig, mails: list, zeitpunkt: datetime, modus: str,
               sender: Optional[Callable] = None, test_an: Optional[str] = None) -> Ergebnis:
    """Wertet die Mails aus und sendet die fälligen Kurzmails.

    Args:
        mails: Rohdaten der Benachrichtigungen.
        modus: 'vorschau', 'test' oder 'live'.
    """
    erg = Ergebnis()
    heute = zeitpunkt.date()
    letzter = letzter_import(conn)
    if not letzter or letzter["importiert_am"][:10] != heute.isoformat():
        text = "Heute wurde noch keine CSV importiert - es wird nichts gesendet"
        log.error(text)
        erg.fehler += 1
        erg.details.append(text)
        return erg

    neueste = {}        # (quelle, ref) -> jüngste Benachrichtigung von heute
    gesehen = set()
    for roh in mails:
        msg = email.message_from_bytes(roh, policy=policy.default)
        if not quelle_von(msg):
            continue
        datum = mail_datum(msg)
        if datum and (datum.date() != heute or datum.time() < k.ab_uhrzeit):
            continue
        schluessel = str(msg["Message-ID"] or "") or roh
        if schluessel in gesehen:       # dieselbe Mail in zwei Ordnern
            continue
        gesehen.add(schluessel)
        try:
            b = lese_buchung(msg)
        except ParseFehler as exc:
            _warnen(conn, k, erg, msg, str(exc), heute, modus, sender, test_an)
            continue
        alt = neueste.get((b.quelle, b.ref))
        if alt is None or b.datum >= alt.datum:
            neueste[(b.quelle, b.ref)] = b

    bedient = set()     # (adresse, anreise) in diesem Lauf
    for b in sorted(neueste.values(), key=lambda x: x.datum):
        name = f"{b.kanal} {b.ref}"

        def auslassen(grund: str) -> None:
            erg.uebersprungen += 1
            erg.details.append(f"{name}: {grund}")
            log.info("%s: %s - keine Kurzmail", name, grund)

        if b.anreise != heute:
            continue
        if b.art == "storno":
            auslassen("storniert")
            continue
        if steht_in_csv(conn, b, letzter["id"]):
            auslassen("steht in der heutigen CSV (normale Pre-Arrival-Mail)")
            continue
        if ist_ausgenommen(b.email, k.ausnahmen):
            auslassen("Adresse steht auf der Ausnahmeliste")
            continue
        schon = conn.execute(
            "SELECT 1 FROM kurzmail_log WHERE email=? AND anreise=? AND status IN ('gesendet','geplant') "
            "AND quelle != 'warnung'", (b.email, heute.isoformat())).fetchone()
        if modus != "test" and (schon or (b.email, b.anreise) in bedient
                                or not _offen(_eintrag(conn, b.quelle, b.ref))):
            auslassen("bereits bearbeitet")
            continue
        bedient.add((b.email, b.anreise))
        try:
            mail = render_kurzmail(b.vorname)
        except (OSError, ValueError) as exc:
            erg.fehler += 1
            log.error("%s: Rendern fehlgeschlagen: %s", name, exc)
            continue
        if modus == "vorschau":
            erg.vorschau += 1
            if k.vorschau_dir:
                k.vorschau_dir.mkdir(parents=True, exist_ok=True)
                datei = "kurzmail_" + re.sub(r"[^A-Za-z0-9-]", "_", f"{b.quelle}_{b.ref}") + ".html"
                (k.vorschau_dir / datei).write_text(mail["html"], encoding="utf-8")
            log.info("VORSCHAU %s: Kurzmail wäre fällig", name)
            continue
        msg = baue_mime(k.absender, test_an if modus == "test" else b.email, mail["betreff"], mail["html"],
                        mail["text"], bcc=k.kopie_an if modus == "live" and k.kopie_an else None)
        if modus == "live":
            _planen(conn, b.quelle, b.ref, b.email, b.anreise)
        try:
            mid = sender(msg)
        except VersandFehler as exc:
            erg.fehler += 1
            erg.details.append(f"{name}: {exc}")
            log.error("%s: Versand fehlgeschlagen: %s", name, exc)
            if modus == "live":
                _setzen(conn, b.quelle, b.ref, "uebersprungen" if exc.dauerhaft else "fehler", fehler=str(exc)[:500])
            continue
        erg.gesendet += 1
        if modus == "live":
            _setzen(conn, b.quelle, b.ref, "gesendet", message_id=mid)
        log.info("%s: gesendet%s", name, " (TEST)" if modus == "test" else "")
    return erg


# ---------------------------------------------------------------- Kommandozeile

def lese_konfig() -> Konfig:
    e = lambda n, s="": os.environ.get(n, "").strip() or s  # noqa: E731
    k = Konfig(
        absender=e("SEND_ABSENDER", "info@babelfish-hostel.de"),
        postfach_ota=e("KURZMAIL_POSTFACH_OTA", "booking@babelfish-hostel.de"),
        postfach_direkt=e("KURZMAIL_POSTFACH_DIREKT", "info@babelfish-hostel.de"),
        kopie_an=", ".join(a for a in re.split(r"[,;\s]+", e("SEND_KOPIE_AN")) if a),
        ausnahmen=lade_ausnahmen(pfad_aus_env(e("VERSAND_AUSNAHMEN", AUSNAHMEN_STANDARD))),
        vorschau_dir=pfad_aus_env(e("KURZMAIL_VORSCHAU_DIR", "data/vorschau_kurzmail")),
    )
    try:
        k.ab_uhrzeit = datetime.strptime(e("KURZMAIL_AB_UHRZEIT", "05:00"), "%H:%M").time()
    except ValueError as exc:
        raise RuntimeError("KURZMAIL_AB_UHRZEIT muss HH:MM sein.") from exc
    return k


def pruefe_zugriff(k: Konfig, heute: date, oeffne) -> int:
    code = 0
    for postfach in dict.fromkeys((k.postfach_direkt, k.postfach_ota)):
        try:
            imap = oeffne(postfach)
            try:
                mails, ordner = lese_postfach(imap, heute)
            finally:
                imap.logout()
        except (imaplib.IMAP4.error, OSError, RuntimeError, ValueError) as exc:
            print(f"FEHLER {postfach}: {exc}")
            code = 1
            continue
        print(f"OK {postfach}: durchsucht {', '.join(ordner)}; {len(mails)} Benachrichtigung(en) seit gestern")
    return code


def main(argv: Optional[List[str]] = None, env_pfad: Optional[Path] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pruefe-zugriff", action="store_true", help="nur Postfachzugriff testen")
    ap.add_argument("--immer", action="store_true", help="Zeitfenster ignorieren (nicht im Live-Modus)")
    ap.add_argument("--test-an", metavar="ADRESSE", help="fällige Mails an diese Testadresse senden")
    ap.add_argument("--muster", metavar="ADRESSE", help="Mustermail an diese Adresse senden")
    a = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    env_pfad = env_pfad or STANDARD_ENV
    lade_env(env_pfad)
    modus = "live" if os.environ.get("KURZMAIL_MODUS", "").strip().lower() == "live" else "vorschau"
    if a.test_an:
        modus = "test"
    if a.immer and modus == "live":
        log.error("--immer ist im Live-Modus nicht erlaubt (der Mailtext gilt nur im Zeitfenster).")
        return 2
    if a.muster:
        try:
            k = lese_konfig()
            tenant, cid, sec = graph_zugang()
            mail = render_kurzmail(None)
            sende_mime(baue_mime(k.absender, a.muster, "[MUSTER] " + mail["betreff"], mail["html"], mail["text"]),
                       os.environ.get("GRAPH_POSTFACH", k.absender), hole_graph_token(tenant, cid, sec)())
        except (RuntimeError, VersandFehler) as exc:
            log.error("Mustermail nicht gesendet: %s", exc)
            return 1
        log.info("Mustermail gesendet.")
        return 0
    zeitpunkt = datetime.now()
    if not (a.pruefe_zugriff or a.immer or a.test_an) and not im_zeitfenster(zeitpunkt):
        log.info("Außerhalb des Zeitfensters (Nov-Mär, So-Do, 8-18 Uhr), nichts zu tun.")
        return 0
    try:
        k = lese_konfig()
        passwort, token_provider = _anmeldung()
        os.environ["IMAP_SERVER"]  # Pflichtwert früh prüfen
        db_pfad = pfad_aus_env(os.environ["DB_PATH"])
    except (RuntimeError, KeyError) as exc:
        log.error("Konfiguration unvollständig: %s", exc)
        return 2

    def oeffne(postfach):
        return _oeffne(postfach, passwort, token_provider)

    if a.pruefe_zugriff:
        return pruefe_zugriff(k, zeitpunkt.date(), oeffne)

    lock = pfad_aus_env(os.environ.get("KURZMAIL_LOCK_FILE", "data/run_kurzmail.lock"))
    lock.parent.mkdir(parents=True, exist_ok=True)
    if not _lock_holen(lock):
        log.warning("Ein anderer Lauf ist aktiv, Abbruch.")
        return 3
    try:
        sender = None
        if modus != "vorschau":
            try:
                tenant, cid, sec = graph_zugang()
            except RuntimeError as exc:
                log.error("Konfiguration unvollständig: %s", exc)
                return 2
            token = hole_graph_token(tenant, cid, sec)
            sender = lambda msg: sende_mime(msg, os.environ.get("GRAPH_POSTFACH", k.absender), token())  # noqa: E731
        else:
            loesche_alte_vorschauen(k.vorschau_dir, int(os.environ.get("VORSCHAU_TAGE", "7")))
        mails, postfach_fehler = hole_mails(k, zeitpunkt.date(), oeffne)
        for text in postfach_fehler:
            log.error("%s", text)
        conn = verbinde(db_pfad)
        try:
            init_db(conn)
            erg = verarbeite(conn, k, mails, zeitpunkt, modus, sender, a.test_an)
        finally:
            conn.close()
        log.info("Modus %s: %d gesendet, %d Vorschau, %d übersprungen, %d Warnungen, %d Fehler",
                 modus, erg.gesendet, erg.vorschau, erg.uebersprungen, erg.warnungen,
                 erg.fehler + len(postfach_fehler))
        return 1 if erg.fehler or postfach_fehler else 0
    finally:
        lock.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
