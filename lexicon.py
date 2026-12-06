"""Wörterbuch-Prüfung und Umlaut-Korrektur für OCR-Ergebnisse.

Die Wortlisten stammen aus den Tesseract-Sprachmodellen (deu/eng, extrahiert mit dawg2wordlist).
Deutsche Komposita ("Solidaritätszuschlag") werden aus bekannten Teilwörtern zusammengesetzt erkannt.
"""

import functools
import itertools
import re
import sys
import threading
from pathlib import Path

_APP_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
WORDLIST_DIR = _APP_DIR / "wordlists"
EDGE_PUNCT = ".,;:!?()[]{}\"'„“”‚‘’«»-–—/*·"
FUGEN = ("", "s", "es", "n", "en", "-")
# Kurze Hauptwörter, die eine Zusammensetzung beenden dürfen ("Katasteramt", "Kulturart"). Nur diese: die Wortlisten führen
# auch "Hat" und "Und" großgeschrieben (Satzanfang), und "Karteund" soll kein Wort sein
KURZE_NOMEN = frozenset("Amt Art Bad Bau Eis Erz Gas Gut Hof Lot Mal Maß Ort Rad Rat See Tag Tal Tor Typ Weg Zug".split())

NUMBER_RE = re.compile(
    r"^[+-]?("
    r"\d{1,3}(\.\d{3})+(,\d+)?"      # 12.345,67
    r"|\d+(,\d+)?"                   # 1234,5
    r"|\d+(\.\d+)?"                  # 12.5
    r"|\d{1,2}\.\d{1,2}\.(\d{2}|\d{4})"  # Datum
    r"|\d{1,2}:\d{2}(:\d{2})?"       # Uhrzeit
    r")(%|€|°|°C)?$")

# Weitere typische Verwechslungen – nur bei unsicher gelesenen Wörtern angewendet,
# damit unbekannte Namen nicht "korrigiert" werden.
GENERAL_CONFUSIONS = [("n", "ri"), ("ri", "n"), ("i", "l"), ("l", "i"), ("I", "l"), ("a", "o"), ("o", "a"),
                      ("rn", "m"), ("m", "rn"), ("c", "e"), ("e", "c"), ("!", "l"), ("|", "l"), ("1", "l"),
                      ("t", "l"), ("l", "t"), ("f", "t"), ("f", "l"), ("i", "t"), ("h", "b"), ("b", "h"), ("0", "o"),
                      ("u", "n"), ("n", "u"), ("a", "g"), ("q", "g"), ("l", "I"), ("ii", "n")]
# Seltenere Verwechslungen: nur, wenn die obigen nichts ergeben (sonst würden aus eindeutigen Fällen
# mehrdeutige, z.B. "arün" -> "grün" oder "arun")
RARE_CONFUSIONS = [("/", "l"), ("in", "m"), ("m", "in"), ("t", "f"), ("/", "")]
# Störpunkte über Vokalen werden als Umlaut gelesen ("Kündennummer") – auch bei hoher Konfidenz, aber nur
# mit deutschem Ergebnis (sonst "vulgär" -> "vulgar")
SPECK_SUBS = [("ä", "a"), ("ö", "o"), ("ü", "u"), ("Ä", "A"), ("Ö", "O"), ("Ü", "U")]

# Typische Tesseract-Verwechslungen bei Umlauten und ß: (gelesen, richtig)
CONFUSIONS = [("a", "ä"), ("o", "ö"), ("u", "ü"), ("A", "Ä"), ("O", "Ö"), ("U", "Ü"),
              ("B", "ß"), ("ii", "ü"), ("ii", "ä"), ("i", "ä"), ("ia", "ä"), ("d", "ä"),
              ("é", "ä"), ("á", "ä"), ("6", "ö"), ("R", "ß"), ("f", "ß"), ("fi", "ü"), ("li", "ü"),
              ("ti", "ü"), ("tt", "ü")]
