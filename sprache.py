"""Sprache der Oberfläche und der Meldungen. Die deutschen Texte stehen im Programm, die englischen in texte_en.py:

    T("Erkennen")                                    "Erkennen" oder "Recognize"
    T("Seite {seite} von {n}", seite=3, n=12)        Werte über ihren Namen
    Tn(n, "{n} Datei", "{n} Dateien")                Einzahl und Mehrzahl

waehle("auto") folgt Windows: deutsch, wenn Windows deutsch ist, sonst englisch. Ohne waehle() bleibt es bei Deutsch (Prüfwerkzeuge).
Welche Texte fehlen oder nicht mehr gebraucht werden, zeigt test/sprache_test.py."""
import ctypes

from texte_en import EN

SPRACHEN = ("auto", "de", "en")
_aktiv = "de"


def windows_sprache():
    try:
        return "de" if ctypes.windll.kernel32.GetUserDefaultUILanguage() & 0x3FF == 0x07 else "en"
    except (AttributeError, OSError):
        return "en"


def waehle(wahl):
    """"auto", "de" oder "en"; gilt für alle folgenden Texte"""
    global _aktiv
    _aktiv = wahl if wahl in ("de", "en") else windows_sprache()


def aktiv():
    return _aktiv


def T(text, /, **werte):
    if _aktiv == "en":
        text = EN.get(text, text)
    return text.format(**werte) if werte else text


def Tn(n, einzahl, mehrzahl, /, **werte):
    return T(einzahl if n == 1 else mehrzahl, n=zahl(n), **werte)


def zahl(n):
    """1234 -> "1.234" oder "1,234" """
    return f"{n:,}" if _aktiv == "en" else f"{n:,}".replace(",", ".")


def komma(x, stellen=1):
    """1.25 -> "1,2" oder "1.2" """
    return f"{x:.{stellen}f}" if _aktiv == "en" else f"{x:.{stellen}f}".replace(".", ",")


def prozent(x):
    """Anteil 0..1 -> "59 %" oder "59%"; vor dem Ende nie 100"""
    v = int(x * 100) if x < 1 else 100
    return f"{v}%" if _aktiv == "en" else f"{v} %"
