#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests für die Kurzmail am Anreisetag. Aufruf: python tests/test_kurzmail.py (Testmails frei erfunden)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import email
import os
import tempfile
from datetime import date, datetime, time
from email import policy

import run_kurzmail as rk
from buchungsmail import ParseFehler, lese_buchung
from db import init_db, loesche_alte_gaeste, verbinde
from graph_mail import VersandFehler

F = Path(__file__).resolve().parent / "fixtures"
HEUTE = date(2026, 12, 3)                                   # Donnerstag
JETZT = datetime(2026, 12, 3, 14, 15)
ALLE_NEU = ["ota_booking", "ota_expedia", "ota_hostelworld", "ota_ctrip", "ota_aenderung", "direkt_de", "direkt_en"]


def roh(name, **ersetzen):
    b = (F / f"{name}.eml").read_bytes()
    for alt, neu in ersetzen.get("r", []):
        assert alt.encode() in b, alt
        b = b.replace(alt.encode(), neu.encode())
    return b


def lies(daten):
    return lese_buchung(email.message_from_bytes(daten, policy=policy.default))


def db(importiert=HEUTE):
    conn = verbinde(Path(tempfile.mkdtemp()) / "t.sqlite")
    init_db(conn)
    if importiert:
        with conn:
            conn.execute("INSERT INTO import_log (dateiname, sha256, importiert_am) VALUES ('x','h',?)",
                         (f"{importiert} 06:15:00",))
    return conn


def gast(conn, adresse, nummer=None, import_id=1, anreise=HEUTE):
    with conn:
        conn.execute(
            "INSERT INTO arrivals (reg_nummer, email, anreise, abreise, buchungsnummer, import_id, "
            "erstmals_importiert, zuletzt_gesehen) VALUES (?,?,?,?,?,?,'x','x')",
            (f"{adresse}{nummer}", adresse, anreise.isoformat(), anreise.isoformat(), nummer, import_id))


class Postbote:
    def __init__(self, fehler=None):
        self.mails, self.fehler = [], fehler

    def __call__(self, msg):
        if self.fehler:
            raise self.fehler
        self.mails.append(msg)
        return f"<id{len(self.mails)}>"


def lauf(conn, mails, modus="live", bote=None, **kw):
    bote = bote or Postbote()
    k = kw.pop("k", rk.Konfig(ab_uhrzeit=time(5, 0)))
    return rk.verarbeite(conn, k, mails, kw.pop("jetzt", JETZT), modus, bote, **kw), bote


def test_parser():
    erwartet = {
        "ota_booking": ("ota", "neu", "1111111111", "test.111@guest.booking.com", "ERIKA"),
        "ota_expedia": ("ota", "neu", "2222222222", "abc123@m.expediapartnercentral.com", "Max"),
        "ota_hostelworld": ("ota", "neu", "33420-000000001", "jo.probe@example.com", "Jo"),
        "ota_ctrip": ("ota", "neu", "1688900000000001", "babelfishhostel.test@guest.trip.com", "ANNA"),
        "ota_storno": ("ota", "storno", "1111111111", "test.111@guest.booking.com", "Erika"),
        "ota_aenderung": ("ota", "aenderung", "4444444444", "uta.444@guest.booking.com", "Uta"),
        "direkt_de": ("direkt", "neu", "410200-20-90001", "kim.beispiel@example.org", "Kim"),
        "direkt_en": ("direkt", "neu", "410200-20-90002", "kim.beispiel@example.org", "Kim"),
    }
    for name, soll in erwartet.items():
        b = lies(roh(name))
        assert (b.quelle, b.art, b.ref, b.email, b.vorname) == soll, (name, b)
        assert b.anreise == HEUTE, name
    # CRLF, wie vom IMAP-Server geliefert
    assert lies(roh("ota_booking").replace(b"\n", b"\r\n")).ref == "1111111111"
    # fremde Mails und Antworten werden ignoriert
    assert lies(b"From: x@example.com\nSubject: New booking from channel X - Ref: 1\n\nhi\n") is None
    assert lies(roh("direkt_de", r=[("Subject: ", "Subject: AW: ")])) is None