# Reine Vokal->Umlaut-Ersetzungen erzeugen aus gültig aussehenden Wörtern leicht andere gültige
# Formen ("zugegangen" -> "zuge|gängen"); sie zählen nur bei echten Wörterbuch-Treffern.
VOWEL_SUBS = {("a", "ä"), ("o", "ö"), ("u", "ü"), ("A", "Ä"), ("O", "Ö"), ("U", "Ü")}
UMLAUT_SUBS = set(CONFUSIONS)


# Umlautlose Schreibungen, die in den Tesseract-Wortlisten stehen, aber im Deutschen praktisch
# nur als OCR-/Tippfehler vorkommen. Sie gelten als ungültig und werden korrigiert.
TRANSLIT = {
    "fur": "für", "uber": "über", "konnen": "können", "mussen": "müssen", "durfen": "dürfen",
    "moglich": "möglich", "moglichst": "möglichst", "moglichkeit": "möglichkeit", "moglichkeiten": "möglichkeiten",
    "nachste": "nächste", "nachsten": "nächsten", "nachster": "nächster", "nachstes": "nächstes",
    "naturlich": "natürlich", "wahrend": "während", "spater": "später", "fruher": "früher",
    "zuruck": "zurück", "uberhaupt": "überhaupt", "gegenuber": "gegenüber", "daruber": "darüber",
    "woruber": "worüber", "hieruber": "hierüber", "dafur": "dafür", "wofur": "wofür", "hierfur": "hierfür",
    "prufung": "prüfung", "prufen": "prüfen", "gepruft": "geprüft", "gebuhr": "gebühr", "gebuhren": "gebühren",
    "losung": "lösung", "losungen": "lösungen", "verhaltnis": "verhältnis", "abhangigkeit": "abhängigkeit",
    "abhangig": "abhängig", "vollig": "völlig", "erwahnt": "erwähnt", "ungefahr": "ungefähr",
    "ubersicht": "übersicht", "uberweisung": "überweisung", "anderung": "änderung", "anderungen": "änderungen",
    "ubernahme": "übernahme", "ubertrag": "übertrag", "ubergabe": "übergabe", "ubung": "übung",
    "ubertragung": "übertragung", "ausfuhrung": "ausführung", "durchfuhrung": "durchführung",
    "fuhrung": "führung", "geschaft": "geschäft", "gultig": "gültig", "gultigkeit": "gültigkeit",
    "regelmassig": "regelmäßig", "gemass": "gemäß", "mochten": "möchten", "betragt": "beträgt",
    "tragt": "trägt", "enthalt": "enthält", "fallt": "fällt", "gefallt": "gefällt", "wurden": None,
    "konnten": None, "hohe": None, "schon": None,
}
TRANSLIT = {k: v for k, v in TRANSLIT.items() if v}

# Typische OCR-Fehlformen, die (wegen ihrer Herkunft aus Web-Texten) in den Wortlisten stehen
OCR_JUNK = {"dcr", "dic", "cin", "cine", "cinen", "cinem", "ciner", "uud", "rnit", "rnan", "ieh", "iur",
            "tlie", "aud", "dafs", "eiue", "uiit", "ncben", "wcrden", "wcnn", "dcn", "dcm", "dcs", "sicb"}


def _plausible(w):
    """Filtert Wortlisten-Einträge, die selbst OCR-Fehler sind (z.B. 'Priifung', 'uiid')."""
    lw = w.lower()
    if lw in OCR_JUNK:
        return False
    if "ii" in lw and not ("iie" in lw or lw.endswith("ii") or "iing" in lw):
        return False
    return True


_listen = None
_listen_sperre = threading.Lock()


def _lists():
    """(deutsche, englische Wörter) – einmal geladen, auch wenn mehrere Seiten sie gleichzeitig zum ersten Mal brauchen."""
    global _listen
    if _listen is None:
        with _listen_sperre:
            if _listen is None:
                _listen = _load_lists()
    return _listen


