#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
buchungsmail.py - Liest die Buchungsbenachrichtigungen für die Kurzmail aus.

Zwei Formate:
    ota     ChannelManager (ASSD) an booking@: reiner Text, Betreff
            "... New booking|modification|cancellation from channel <Kanal> - Ref: <Nummer>"
    direkt  Buchung über die Website an info@: base64-kodiert, Betreff
            "Online-Buchung: <Buchungsnummer> ..." bzw. "Online-Booking: ..."

Reine Funktionen ohne Netzwerk und ohne Datenbank.
Fehlermeldungen enthalten keine Gästedaten.
"""

import re
from dataclasses import dataclass
from datetime import date, datetime
from email.message import EmailMessage
from email.utils import parseaddr, parsedate_to_datetime
from typing import Optional

OTA_ABSENDER = "no-reply-hostels@assd.com"
DIREKT_ABSENDER = "info@babelfish-hostel.de"

OTA_BETREFF = re.compile(r"\bNew (\w+) from channel (.+?) - Ref:\s*(\S+)\s*$")
DIREKT_BETREFF = re.compile(r"^Online-(?:Buchung|Booking):\s*(\d+-\d+-\d+)\b")
OTA_ARTEN = {"booking": "neu", "modification": "aenderung", "cancellation": "storno"}
EMAIL_MUSTER = re.compile(r"^[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+$")


class ParseFehler(Exception):
    """Die Mail ist eine Buchungsbenachrichtigung, lässt sich aber nicht sicher auswerten."""


@dataclass
class Buchung:
    quelle: str                 # 'ota' oder 'direkt'
    art: str                    # 'neu', 'aenderung' oder 'storno'
    ref: str                    # OTA: Referenz des Kanals; direkt: Buchungsnummer
    kanal: str
    email: str                  # Gästeadresse, kleingeschrieben (bei Stornos evtl. leer)
    anreise: date
    vorname: Optional[str]
    datum: datetime             # Date-Header der Benachrichtigung (mit Zeitzone)


def _betreff(msg: EmailMessage) -> str:
    return " ".join(str(msg["Subject"] or "").split())


def mail_datum(msg: EmailMessage) -> Optional[datetime]:
    """Date-Header in der Zeitzone des Rechners, None wenn unlesbar."""
    try:
        d = parsedate_to_datetime(str(msg["Date"]))
    except (TypeError, ValueError):
        return None
    return d.astimezone() if d else None


def quelle_von(msg: EmailMessage) -> Optional[str]:
    """'ota', 'direkt' oder None (keine Buchungsbenachrichtigung)."""
    absender = parseaddr(str(msg["From"] or ""))[1].lower()
    betreff = _betreff(msg)
    if absender == OTA_ABSENDER and " from channel " in betreff:
        return "ota"
    if absender == DIREKT_ABSENDER and DIREKT_BETREFF.match(betreff):
        return "direkt"
    return None


def pruefe_echtheit(msg: EmailMessage, quelle: str) -> None:
    """Prüft das Ergebnis, das Exchange beim Empfang eingetragen hat.

    Es zählt nur der oberste Authentication-Results-Header (vom eigenen Server);
    weiter unten stehende könnte der Absender selbst mitgeschickt haben.
    OTA: SPF, DKIM und DMARC. Direktbuchung: nur DMARC (DKIM schlägt dort immer fehl).

    Raises:
        ParseFehler: Prüfung nicht bestanden.
    """
    kopf = msg.get_all("Authentication-Results") or []
    erg = " ".join(str(kopf[0]).split()).lower() if kopf else ""
    domain = "assd.com" if quelle == "ota" else "babelfish-hostel.de"
    noetig = [f"header.from={domain}"]
    if quelle == "ota":
        noetig += ["spf=pass", "dkim=pass", f"header.d={domain}"]
        # assd.com hat evtl. keinen (abrufbaren) DMARC-Eintrag: Exchange meldet
        # dann "bestguesspass". Mit SPF und DKIM, beide zur Absenderdomain
        # passend, ist die Mail trotzdem echt.
        if not re.search(r"dmarc=(?:best[a-z]*)?pass(?![\w.-])", erg):
            raise ParseFehler("Echtheitsprüfung nicht bestanden (dmarc=pass fehlt)")
    else:
        noetig.append("dmarc=pass")
    for teil in noetig:
        if not re.search(re.escape(teil) + r"(?![\w.-])", erg):
            raise ParseFehler(f"Echtheitsprüfung nicht bestanden ({teil} fehlt)")


def _text(msg: EmailMessage) -> str:
    teil = msg.get_body(preferencelist=("plain",))
    if teil is None:
        raise ParseFehler("kein Textteil")
    try:
        return teil.get_content().replace("\r\n", "\n").replace("\xa0", " ")
    except (LookupError, ValueError) as exc:
        raise ParseFehler("Textteil nicht lesbar") from exc


def _feld(text: str, muster: str, name: str) -> str:
    treffer = re.search(muster, text, flags=re.M)
    if not treffer:
        raise ParseFehler(f"Feld '{name}' nicht gefunden")
    return treffer.group(1).strip()


def _email(wert: str) -> str:
    if not EMAIL_MUSTER.match(wert):
        raise ParseFehler("Gästeadresse ungültig")
    return wert.lower()


def _datum(wert: str, fmt: str) -> date:
    try:
        return datetime.strptime(wert, fmt).date()
    except ValueError as exc:
        raise ParseFehler("Anreisedatum nicht lesbar") from exc


def _ota_email(text: str) -> str:
    """Gästeadresse aus der OTA-Mail; die Fehlermeldung unterscheidet 'leer' und 'fehlt'.

    Bei fehlendem Feld nennt sie die Feldnamen der Mail (nur die Beschriftungen vor dem
    Doppelpunkt, keine Werte), damit ein geändertes Format ohne die Originalmail erkennbar ist.
    """
    treffer = re.search(r"^(?:Primary )?Guest Email:[ \t]*(\S*)", text, flags=re.M)
    if treffer and treffer.group(1):
        return _email(treffer.group(1))
    # Manche Buchungen (Booking.com) liefern nur die Adresse des Buchenden.
    booker = re.search(r"^Booker Email:[ \t]*(\S+)", text, flags=re.M)
    if booker:
        return _email(booker.group(1))
    # Manche Benachrichtigungen (z. B. Expedia-Stornos) tragen die Adresse in der Namenszeile ein.
    name = re.search(r"^(?:Primary )?Guest Name:[ \t]*(.*)$", text, flags=re.M)
    if name:
        for wort in name.group(1).split():
            wort = wort.strip("<>(),;")
            if "@" in wort:
                return _email(wort)
    if treffer:
        raise ParseFehler("Feld 'Guest Email' ist leer (der Kanal hat keine Gästeadresse übermittelt)")
    felder = []
    for name in re.findall(r"^([A-Za-z][A-Za-z ()./-]{0,40}):", text, flags=re.M):
        if name not in felder:
            felder.append(name)
    raise ParseFehler("Feld 'Guest Email' nicht gefunden (Felder in der Mail: "
                      + (", ".join(felder[:15]) or "keine") + ")")


def _vorname_ota(text: str) -> Optional[str]:
    teile = []
    for muster in (r"^(?:Primary )?Guest Name:[ \t]*(.*)$", r"^Booker Name:[ \t]*(.*)$"):
        treffer = re.search(muster, text, flags=re.M)
        teile = [w for w in treffer.group(1).split() if "@" not in w] if treffer else []
        if teile:
            break
    return teile[0] if teile else None


def _lese_ota(msg: EmailMessage, datum: datetime) -> Buchung:
    treffer = OTA_BETREFF.search(_betreff(msg))
    if not treffer:
        raise ParseFehler("Betreff hat ein unbekanntes Format")
    wort, kanal, ref = treffer.groups()
    art = OTA_ARTEN.get(wort.lower())
    if not art:
        raise ParseFehler(f"unbekannte Art der Benachrichtigung ('New {wort}')")
    text = _text(msg)
    try:
        email = _ota_email(text)
    except ParseFehler:
        if art != "storno":
            raise
        email = ""      # Bei einer Stornierung wird nie gesendet, die Adresse wird nicht gebraucht
    return Buchung(
        quelle="ota", art=art, ref=ref, kanal=kanal.strip(),
        email=email,
        anreise=_datum(_feld(text, r"^Arrival:[ \t]*(\d{4}-\d{2}-\d{2})[ \t]*$", "Arrival"), "%Y-%m-%d"),
        vorname=_vorname_ota(text), datum=datum)


def _lese_direkt(msg: EmailMessage, datum: datetime) -> Buchung:
    nummer = DIREKT_BETREFF.match(_betreff(msg)).group(1)
    text = _text(msg)
    # Erster Zeitraum der Buchung, z. B. "03/12/26 Do - 05/12/26 Sa = 2 Nächte"
    anreise = _feld(text, r"^[ \t]*(\d{2}/\d{2}/\d{2})[ \t]+\w{2,3}[ \t]+-[ \t]+\d{2}/\d{2}/\d{2}", "Anreise")
    # Die Mail enthält zuerst die Adresse des Hostels: Gastdaten gelten erst ab "Vorname:" / "First name:"
    kopf = re.search(r"^(?:Vorname|First name):[ \t]*(.*)$", text, flags=re.M)
    if not kopf:
        raise ParseFehler("Gastdaten (Vorname/First name) nicht gefunden")
    email = _email(_feld(text[kopf.end():], r"^E-?[Mm]ail:[ \t]*(\S+)", "E-Mail des Gasts"))
    if email == DIREKT_ABSENDER:
        raise ParseFehler("als Gästeadresse wurde die Hostel-Adresse gelesen")
    teile = kopf.group(1).split()
    return Buchung(quelle="direkt", art="neu", ref=nummer, kanal="Website", email=email,
                   anreise=_datum(anreise, "%d/%m/%y"), vorname=teile[0] if teile else None, datum=datum)


def lese_buchung(msg: EmailMessage) -> Optional[Buchung]:
    """Buchung aus einer Mail (mit policy.default eingelesen).

    Returns:
        None, wenn die Mail keine Buchungsbenachrichtigung ist.

    Raises:
        ParseFehler: Benachrichtigung erkannt, aber nicht echt oder nicht vollständig lesbar.
    """
    quelle = quelle_von(msg)
    if not quelle:
        return None
    pruefe_echtheit(msg, quelle)
    datum = mail_datum(msg)
    if not datum:
        raise ParseFehler("Date-Header nicht lesbar")
    return _lese_ota(msg, datum) if quelle == "ota" else _lese_direkt(msg, datum)