def test_dmarc_bestguesspass():
    # assd.com ohne abrufbaren DMARC-Eintrag: Exchange meldet "bestguesspass"
    assert lies(roh("ota_booking", r=[("dmarc=pass", "dmarc=bestguesspass")])).ref == "1111111111"
    # bei Direktbuchungen (nur DMARC, kein DKIM) bleibt es streng
    try:
        lies(roh("direkt_de", r=[("dmarc=pass", "dmarc=bestguesspass")]))
    except ParseFehler:
        pass
    else:
        raise AssertionError("direkt bestguesspass")


def test_parser_fehler():
    faelle = [
        roh("ota_booking", r=[("dmarc=pass", "dmarc=none")]),
        roh("ota_booking", r=[("dmarc=pass", "dmarc=bestguessfail")]),
        roh("ota_booking", r=[("dmarc=pass", "dmarc=bestguesspass")], ) .replace(b"spf=pass", b"spf=fail"),
        roh("ota_booking", r=[("Arrival:", "Anreise:")]),
        roh("ota_booking", r=[("Guest Email:", "Mail:")]),
        roh("ota_booking", r=[("New booking", "New something")]),
        roh("ota_booking", r=[("dkim=pass", "dkim=fail")]),
        roh("ota_booking", r=[("header.from=assd.com", "header.from=assd.com.evil.example")]),
        roh("direkt_de", r=[("dmarc=pass", "dmarc=fail")]),
        # ein gefälschter zweiter Header darunter zählt nicht
        b"Authentication-Results: mx; dmarc=fail\n" + roh("ota_booking"),
    ]
    for daten in faelle:
        try:
            lies(daten)
        except ParseFehler:
            continue
        raise AssertionError(daten[:80])


def test_adresse_in_namenszeile_und_storno():
    """Expedia-Storno ohne Adresszeile: Storno braucht keine Adresse; sonst gilt die Adresse aus der Namenszeile."""
    ohne = [("Primary Guest Email: abc123@m.expediapartnercentral.com\n", "")]
    name = ("Primary Guest Name: Max Muster", "Primary Guest Name: abc123@m.expediapartnercentral.com")
    storno = roh("ota_expedia", r=ohne + [name, ("New booking", "New cancellation")])
    b = lies(storno)
    assert b.art == "storno" and b.kanal == "Expedia.com" and b.anreise == date(2026, 12, 3), b
    # Neue Buchung mit Adresse in der Namenszeile: Adresse daraus, kein Vorname (der Name steht nicht in der Mail)
    neu = lies(roh("ota_expedia", r=ohne + [name]))
    assert neu.art == "neu" and neu.email == "abc123@m.expediapartnercentral.com" and neu.vorname is None, neu
    # Name und Adresse in einer Zeile: Vorname bleibt erhalten
    beides = lies(roh("ota_expedia", r=ohne + [("Primary Guest Name: Max Muster",
                                               "Primary Guest Name: Max Muster <abc123@m.expediapartnercentral.com>")]))
    assert beides.email == "abc123@m.expediapartnercentral.com" and beides.vorname == "Max", beides
    # Eine neue Buchung ohne jede Adresse bleibt ein Fehler (nur Stornos sind ausgenommen)
    try:
        lies(roh("ota_expedia", r=ohne))
        raise AssertionError("ParseFehler erwartet")
    except ParseFehler as exc:
        assert "nicht gefunden" in str(exc) and "Primary Guest Name" in str(exc)
    # Im Lauf: Storno von heute löst weder Mail noch Warnung aus
    erg, bote = lauf(db(), [storno])
    assert not bote.mails and erg.warnungen == 0, erg