def _load_lists():
    def load(f):
        p = WORDLIST_DIR / f
        if not p.exists():
            return frozenset()
        return frozenset(w for w in (x.strip() for x in p.read_text(encoding="utf-8-sig").splitlines())
                         if w and not w.startswith("#") and _plausible(w))
    # Fachwörterbuch (Fernerkundung, Geoinformatik, Bildverarbeitung) und eigene Wörter des Nutzers zählen wie
    # deutsche Wörter
    return load("deu.word.txt") | load("fachwoerter.txt") | load("eigene_woerter.txt"), load("eng.word.txt")


def available():
    return bool(_lists()[0])


def hauptliste():
    """Pfad der deutschen Wortliste. Fehlt sie, gilt kein Wort mehr als gültig: Die Erkennung läuft, liest aber
    spürbar schlechter (5 Folien: 480 statt 569 Wörter) – das muss auffallen."""
    return WORDLIST_DIR / "deu.word.txt"


def _lookup(w, S):
    return w in S or w.lower() in S or w.capitalize() in S


def _in_dict(w, german_only=False):
    if w.lower() in TRANSLIT:
        return False
    deu, eng = _lists()
    return _lookup(w, deu) or (not german_only and _lookup(w, eng))


def _compound_tail(right):
    """Letzter Teil eines Kompositums: ein Substantiv (im Wörterbuch großgeschrieben) oder ein
    längeres Wort (z.B. "freundlich"). Kurze kleingeschriebene Einträge sind oft Wortlisten-Müll ("tert")."""
    deu = _lists()[0]
    cap = right[0].upper() + right[1:].lower() if not right.isupper() else right.capitalize()
    if cap.lower() in TRANSLIT or right.lower() in TRANSLIT:
        return False
    return cap in deu or (len(right) >= 6 and right.lower() in deu)


def _kopf(left):
    """Erster Teil eines Kompositums: großgeschrieben im Wörterbuch (Substantiv) oder ab 5 Buchstaben. Kurze nur
    kleingeschriebene Einträge sind oft Abkürzungen und Silben der Wortliste ("ausw", "abge", "nung", "beit") –
    mit ihnen galt "Auswerlemethoden" ("ausw" + "Erle" + "methoden") als Wort, "Auswertemethoden" aber nicht."""
    if not _in_dict(left, german_only=True):
        return False
    return len(left) >= 5 or (left[0].upper() + left[1:].lower()) in _lists()[0]


@functools.lru_cache(maxsize=200_000)
def _compound(w, depth=0):
    """True, wenn w aus deutschen Wörterbuch-Wörtern (je >= 4 Buchstaben) mit Fugenelement besteht."""
    if depth > 2 or len(w) < 8:
        return False
    for i in range(4, len(w) - 2):
        if not _kopf(w[:i]):
            continue
        for fuge in FUGEN:
            if not w[i:].startswith(fuge):
                continue
            right = w[i + len(fuge):]
            if len(right) < 3 or (len(right) == 3 and (right[0].upper() + right[1:].lower()) not in
                                  (KURZE_NOMEN if not fuge else _lists()[0])):
                continue   # 3 Buchstaben nur als Substantiv (Weg, Tag, Amt …)
            if fuge != "-" and right[0].isupper() and not w.isupper():
                continue   # "AmtsgerichtDamen" ist kein Kompositum
            if not w.isupper() and any(c.isupper() for c in right[1:]):
                continue   # Großbuchstabe mitten im Teilwort
            if _compound_tail(right) or _compound(right[0].upper() + right[1:], depth + 1):
                return True
    return False


def core_of(token):
    return token.strip(EDGE_PUNCT)


