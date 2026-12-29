#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
rezeption.py - Winterregel der Rezeption, an einer Stelle für Pre-Arrival-Mail und Kurzmail.

Von 14:00 bis 18:00 Uhr ist die Rezeption geschlossen, aber nur im Winter (1. November bis 31. März)
und nur von Sonntag bis Donnerstag. An allen anderen Tagen ist sie durchgehend von 8:00 bis 22:00 Uhr besetzt.

Reine Funktionen ohne Netzwerk und ohne Datenbank.
"""

from datetime import date

WINTER_MONATE = (11, 12, 1, 2, 3)
PAUSE_WOCHENTAGE = (6, 0, 1, 2, 3)          # date.weekday(): So, Mo, Di, Mi, Do

PAUSE = "PAUSE"                              # Winter und So-Do: Rezeption 14-18 Uhr geschlossen
DURCHGEHEND = "DURCHGEHEND"                  # sonst: Rezeption durchgehend 8-22 Uhr


def ist_pausetag(tag: date) -> bool:
    """True, wenn die Rezeption an diesem Tag von 14 bis 18 Uhr geschlossen ist."""
    return tag.month in WINTER_MONATE and tag.weekday() in PAUSE_WOCHENTAGE


def weichenstellung(anreise: date) -> str:
    """PAUSE oder DURCHGEHEND, maßgeblich ist der Anreisetag.

    Raises:
        ValueError: Wenn kein Datum übergeben wird (die Mail darf dann nicht ohne Check-in-Infos rausgehen).
    """
    if not isinstance(anreise, date):
        raise ValueError(f"Anreisedatum fehlt oder ist unlesbar: {anreise!r}")
    return PAUSE if ist_pausetag(anreise) else DURCHGEHEND