def test_ota_ohne_gastadresse():
    """Leeres oder fehlendes Adressfeld: Grund nennt es genau, ohne Gästedaten."""
    # Nur "Booker Email/Name": Adresse und Vorname daraus
    booker = roh("ota_booking", r=[("Primary Guest Name: ERIKA BEISPIEL", "Booker Name: Max Muster"),
                                   ("Primary Guest Email:", "Booker Email:")])
    b = lies(booker)
    assert b.email == "test.111@guest.booking.com" and b.vorname == "Max", b
    # Guest Email leer, Booker Email gefüllt: die Booker-Adresse gilt
    beide = roh("ota_booking", r=[("Primary Guest Email: test.111@guest.booking.com",
                                   "Primary Guest Email:\nBooker Email: x.y@guest.booking.com")])
    assert lies(beide).email == "x.y@guest.booking.com"
    leer = roh("ota_booking", r=[("test.111@guest.booking.com", "")])
    try:
        lies(leer)
        raise AssertionError("ParseFehler erwartet")
    except ParseFehler as exc:
        assert "ist leer" in str(exc) and "guest.booking.com" not in str(exc), exc
    fehlt = roh("ota_booking", r=[("Primary Guest Email: test.111@guest.booking.com\n", "")])
    try:
        lies(fehlt)
        raise AssertionError("ParseFehler erwartet")
    except ParseFehler as exc:
        m = str(exc)
        assert "nicht gefunden" in m and "Arrival" in m and "Primary Guest Name" in m, m
        assert "ERIKA" not in m and "BEISPIEL" not in m and "1111111111" not in m, m


def test_zeitfenster():
    ja = [datetime(2026, 12, 6, 8, 0), datetime(2026, 12, 3, 17, 45), datetime(2027, 3, 1, 15, 0)]
    nein = [datetime(2026, 12, 4, 15, 0), datetime(2026, 12, 5, 15, 0), datetime(2026, 12, 3, 7, 59),
            datetime(2026, 12, 3, 18, 0), datetime(2026, 10, 29, 15, 0), datetime(2027, 4, 1, 15, 0)]
    assert all(map(rk.im_zeitfenster, ja)) and not any(map(rk.im_zeitfenster, nein))


def test_versand_und_keine_doppelmail():
    conn = db()
    mails = [roh(n) for n in ALLE_NEU if n != "direkt_en"]
    erg, bote = lauf(conn, mails + mails)          # dieselbe Mail in zwei Ordnern
    assert erg.gesendet == 6 and erg.fehler == 0 and erg.warnungen == 0, erg
    m = bote.mails[0]
    assert "Rezeption von 14 bis 18 Uhr geschlossen" in str(m["Subject"])
    text = m.get_body(("plain",)).get_content()
    assert "Einchecken kannst Du von 18:00 bis 22:00" in text and "check in between 6" in text
    assert m["Bcc"] is None
    erg, bote = lauf(conn, mails)
    assert not bote.mails, erg


def test_anrede_und_kopie():
    erg, bote = lauf(db(), [roh("ota_booking")], k=rk.Konfig(kopie_an="kopie@example.com"))
    html = bote.mails[0].get_body(("html",)).get_content()
    assert "Hallo Erika," in html and "Hi Erika," in html and "{{" not in html
    assert bote.mails[0]["Bcc"] == "kopie@example.com"