@functools.lru_cache(maxsize=200_000)
def is_valid(token):
    """Gültiges Wort/Zahl? Leere Kerne (reine Satzzeichen) gelten als ungültig."""
    core = core_of(token)
    if not core:
        return False
    if NUMBER_RE.match(core):
        return True
    if core.lower() in TRANSLIT:
        return False
    if any(c.isdigit() for c in core):
        return False
    if _in_dict(core):
        return True
    if core[:2] in ("un", "Un") and len(core) >= 7 and _in_dict(core[2:].lower(), german_only=True):
        return True      # Verneinung: "unversiegelte", "Unwichtig"
    if "-" in core:  # Bindestrich-Komposita: alle Teile gültig
        parts = [p for p in core.split("-") if p]
        short = lambda p: len(p) <= 2 and p.isalnum() and p[0].isupper()   # B-Methode, E-Mail, A4-Blatt
        return (len(parts) > 1 and all(_in_dict(p) or _compound(p) or short(p) for p in parts)
                and not all(short(p) for p in parts))
    return _compound(core) or (core.isupper() and _compound(core.capitalize()))


def in_dictionary(token):
    """Steht das Wort selbst im Wörterbuch (ohne Zusammensetzung aus Teilwörtern)?"""
    core = core_of(token)
    return bool(core) and _in_dict(core)


def is_german(token):
    """Steht das Wort im deutschen Wörterbuch (oder ist ein deutsches Kompositum)?"""
    core = core_of(token)
    return bool(core) and (_in_dict(core, german_only=True) or _compound(core))


def is_english(token):
    """Steht das Wort nur im englischen, nicht im deutschen Wörterbuch?"""
    core = core_of(token)
    return bool(core) and _lookup(core, _lists()[1]) and not is_german(core)


# Häufige Funktionswörter: Sie entscheiden, ob eine Seite englisch ist. Die Wortlisten taugen dafür nicht – viele englische
# Wörter gelten dort auch als deutsch ("and", "the", "your" über Zusammensetzungen oder Lehnwörter).
_FUNK_EN = frozenset("the and of to is are for with that this you your be it an or by from at which what have has can will "
                     "not".split())
_FUNK_DE = frozenset("der die das und ist sind mit für von zu den dem des ein eine einer nicht auf im es sich auch als wird "
                     "werden oder bei nach".split())
_ICH_EN = re.compile(r"[l|!1]['’](d|m|ve|ll)")      # "l’d", "|'m" -> "I’d", "I'm" (Tesseract deu liest das englische I als l/|)


def englische_seite(texts):
    """Überwiegend englischer Text (Wörter einer Seite)? Mindestens 8 englische Funktionswörter und mehr als doppelt so viele
    wie deutsche."""
    en = de = 0
    for t in texts:
        c = core_of(t).lower()
        en += c in _FUNK_EN
        de += c in _FUNK_DE
    return en >= 8 and en > 2 * de


def correct(token, conf=100.0, max_subs=2, english=False):
    """Korrigiert Lesefehler, wenn das Wort ungültig ist, aber genau eine Variante mit wenigen
    typischen Ersetzungen ein gültiges Wort ergibt. Umlaut/ß-Fehler immer (Tesseract ist sich
    dabei oft fälschlich sicher), andere Verwechslungen nur bei unsicher gelesenen Wörtern.
    english: Seite ist überwiegend englisch (englische_seite) – dann bleiben englische Wörter wie "fur" unverändert, Umlaute und ß
    werden nie eingesetzt ("Uber" bleibt), und "l’d", "|'m" … werden wieder "I’d", "I'm" (Tesseract deu liest das englische I in
    serifenloser Schrift als l oder |). Ein allein stehendes "|" bleibt: Es ist ebenso oft eine Tabellenlinie."""
    if english and _ICH_EN.fullmatch(token):
        return "I" + token[1:]
    if conf < 90 and token[-1:] in "!|" and len(token) > 3 and token[:-1].isalpha():
        token = token[:-1] + "l"          # "Zahlungszie!" -> "Zahlungsziel"
    core = core_of(token)
    if len(core) < 3 or is_valid(token) or sum(c.isdigit() for c in core) > 1:
        return token
    pre = token[:len(token) - len(token.lstrip(EDGE_PUNCT))]
    post = token[len(token.rstrip(EDGE_PUNCT)):]
    if english and _lookup(core, _lists()[1]):
        return token                      # "fur", "uber" … sind auf englischen Seiten richtig
    t = None if english else TRANSLIT.get(core.lower())
    if t:
        fixed = t.upper() if core.isupper() else (t[0].upper() + t[1:] if core[0].isupper() else t)
        return pre + fixed + post
    # Allgemeine Verwechslungen nur bei unsicher gelesenen Wörtern; bei längeren Wörtern auch bis 95 %
    # Konfidenz (Tesseract ist sich bei "Protokall" oder "Kalibnerung" oft fälschlich sicher), dann aber
    # nur eine einzige Ersetzung
    general = conf < 90 or (conf < 95 and len(core) >= 7)
    tiers = [CONFUSIONS + (GENERAL_CONFUSIONS if general else []),
             CONFUSIONS + (GENERAL_CONFUSIONS + RARE_CONFUSIONS if general else []) + SPECK_SUBS]
    for subs in tiers:
        if english:
            subs = [s for s in subs if not any(c in "äöüßÄÖÜ" for c in s[1])]
        best = _search(core, subs, conf, max_subs)
        if best is not None:
            return pre + best + post if best else token
    return token


