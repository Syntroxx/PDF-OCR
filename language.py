"""Language of the user interface and the messages. The program contains the English texts, the German ones are in texts_de.py:

    T("Recognize")                                   "Recognize" or "Erkennen"
    T("Page {page} of {n}", page=3, n=12)            values by name
    Tn(n, "{n} file", "{n} files")                   singular and plural

choose("auto") follows Windows: German if Windows is German, otherwise English. Without choose() it stays German (test tools).
test/sprache_test.py shows which texts are missing or no longer needed."""
import ctypes

from texts_de import DE

LANGUAGES = ("auto", "de", "en")
_language = "de"


def windows_language():
    try:
        return "de" if ctypes.windll.kernel32.GetUserDefaultUILanguage() & 0x3FF == 0x07 else "en"
    except (AttributeError, OSError):
        return "en"


def choose_language(choice):
    """"auto", "de" or "en"; applies to all following texts"""
    global _language
    _language = choice if choice in ("de", "en") else windows_language()


def active_language():
    return _language


def T(text, /, **values):
    if _language == "de":
        text = DE.get(text, text)
    return text.format(**values) if values else text


def Tn(n, singular, plural, /, **values):
    return T(singular if n == 1 else plural, n=number(n), **values)


def number(n):
    """1234 -> "1.234" or "1,234" """
    return f"{n:,}" if _language == "en" else f"{n:,}".replace(",", ".")


def decimal(x, places=1):
    """1.25 -> "1,2" or "1.2" """
    return f"{x:.{places}f}" if _language == "en" else f"{x:.{places}f}".replace(".", ",")


def percentage(x):
    """Share 0..1 -> "59 %" or "59%"; never 100 before the end"""
    v = int(x * 100) if x < 1 else 100
    return f"{v}%" if _language == "en" else f"{v} %"
