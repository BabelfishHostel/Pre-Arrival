#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
render.py - baut aus Vorlage und Gastdaten die fertige Mail.

Reine Funktionen ohne Netzwerk und ohne Datenbank, damit sie leicht testbar sind.
Wochentage und Monate sind fest hinterlegt (unabhängig von der Systemsprache).
"""

import html
import re
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, List, Optional

from rezeption import DURCHGEHEND, PAUSE, weichenstellung
from leistungen import leistungen_html, mehrere_pfade, parse_leistungen, parse_pfade, pfade_html

VORLAGEN_DIR = Path(__file__).resolve().parent / "templates"

BETREFF = {
    "de": "Deine Anreise im Babelfish Hostel – alles Wichtige auf einen Blick",
    "en": "Your arrival at Babelfish Hostel – everything at a glance",
}
WOCHENTAG = {
    "de": ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"],
    "en": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
}
MONAT = {
    "de": ["Jan", "Feb", "Mär", "Apr", "Mai", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dez"],
    "en": ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
}


def datum_lang(d: date, sprache: str) -> str:
    """'Fr, 9. Okt 2026' bzw. 'Fri, 9 Oct 2026'."""
    wt, mo = WOCHENTAG[sprache][d.weekday()], MONAT[sprache][d.month - 1]
    return f"{wt}, {d.day}. {mo} {d.year}" if sprache == "de" else f"{wt}, {d.day} {mo} {d.year}"


WOCHENTAG_VOLL = {
    "de": ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"],
    "en": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
}
MONAT_VOLL = {
    "de": ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober",
           "November", "Dezember"],
    "en": ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December"],
}


def datum_voll(d: date, sprache: str) -> str:
    """'Mittwoch, 30. Dezember' bzw. 'Wednesday, 30 December' (ohne Jahr)."""
    wt, mo = WOCHENTAG_VOLL[sprache][d.weekday()], MONAT_VOLL[sprache][d.month - 1]
    return f"{wt}, {d.day}. {mo}" if sprache == "de" else f"{wt}, {d.day} {mo}"


def datum_kurz(d: date, sprache: str) -> str:
    """'Mi, 7. Okt' bzw. 'Wed, 7 Oct' (ohne Jahr)."""
    wt, mo = WOCHENTAG[sprache][d.weekday()], MONAT[sprache][d.month - 1]
    return f"{wt}, {d.day}. {mo}" if sprache == "de" else f"{wt}, {d.day} {mo}"


def datum_ohne_wochentag(d: date, sprache: str) -> str:
    """'7. Okt 2026' bzw. '7 Oct 2026'."""
    mo = MONAT[sprache][d.month - 1]
    return f"{d.day}. {mo} {d.year}" if sprache == "de" else f"{d.day} {mo} {d.year}"


def betrag_text(betrag: float, sprache: str) -> str:
    """'528,00 EUR' bzw. 'EUR 528.00'."""
    if sprache == "de":
        return f"{betrag:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") + " EUR"
    return f"EUR {betrag:,.2f}"


def naechte_text(n: int, sprache: str) -> str:
    if sprache == "de":
        return f"{n} Nächte" if n != 1 else "1 Nacht"
    return f"{n} nights" if n != 1 else "1 night"


def gaeste_text(n: Optional[int], sprache: str) -> str:
    n = n or 1
    if sprache == "de":
        return f"{n} Gäste" if n != 1 else "1 Gast"
    return f"{n} guests" if n != 1 else "1 guest"


def anrede(vorname: Optional[str], sprache: str) -> str:
    """Anredezeile inkl. Fallback ('Hallo zusammen,' / 'Hi everyone,')."""
    gruss, fallback = ("Hallo", "Hallo zusammen,") if sprache == "de" else ("Hi", "Hi everyone,")
    name = (vorname or "").strip()
    if not name or any(c.isdigit() for c in name):
        return fallback
    erstes = re.split(r"\s+", name)[0].strip("-,.")
    if not erstes:
        return fallback
    if erstes.isupper() and len(erstes) > 1:
        erstes = erstes.title()
    return f"{gruss} {html.escape(erstes)},"


@dataclass
class MailDaten:
    """Alles, was die Vorlage eines Gasts braucht."""

    vorname: Optional[str]
    buchungsnummer: str
    anreise: date
    abreise: date
    personen: Optional[int]
    sprache: str            # 'de' | 'en'
    heute: date
    events_html: str
    paymentlink: Optional[str] = None       # leer = alles bezahlt, kein Zahlungsbereich
    voraus_datum: Optional[date] = None     # gesetzt = Vorauszahlung nötig (CSV Vorausdatum_1)
    schon_eingegangen: Optional[float] = None   # bisher bezahlt (CSV Schon_eingegangen), leer = 0
    zahlbetrag: Optional[float] = None      # Gesamtbetrag (CSV Zahlbetrag)
    restbetrag: Optional[float] = None      # offener Rest (CSV Restbetrag), leer = 0
    vcc: bool = False                       # CSV VCC = yes: mit virtueller Kreditkarte schon bezahlt
    leistungen: Optional[str] = None        # CSV room (roh); leer/unlesbar = kein Leistungsbereich
    kanal: Optional[str] = None             # CSV Kanal (EGB = eigene Website)
    rate: Optional[str] = None              # 'flex' / 'nrf' / 'fix' / 'kuenstler' / None (CSV Rate)
    pfade: Optional[str] = None             # CSV Pfade (roh); mehr als ein Pfad = Pfadliste statt Anreise/Abreise/Dauer/Gäste
    storno_tage: int = 2                    # in den letzten N Tagen vor Anreise nicht mehr kostenfrei


def komplett_bezahlt(d: MailDaten) -> bool:
    """Alles bezahlt: Gesamtbetrag > 0, bereits etwas eingegangen und kein Rest offen."""
    return (d.zahlbetrag or 0) > 0 and (d.schon_eingegangen or 0) > 0 and (d.restbetrag or 0) <= 0


def ota_buchung(d: MailDaten) -> bool:
    """OTA-Buchung = Kanal gefüllt und nicht EGB. Direktbuchung = Kanal EGB oder leer."""
    return bool(d.kanal) and d.kanal != "EGB"


def zahlung_variante(d: MailDaten) -> Optional[str]:
    """Wählt den Zahlungsbereich: None, 'anzahlung', 'rest', 'gesamt' oder 'bezahlt'.

    * 'bezahlt' (ohne Paylink, ohne Button): alles komplett bezahlt, egal welcher Kanal. Dazu zählt auch VCC = yes
      (mit virtueller Kreditkarte bezahlt): hat Vorrang, ein evtl. vorhandener Paylink wird nicht angezeigt.

    Die Zahlungslogik liegt weitgehend bei ASSD (Spalten der CSV); Kanal und Rate zählen nur
    für den Sonderfall Website-Flex (siehe 'anzahlung').

    * Kein Paylink (alles bezahlt): kein Bereich.
    * Schon etwas bezahlt (Schon_eingegangen > 0): 'rest' (Restbetrag offen).
    * Noch nichts bezahlt, aber Vorauszahlung nötig: 'anzahlung'. Das gilt, wenn Vorausdatum gesetzt ist
      ODER (Sonderfall) die Buchung über die eigene Website kommt (Kanal EGB) und die Rate FLEX ist.
    * Sonst: 'gesamt' (keine Anzahlung nötig, Buchung kann im Voraus bezahlt werden).
    """
    if d.vcc:
        return "bezahlt"
    if not d.paymentlink:
        return "bezahlt" if komplett_bezahlt(d) else None
    if (d.schon_eingegangen or 0) > 0:
        return "rest"
    if d.voraus_datum is not None or (d.kanal == "EGB" and d.rate == "flex"):
        return "anzahlung"
    return "gesamt"


def zahlung_aktiv(d: MailDaten) -> bool:
    return zahlung_variante(d) is not None


def anzahlung_offen(d: MailDaten) -> bool:
    return zahlung_variante(d) == "anzahlung"


def storno_letzter_tag(d: MailDaten) -> date:
    """Letzter Tag mit kostenfreier Stornierung: Die letzten `storno_tage` Tage vor der Anreise sind nicht mehr
    kostenfrei, also Anreise - storno_tage - 1 (Anreise 20.11., 2 Tage: 19. und 18.11. kostenpflichtig, letzter
    kostenfreier Tag der 17.11.)."""
    return d.anreise - timedelta(days=d.storno_tage + 1)


def storno_variante(d: MailDaten) -> Optional[str]:
    """Satz zur kostenfreien Stornierung: 'morgen', 'heute', 'datum' (später) oder None (abgelaufen).
    Rate NRF (nicht erstattbar): nie kostenfrei stornierbar, der Satz entfällt komplett."""
    if (d.rate or "").lower() == "nrf":
        return None
    tage = (storno_letzter_tag(d) - d.heute).days
    if tage < 0:
        return None
    return {0: "heute", 1: "morgen"}.get(tage, "datum")


def _block_behalten(text: str, name: str) -> str:
    muster = rf"[ \t]*<!-- BLOCK:{name}:(START|END) -->[ \t]*\n?"
    return re.sub(muster, "", text)


def _block_entfernen(text: str, name: str) -> str:
    muster = rf"[ \t]*<!-- BLOCK:{name}:START -->.*?<!-- BLOCK:{name}:END -->[ \t]*\n?"
    return re.sub(muster, "", text, flags=re.S)


def lade_vorlage(sprache: str) -> str:
    return (VORLAGEN_DIR / f"PreArrival_{sprache.upper()}.html").read_text(encoding="utf-8")


def render_html(vorlage: str, d: MailDaten) -> str:
    """Füllt die Vorlage. Wirft ValueError, wenn Platzhalter übrig bleiben."""
    s = d.sprache
    weiche = weichenstellung(d.anreise)   # zuerst: ohne Anreisedatum geht keine Mail raus (ValueError)
    # Entwickler-Kommentar (enthält Beispiel-Platzhalter) entfernen
    text = re.sub(r"<!-- =+.*?=+ -->\s*", "", vorlage, flags=re.S)

    variante = zahlung_variante(d)
    if variante:
        text = _block_behalten(text, "zahlung")
        text = _block_behalten(text, "zahlung_button") if d.paymentlink and variante != "bezahlt" else _block_entfernen(text, "zahlung_button")
        kuenstler = variante == "anzahlung" and d.rate == "kuenstler"
        for name in ("anzahlung", "anzahlung_kuenstler", "rest", "gesamt", "bezahlt"):
            blk = f"zahlung_{name}"
            aktiv = (name == "anzahlung_kuenstler") if kuenstler else (name == variante)
            text = _block_behalten(text, blk) if aktiv else _block_entfernen(text, blk)
        # AGB-Satz nur bei normaler Anzahlung, nicht bei Künstlern
        text = _block_behalten(text, "zahlung_agb") if variante == "anzahlung" and not kuenstler else _block_entfernen(text, "zahlung_agb")
    else:
        text = _block_entfernen(text, "zahlung")
    storno = storno_variante(d)
    for name in ("morgen", "heute", "datum"):
        blk = f"storno_{name}"
        text = _block_behalten(text, blk) if name == storno else _block_entfernen(text, blk)

    positionen = parse_leistungen(d.leistungen)
    text = _block_behalten(text, "leistungen") if positionen else _block_entfernen(text, "leistungen")

    # Check-in-Tabelle: Weiche nach dem Anreisetag (bei mehreren Pfaden gilt die erste Anreise, d.anreise).
    text = _block_behalten(text, "checkin_pause") if weiche == PAUSE else _block_entfernen(text, "checkin_pause")
    text = _block_behalten(text, "checkin_durchgehend") if weiche == DURCHGEHEND else _block_entfernen(text, "checkin_durchgehend")

    mehrpfad = mehrere_pfade(d.pfade)
    text = _block_entfernen(text, "einzelpfad") if mehrpfad else _block_behalten(text, "einzelpfad")
    text = _block_behalten(text, "mehrpfad") if mehrpfad else _block_entfernen(text, "mehrpfad")

    ota = ota_buchung(d)
    text = _block_entfernen(text, "nichtanreise_direkt") if ota else _block_behalten(text, "nichtanreise_direkt")
    text = _block_behalten(text, "nichtanreise_ota") if ota else _block_entfernen(text, "nichtanreise_ota")

    werte: Dict[str, str] = {
        "anrede": anrede(d.vorname, s),
        "buchungsnummer": html.escape(d.buchungsnummer),
        "anreise": datum_lang(d.anreise, s),
        "anreise_lang": datum_voll(d.anreise, s),
        "abreise": datum_lang(d.abreise, s),
        "naechte": naechte_text(max((d.abreise - d.anreise).days, 1), s),
        "gaeste": gaeste_text(d.personen, s),
        "events": d.events_html,
        "stornofrist": datum_kurz(storno_letzter_tag(d), s),
    }
    if positionen:
        werte["leistungen_html"] = leistungen_html(positionen, d.zahlbetrag, s, d.rate)
    if mehrpfad:
        werte["pfade_html"] = pfade_html(parse_pfade(d.pfade), s)
    if variante and variante != "bezahlt" and d.paymentlink:
        werte["paymentlink"] = html.escape(d.paymentlink, quote=True)
    for key, wert in werte.items():
        text = text.replace("{{" + key + "}}", wert)

    text = re.sub(r"[ \t]*<!--.*?-->[ \t]*\n?", "", text, flags=re.S)  # restliche Kommentare entfernen
    rest = re.findall(r"\{\{\w+\}\}|BLOCK:\w+:(?:START|END)", text)
    if rest:
        raise ValueError(f"Nicht ersetzte Platzhalter/Marker: {sorted(set(rest))}")
    return text


def html_zu_text(h: str) -> str:
    """Einfache Text-Alternative aus dem HTML (für Mailclients ohne HTML)."""
    t = re.sub(r"(?s)<!--.*?-->", "", h)
    t = re.sub(r"(?is)<(style|head|script).*?</\1>", "", t)
    t = re.sub(r"(?i)<br\s*/?>(?=\w+&nbsp;\d)", " ", t)   # Zeitangabe '8:00<br>bis&nbsp;14:00' bleibt in einer Zeile
    t = re.sub(r"(?i)<br\s*/?>", "\n", t)
    t = re.sub(r"(?i)<a\s[^>]*href=\"([^\"]+)\"[^>]*>(.*?)</a>", r"\2 (\1)", t, flags=re.S)
    t = re.sub(r"(?i)</td>", " ", t)
    t = re.sub(r"(?i)</(p|h1|h2|h3|tr|li|table|div)>", "\n", t)
    t = re.sub(r"(?s)<[^>]+>", "", t)
    t = html.unescape(t).replace("\xa0", " ")
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r" *\n *", "\n", t)
    return re.sub(r"\n{3,}", "\n\n", t).strip() + "\n"


def render_mail(d: MailDaten) -> Dict[str, str]:
    """Liefert {'betreff', 'html', 'text'} für einen Gast."""
    h = render_html(lade_vorlage(d.sprache), d)
    return {"betreff": BETREFF[d.sprache], "html": h, "text": html_zu_text(h)}