def _search(core, subs, conf, max_subs):
    """Sucht genau eine gültige Lesart mit wenigen Ersetzungen. -> Wort, "" (mehrdeutig) oder None."""
    sites = []  # (position, länge, ersatz)
    for src, dst in subs:
        start = core.find(src)
        while start != -1:
            sites.append((start, len(src), dst))
            start = core.find(src, start + 1)
    speck = set(SPECK_SUBS)
    for n in range(1, max_subs + 1):
        found = set()
        for combo in itertools.combinations(sites, n):
            spans = sorted(combo)
            if any(a[0] + a[1] > b[0] for a, b in zip(spans, spans[1:])):
                continue  # überlappende Ersetzungen
            if any(dst == "ß" and (pos == 0 or not core[pos - 1].isalpha()) for pos, ln, dst in spans):
                continue  # kein Wort beginnt mit ß
            cand, last = [], 0
            for pos, ln, dst in spans:
                cand.append(core[last:pos])
                cand.append(dst)
                last = pos + ln
            cand.append(core[last:])
            cand = "".join(cand)
            if not is_valid(cand):
                continue
            used = [(core[pos:pos + ln], dst) for pos, ln, dst in spans]
            if ("/", "") in used and not _in_dict(cand):
                continue  # Schrägstrich zwischen zwei Wörtern ("said/mentioned", "MIDDLE/MAIN"), kein Lesefehler
            if any(u in speck for u in used) and (n > 1 or not is_german(cand)):
                continue  # Umlaut-Pünktchen: nur einzeln und nur mit deutschem Ergebnis
            umlaut_only = all(u in UMLAUT_SUBS for u in used)
            vowel_only = all(u in VOWEL_SUBS for u in used)
            if not umlaut_only and conf >= 90 and n > 1:
                continue  # sicher gelesen: höchstens eine allgemeine Ersetzung
            if not _in_dict(cand) and "-" not in cand:
                # nur als Kompositum gültig: bei mehreren Ersetzungen zu unsicher ("postalische" ->
                # "pastatische"); eine einzige Ersetzung mitten in einem langen Wort ist dagegen eindeutig
                # genug ("Arbeitsiosenversicherung" -> "Arbeitslosenversicherung") – aber nicht in der
                # Endung, wo gebeugte Formen fehlen ("Unversiegelte" bleibt)
                long_single = n == 1 and len(core) >= 10 and spans[0][0] + spans[0][1] <= len(core) - 3
                if vowel_only or (not umlaut_only and not long_single):
                    continue
            found.add(cand)
        if len(found) == 1:
            return found.pop()
        if found:  # mehrdeutig -> lieber nichts ändern
            return ""
    return None