def test_ausschluesse():
    # Storno nach der Buchung
    storno = roh("ota_storno", r=[("12:30:00", "12:45:00")])
    assert not lauf(db(), [storno, roh("ota_booking")])[1].mails
    # Anreise nicht heute
    assert not lauf(db(), [roh("ota_booking", r=[("Arrival: 2026-12-03", "Arrival: 2026-12-09")])])[1].mails
    # Benachrichtigung von gestern oder vor dem CSV-Export
    assert not lauf(db(), [roh("ota_booking", r=[("Thu, 03 Dec", "Wed, 02 Dec")])])[1].mails
    assert not lauf(db(), [roh("ota_booking", r=[("12:30:00", "01:00:00")])])[1].mails
    # in der heutigen CSV (OTA über die Adresse, direkt über die Buchungsnummer)
    conn = db()
    gast(conn, "test.111@guest.booking.com")
    gast(conn, "andere@example.org", "410200-20-90001")
    assert not lauf(conn, [roh("ota_booking"), roh("direkt_de")])[1].mails
    # Ausnahmeliste
    k = rk.Konfig(ausnahmen=frozenset({"@guest.trip.com"}))
    assert not lauf(db(), [roh("ota_ctrip")], k=k)[1].mails
    # ohne heutigen CSV-Import wird nichts gesendet
    for conn in (db(None), db(date(2026, 12, 2))):
        erg, bote = lauf(conn, [roh("ota_booking")])
        assert erg.fehler == 1 and not bote.mails
    # zwei Buchungen desselben Gasts: eine Mail
    assert len(lauf(db(), [roh("direkt_de"), roh("direkt_en")])[1].mails) == 1


def test_vorschau_und_test():
    conn, ziel = db(), Path(tempfile.mkdtemp())
    erg, bote = lauf(conn, [roh("ota_booking")], "vorschau", k=rk.Konfig(vorschau_dir=ziel))
    assert erg.vorschau == 1 and not bote.mails and len(list(ziel.glob("kurzmail_*.html"))) == 1
    erg, bote = lauf(conn, [roh("ota_booking")], "test", test_an="ich@example.com",
                     k=rk.Konfig(kopie_an="kopie@example.com"))
    assert bote.mails[0]["To"] == "ich@example.com" and bote.mails[0]["Bcc"] is None
    assert conn.execute("SELECT COUNT(*) FROM kurzmail_log").fetchone()[0] == 0


def test_warnung_einmalig():
    conn = db()
    kaputt = roh("ota_booking", r=[("Arrival:", "Anreise:")])
    erg, bote = lauf(conn, [kaputt])
    assert erg.warnungen == 1 and bote.mails[0]["To"] == "info@babelfish-hostel.de"
    text = bote.mails[0].get_body(("plain",)).get_content()
    assert "Arrival" in text and "guest.booking.com" not in text
    assert not lauf(conn, [kaputt])[1].mails


def test_warnung_mit_pruefergebnis():
    conn = db()
    erg, bote = lauf(conn, [roh("ota_booking", r=[("dkim=pass", "dkim=fail")])])
    text = bote.mails[0].get_body(("plain",)).get_content()
    assert "Echtheitsprüfung" in text and "Authentication-Results:" in text and "dkim=fail" in text
    assert "guest.booking.com" not in text


def test_fehler_beim_senden():
    conn = db()
    for _ in range(4):
        lauf(conn, [roh("ota_booking")], bote=Postbote(VersandFehler("HTTP 503", False)))
    z = conn.execute("SELECT status, versuche FROM kurzmail_log").fetchone()
    assert (z["status"], z["versuche"]) == ("fehler", 3), dict(z)
    conn = db()
    lauf(conn, [roh("ota_booking")], bote=Postbote(VersandFehler("HTTP 400", True)))
    assert not lauf(conn, [roh("ota_booking")])[1].mails


def test_loeschfrist():
    conn = db()
    lauf(conn, [roh("ota_booking")])
    loesche_alte_gaeste(conn, 30, heute=date(2027, 1, 10))
    assert conn.execute("SELECT COUNT(*) FROM kurzmail_log").fetchone()[0] == 0


class FakeImap:
    ORDNER = [b'(\\HasNoChildren) "/" INBOX', b'(\\HasChildren) "/" "2026"',
              b'(\\HasNoChildren) "/" "2026/12_Dezember"', b'(\\HasNoChildren) "/" "2026/11_November"',
              b'(\\HasNoChildren) "/" "2025/12_Dezember"', b'(\\HasNoChildren) "/" "2027/03_M&AOQ-rz"']

    def __init__(self, inhalt):
        self.inhalt, self.aktuell, self.aufrufe = inhalt, None, []

    def list(self):
        return "OK", self.ORDNER

    def select(self, name, readonly=False):
        assert readonly, "Postfach darf nur lesend geöffnet werden"
        self.aktuell = name.strip('"')
        return "OK", [b"1"]

    def search(self, _, kriterium):
        self.aufrufe.append(kriterium)
        treffer = self.inhalt.get(self.aktuell, []) if "assd.com" in kriterium else []
        return "OK", [" ".join(str(i + 1) for i in range(len(treffer))).encode()]

    def fetch(self, nr, was):
        assert was == "(BODY.PEEK[])"
        return "OK", [(b"x", self.inhalt[self.aktuell][int(nr) - 1])]

    def logout(self):
        pass


def test_postfach():
    assert rk.monatsordner(FakeImap.ORDNER, HEUTE) == ["2026/12_Dezember"]
    assert rk.monatsordner(FakeImap.ORDNER, date(2027, 3, 1)) == ["2027/03_M&AOQ-rz"]
    imap = FakeImap({"2026/12_Dezember": [b"verschoben"], "INBOX": [b"neu"]})
    mails, ordner = rk.lese_postfach(imap, HEUTE)
    assert mails == [b"neu", b"verschoben"] and ordner == ["INBOX", "2026/12_Dezember"]
    assert "SINCE 02-Dec-2026" in imap.aufrufe[0]

    def oeffne(postfach):
        if postfach.startswith("booking"):
            raise OSError("kein Zugriff")
        return FakeImap({"INBOX": [b"neu"]})

    mails, fehler = rk.hole_mails(rk.Konfig(), HEUTE, oeffne)
    assert mails == [b"neu"] and len(fehler) == 1 and "booking@" in fehler[0]

    # Ordnername mit Nicht-ASCII-Zeichen (Server liefert UTF-8): Fehlermeldung statt Absturz
    class Utf8Imap(FakeImap):
        ORDNER = FakeImap.ORDNER + ['(\\HasNoChildren) "/" "2026/12_Dezember\u00e4"'.encode("utf-8")]

    mails, fehler = rk.hole_mails(rk.Konfig(), HEUTE, lambda p: Utf8Imap({"INBOX": [b"neu"]}))
    assert len(fehler) == 2 and not mails, fehler


def test_mime_ohne_verstuemmelung():
    """Regression: Mit quoted-printable und LF-Zeilenenden wurden im Empfangsweg Zeichen durch '=' ersetzt."""
    import re
    from email.policy import SMTP
    from graph_mail import baue_mime
    k = rk.render_kurzmail("Elias")
    msg = baue_mime("info@babelfish-hostel.de", "gast@example.com", k["betreff"], k["html"], k["text"])
    raw = msg.as_bytes(policy=SMTP)
    assert not re.search(rb"(?<!\r)\n", raw), "Zeilenenden müssen CRLF sein"
    assert b"quoted-printable" not in raw.lower()
    zurueck = email.message_from_bytes(raw, policy=policy.default)
    assert zurueck.get_body(("html",)).get_content().replace("\r\n", "\n").strip() == k["html"].strip()
    assert zurueck.get_body(("plain",)).get_content().replace("\r\n", "\n").strip() == k["text"].strip()
    assert "Unsere Rezeption ist heute von 14:00 bis 18:00" in zurueck.get_body(("html",)).get_content()


def test_immer_nie_live():
    os.environ["KURZMAIL_MODUS"] = "live"
    try:
        assert rk.main(["--immer"], env_pfad=Path("/nicht/vorhanden")) == 2
    finally:
        del os.environ["KURZMAIL_MODUS"]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("OK", name)
    print("Alle Tests bestanden.")
